#!/usr/bin/env node
// Render design frames and save one PNG per frame and theme.
//
//   npm run design:shot                      every frame, every theme it declares
//   npm run design:shot -- sidebar/bots      frames whose id starts with the argument
//   npm run design:shot -- --theme dark --lang en --out /tmp/shots
//   --manifest <file>                        also merge a JSON index of the shots into <file>
//   --canvas <dir>                           the canvas folder the manifest names, beside <file> (default: canvas)
//   --jobs <n>                               frames shot at once (default: up to 4, one less than the CPUs)
//   --shard <index/total>                    one-based CI partition after selection; no shared --manifest
//   --scale <n>                              device pixels per CSS px, 1 to 4 (default 2; 3 for App Store sizes)
//
// Exits 1 when a frame logs a console error or fails to render, so it doubles as `design:check`.
import { spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { mkdir, readFile, writeFile } from 'node:fs/promises';
import { availableParallelism } from 'node:os';
import { createServer as createHttpServer } from 'node:http';
import { dirname, extname, join, relative, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

import { createServer } from 'vite';

import { launchSafeBrowser, assertSafePage } from './safe-browser.mjs';

import { parseShotShard, selectShotTasks } from './design-shot-selection.mjs';
import { assertPageFontWeights } from './design-shot-fonts.mjs';

const uiRoot = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const args = process.argv.slice(2);
const option = (name, fallback) => {
  const index = args.indexOf(`--${name}`);
  if (index === -1) return fallback;
  const [value] = args.splice(index, 2).slice(1);
  return value;
};
const theme = option('theme', null);
const lang = option('lang', 'zh');
const out = resolve(option('out', join(uiRoot, 'design', '.shots')));
const manifestPath = option('manifest', null);
const canvas = option('canvas', 'canvas');
const jobs = Math.max(1, Number(option('jobs', String(Math.min(4, Math.max(1, availableParallelism() - 1))))));
const shard = parseShotShard(option('shard', null));
const scale = Number(option('scale', '2'));
if (!Number.isInteger(scale) || scale < 1 || scale > 4) throw new Error('--scale must be a whole number from 1 to 4');
if (shard && manifestPath) throw new Error('--shard cannot be combined with --manifest; use independent CI outputs');
if (args.some((arg) => arg.startsWith('--'))) throw new Error('Unknown design-shot option; headed/focus/debug modes are not supported');
const prefixes = args;
const started = Date.now();

const server = await createServer({ root: uiRoot, logLevel: 'error', server: { port: 0, strictPort: false } });
await server.listen();
const base = server.resolvedUrls.local[0];
let browser;
try {
  browser = await launchSafeBrowser({ contextOptions: { deviceScaleFactor: scale } });
} catch (error) {
  await server.close();
  throw error;
}
const { context } = browser;

// Each frame gets a fresh page. One page navigated from frame to frame for the whole run
// occasionally stopped evaluating a frame's modules after a hundred or so navigations: the
// document loaded, every request finished, no error was logged, and the frame never rendered.
async function shoot(frame, t) {
  const errors = [];
  const page = await context.newPage();
  page.on('console', (message) => {
    if (message.type() === 'error') errors.push(message.text());
  });
  page.on('pageerror', (error) => errors.push(String(error)));
  const started = Date.now();
  const failure = (reason) => ({ line: { frame: frame.id, theme: t, ms: Date.now() - started, errors: [reason, ...errors] } });
  try {
    await page.setViewportSize({ width: frame.width, height: frame.height });
    if (frame.browserColorScheme) await page.emulateMedia({ colorScheme: t });
    if (frame.reducedMotion) await page.emulateMedia({ reducedMotion: 'reduce' });
    // A phone drawn edge to edge: the browser reports its insets to `env(safe-area-inset-*)`.
    if (frame.safeArea) {
      const cdp = await context.newCDPSession(page);
      await cdp.send('Emulation.setSafeAreaInsetsOverride', { insets: { top: frame.safeArea.top, bottom: frame.safeArea.bottom, left: 0, right: 0 } });
    }
    await page.goto(`${base}design.html?frame=${encodeURIComponent(frame.id)}&theme=${t}&lang=${lang}`);
    const ready = await page.waitForSelector('body[data-design-ready]', { timeout: 15_000 }).then(() => true, () => false);
    if (!ready) {
      const stage = await Promise.race([
        page.evaluate(() => document.body.dataset.designStage ?? 'load').catch(() => 'navigation'),
        new Promise((resolve) => setTimeout(() => resolve('unresponsive'), 2000)),
      ]);
      return failure(`not ready after 15s (stage: ${stage})`);
    }
    // Real pointer clicks, so components that open on pointerdown open, and a focus a click moves
    // draws no keyboard ring.
    // A step may type instead (`{ fill, text }`), hover (`{ hover }`, e.g. to reveal a row's ⋯ before clicking it),
    // or right-click (`{ rightClick }`, e.g. to open a phone row's long-press/context sheet).
    for (const step of frame.click ?? []) {
      const action = typeof step === 'string'
        ? 'click'
        : 'fill' in step
          ? 'fill'
          : 'rightClick' in step
            ? 'rightClick'
            : 'hover';
      const spec = typeof step === 'string'
        ? step
        : 'fill' in step
          ? step.fill
          : 'rightClick' in step
            ? step.rightClick
            : step.hover;
      // `{t:<key>}` is copy in the frame's language, resolved by the page.
      let target = spec;
      for (const [token, key] of spec.matchAll(/\{t:([^}]+)\}/g)) {
        target = target.replace(token, await page.evaluate((k) => window.__DESIGN__.t(k), key));
      }
      const acted = await (action === 'click'
        ? page.click(target, { timeout: 5_000 })
        : action === 'rightClick'
          ? page.click(target, { button: 'right', timeout: 5_000 })
          : action === 'fill'
            ? page.fill(target, step.text, { timeout: 5_000 })
            : page.hover(target, { timeout: 5_000 })).then(() => true, () => false);
      if (!acted) return failure(`nothing to ${action} for ${target}`);
      await page.waitForTimeout(action === 'hover' ? 150 : 300);
      await page.evaluate(() => window.__DESIGN__.quiet());
      // A click that starts a timed transition (a screen handoff) is waited out like a timed read.
      if (frame.wait) {
        await page.waitForTimeout(frame.wait);
        await page.evaluate(() => window.__DESIGN__.quiet());
      }
    }
    if (frame.hover) {
      // Hover states open on a delay and may fetch; wait them out.
      await page.hover(frame.hover);
      await page.waitForTimeout(800);
      await page.evaluate(() => window.__DESIGN__.quiet());
    }
    if (frame.press) {
      // A pressed state lasts while the pointer is down: hold it there through the capture.
      const box = await page.locator(frame.press).first().boundingBox({ timeout: 5_000 }).catch(() => null);
      if (!box) return failure(`nothing to press for ${frame.press}`);
      await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
      await page.mouse.down();
      await page.waitForTimeout(300);
    }
    if (frame.drag) {
      // A dragged state lasts while the pointer holds a lifted row away from its resting slot.
      const box = await page.locator(frame.drag.from).first().boundingBox({ timeout: 5_000 }).catch(() => null);
      if (!box) return failure(`nothing to drag for ${frame.drag.from}`);
      const x = box.x + box.width / 2;
      const y = box.y + box.height / 2;
      await page.mouse.move(x, y);
      await page.mouse.down();
      await page.mouse.move(x + (frame.drag.dx ?? 0), y + frame.drag.dy, { steps: 10 });
      await page.waitForTimeout(300);
    }
    if (frame.keyHold) {
      await page.keyboard.down(frame.keyHold);
      await page.waitForTimeout(frame.wait ?? 0);
      await page.evaluate(() => window.__DESIGN__.quiet());
    }
    // Images load outside the fixture network (assets the page serves itself), so readiness does
    // not cover them: wait until each image on the page has loaded and decoded, or a shot can catch
    // an avatar or a mascot still blank.
    await page.evaluate(() => Promise.race([
      Promise.all([...document.images].map((image) => (
        image.complete
          ? image.decode().catch(() => undefined)
          : new Promise((resolve) => {
            image.addEventListener('load', () => image.decode().then(resolve, resolve), { once: true });
            image.addEventListener('error', resolve, { once: true });
          })
      ))),
      new Promise((resolve) => setTimeout(resolve, 5_000)),
    ]));
    // Re-await document.fonts.ready right before capture so any font weight introduced by
    // click/hover/press interactions has finished loading before the PNG is taken.
    await page.evaluate(() => document.fonts.ready);
    const file = join(out, `${frame.id}.${t}.png`);
    await mkdir(dirname(file), { recursive: true });
    // The viewport is the frame, so popovers and dialogs portaled to <body> are captured too.
    await assertSafePage(page);
    const png = await page.screenshot({ path: file, animations: 'disabled', clip: { x: 0, y: 0, width: frame.width, height: frame.height } });
    const unfixtured = await page.evaluate(() => window.__DESIGN__.unfixtured());
    return {
      line: { frame: frame.id, theme: t, file, ms: Date.now() - started, unfixtured, errors },
      shot: { ...frame, theme: t, png: file, hash: createHash('sha1').update(png).digest('hex').slice(0, 10) },
    };
  } finally {
    await page.close();
  }
}

// SCRATCH (the 待办 lab), never merged: a finger on the page to hold. Mouse input is delivered as touch, so a
// swipe and a long press are the phone's own.
/** The built page from its folder, as the Show Page serves it. */
async function serveBuilt(dir) {
  const root = resolve(dir);
  const types = { '.html': 'text/html; charset=utf-8', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml', '.json': 'application/json', '.png': 'image/png', '.jpg': 'image/jpeg', '.webp': 'image/webp', '.woff2': 'font/woff2', '.wasm': 'application/wasm' };
  const built = createHttpServer(async (request, response) => {
    const file = resolve(root, `.${decodeURIComponent(new URL(request.url ?? '/', 'http://built').pathname)}`);
    if (!file.startsWith(root)) {
      response.writeHead(403).end();
      return;
    }
    try {
      const body = await readFile(file);
      response.writeHead(200, { 'content-type': types[extname(file)] ?? 'application/octet-stream' }).end(body);
    } catch {
      response.writeHead(404).end();
    }
  });
  await new Promise((done) => built.listen(0, '127.0.0.1', done));
  return { base: `http://127.0.0.1:${built.address().port}/`, close: () => built.close() };
}

async function todoWalk(base) {
  const dir = join(out, '_walk');
  await mkdir(dir, { recursive: true });
  const seen = {};
  const notes = [];
  const errors = [];
  const walkTheme = theme === 'dark' ? 'dark' : 'light';
  const watch = (page) => {
    page.on('console', (message) => { if (message.type() === 'error') errors.push(message.text()); });
    page.on('pageerror', (error) => errors.push(String(error)));
  };
  // The phone: the page is told that its pointer is a finger, and gestures are real touch events (never the
  // mouse-to-touch emulator: with it a mouse call does not return).
  let page = await context.newPage();
  watch(page);
  await page.addInitScript(() => {
    const real = window.matchMedia.bind(window);
    window.matchMedia = (query) => {
      const found = real(query);
      const fine = /pointer:\s*fine|hover:\s*hover/.test(query);
      const coarse = /pointer:\s*coarse|hover:\s*none/.test(query);
      if (!fine && !coarse) return found;
      return { matches: coarse && !fine, media: query, onchange: null, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {}, dispatchEvent: () => false };
    };
  });
  const cdp = await context.newCDPSession(page);
  await cdp.send('Emulation.setTouchEmulationEnabled', { enabled: true, maxTouchPoints: 5 });
  const finger = {
    down: (x, y) => cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x: Math.round(x), y: Math.round(y), id: 1 }] }),
    move: (x, y) => cdp.send('Input.dispatchTouchEvent', { type: 'touchMove', touchPoints: [{ x: Math.round(x), y: Math.round(y), id: 1 }] }),
    up: () => cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] }),
    cancel: () => cdp.send('Input.dispatchTouchEvent', { type: 'touchCancel', touchPoints: [] }),
  };
  const open = async (extra = '', size = { width: 390, height: 844 }, frame = 'todo/lab/try') => {
    await page.setViewportSize(size);
    await page.goto(`${base}design.html?frame=${encodeURIComponent(frame)}&theme=${walkTheme}&lang=zh${extra}`);
    await page.waitForSelector('body[data-design-ready]', { timeout: 20_000 });
    await page.waitForTimeout(500);
  };
  const snap = (name) => page.screenshot({ path: join(dir, `${name}.${walkTheme}.png`) });
  const list = () => page.evaluate(() => [...document.querySelectorAll('[data-todo-tab] [data-todo]')].map((row) => ({
    what: row.querySelector('a')?.textContent ?? '',
    time: row.querySelector('[data-todo-time]')?.textContent ?? '',
    hurry: row.querySelector('[data-hurry]')?.textContent ?? '',
    answered: row.hasAttribute('data-todo-answered') ? row.querySelector('[data-todo-answered-word]')?.textContent ?? '?' : '',
    kind: row.getAttribute('data-todo-kind'),
    staged: Boolean(row.querySelector('[data-staged]')),
    top: Math.round(row.getBoundingClientRect().top),
    height: Math.round(row.getBoundingClientRect().height),
  })));
  const box = async (selector) => {
    const found = await page.locator(selector).first().boundingBox({ timeout: 5_000 }).catch(() => null);
    if (!found) throw new Error(`not found: ${selector}`);
    return found;
  };
  const click = (selector) => page.click(selector, { timeout: 6_000 });
  const save = () => writeFile(join(dir, `todo.${walkTheme}.json`), JSON.stringify({ seen, notes, errors: [...new Set(errors)].slice(0, 30) }, null, 2));
  // No step may hold the run: each has its time, and what was seen so far is written after every one.
  const step = async (name, run) => {
    let timer;
    try {
      await Promise.race([
        run(),
        new Promise((_, reject) => { timer = setTimeout(() => reject(new Error('took longer than 60 s')), 60_000); }),
      ]);
    } catch (error) {
      notes.push(`${name}: ${String(error).split('\n')[0]}`);
      await Promise.race([finger.cancel().catch(() => {}), new Promise((resolve) => setTimeout(resolve, 2_000))]);
      await Promise.race([snap(`failed-${name.replace(/[^a-z0-9]+/gi, '-')}`).catch(() => {}), new Promise((resolve) => setTimeout(resolve, 5_000))]);
    } finally {
      clearTimeout(timer);
      await save().catch(() => {});
    }
  };
  await step('list', async () => {
    await open();
    seen.pointer = await page.evaluate(() => ({ fine: matchMedia('(hover: hover) and (pointer: fine)').matches, touchPoints: navigator.maxTouchPoints }));
    // The page's clock against one nobody replaces: within a few seconds, or it stands still.
    seen.clock = await page.evaluate(() => ({ now: new Date().toISOString(), runs: Math.abs(Date.now() - (performance.timeOrigin + performance.now())) < 5_000 }));
    seen.underList = await page.evaluate(() => [...document.querySelectorAll('[data-todo-tab] > *')].map((each) => each.getAttribute('data-folded') ?? each.tagName.toLowerCase()));
    seen.tabs = await page.evaluate(() => [...document.querySelectorAll('[data-inbox-filter]')].map((tab) => tab.textContent));
    seen.list = await list();
    await snap('1-list');
  });
  await step('long press', async () => {
    const row = await box('[data-todo] >> nth=1');
    await finger.down(row.x + row.width / 2, row.y + row.height / 2);
    await page.waitForTimeout(750);
    await finger.up();
    await page.waitForTimeout(450);
    seen.sheet = await page.evaluate(() => [...document.querySelectorAll('[role="dialog"] button')].map((each) => `${each.textContent}${each.getAttribute('aria-checked') === 'true' ? ' ✓' : ''}`));
    await snap('5-sheet');
    await click('[data-hurry-choice="urgent"]');
    await page.waitForTimeout(700);
    seen.afterHurry = await list();
    await snap('5-after-urgent');
  });
  await step('swipe', async () => {
    const rows = await list();
    const row = await box(`[data-todo] >> nth=${rows.length - 2}`);
    const y = row.y + row.height / 2;
    await finger.down(row.x + row.width - 30, y);
    for (let dx = 0; dx <= 170; dx += 17) {
      await finger.move(row.x + row.width - 30 - dx, y + (dx > 60 ? 3 : 0));
      await page.waitForTimeout(16);
    }
    await page.waitForTimeout(200);
    await snap('4-swipe-held');
    await finger.up();
    await page.waitForTimeout(900);
    seen.afterSwipe = { before: rows.length, after: (await list()).length };
    await snap('4-after-swipe');
    await click('[data-folded="crossed"] button');
    await page.waitForTimeout(400);
    seen.crossed = await page.evaluate(() => [...document.querySelectorAll('[data-crossed]')].map((row) => row.textContent));
    await snap('4-crossed-open');
    await click('[data-put-back] >> nth=0');
    await page.waitForTimeout(700);
    seen.afterPutBack = (await list()).length;
  });
  await step('a short swipe comes back', async () => {
    const before = (await list()).length;
    const row = await box('[data-todo] >> nth=2');
    const y = row.y + row.height / 2;
    await finger.down(row.x + row.width - 30, y);
    for (let dx = 0; dx <= 50; dx += 10) {
      await finger.move(row.x + row.width - 30 - dx, y);
      await page.waitForTimeout(30);
    }
    await page.waitForTimeout(250);
    await finger.up();
    await page.waitForTimeout(700);
    seen.afterShortSwipe = { before, after: (await list()).length };
  });
  await step('down, then across, is a scroll', async () => {
    const row = await box('[data-todo] >> nth=0');
    const before = (await list()).length;
    const x = row.x + row.width / 2;
    const y = row.y + row.height / 2;
    await finger.down(x, y);
    for (let dy = 0; dy <= 120; dy += 12) {
      await finger.move(x - (dy > 40 ? 60 : 0), y + dy);
      await page.waitForTimeout(16);
    }
    await finger.up();
    await page.waitForTimeout(500);
    seen.afterDownThenAcross = { before, after: (await list()).length, dialog: await page.locator('[role="dialog"]').count() };
  });
  await step('open and answer', async () => {
    await open();
    const first = await list();
    await click('[data-todo] >> nth=1');
    await page.waitForTimeout(1200);
    seen.chat = await page.evaluate(() => ({
      bubbles: document.querySelectorAll('[data-message-bubble]').length,
      marks: [...document.querySelectorAll('[data-todo-marks]')].map((each) => each.textContent),
      buttons: [...document.querySelectorAll('[data-message-id] button')].map((each) => each.textContent).filter(Boolean).slice(0, 6),
    }));
    await snap('3-chat');
    const bubble = await box('[data-message-bubble] >> nth=0');
    await page.mouse.click(bubble.x + 40, bubble.y + 16);
    await page.waitForTimeout(450);
    seen.bar = await page.evaluate(() => {
      const bar = document.querySelector('[data-message-bar]');
      return bar ? { width: Math.round(bar.getBoundingClientRect().width), left: Math.round(bar.getBoundingClientRect().left), items: [...bar.querySelectorAll('button')].map((each) => `${each.textContent || each.getAttribute('aria-label')}${each.getAttribute('aria-pressed') === 'true' ? ' ✓' : ''}`) } : null;
    });
    await snap('2-bar');
    await click('[data-bar-keep]');
    await page.waitForTimeout(400);
    seen.marksAfterKeep = await page.evaluate(() => [...document.querySelectorAll('[data-todo-marks]')].map((each) => `${each.textContent}${each.querySelector('[data-kept-mark]') ? ' +kept' : ''}`));
    await snap('2-kept');
    const reply = await page.evaluate(() => [...document.querySelectorAll('button')].find((each) => /^(👍|✅)/.test(each.textContent ?? ''))?.textContent ?? null);
    seen.reply = reply;
    if (reply) await click(`button:has-text("${reply}")`);
    await page.waitForTimeout(1200);
    seen.marksAfterAnswer = await page.evaluate(() => [...document.querySelectorAll('[data-todo-marks]')].map((each) => each.textContent));
    await snap('3-after-button');
    await click(`button[aria-label="${await page.evaluate(() => window.__DESIGN__?.t('chat.back') ?? 'Back')}"]`);
    await page.waitForTimeout(900);
    seen.afterAnswer = { before: first.length, after: await list(), tab: await page.evaluate(() => document.querySelector('[data-todo-count]')?.textContent ?? null) };
    await snap('3-back-in-list');
    await click('[data-folded="crossed"] button');
    await page.waitForTimeout(400);
    seen.crossedAfterAnswer = await page.evaluate(() => [...document.querySelectorAll('[data-crossed]')].map((row) => row.textContent));
    await snap('3-crossed-after-answer');
    // The pale row can still be swiped away: then it is his striking.
    const pale = await box('[data-todo-answered]');
    const y = pale.y + pale.height / 2;
    await finger.down(pale.x + pale.width - 30, y);
    for (let dx = 0; dx <= 170; dx += 17) {
      await finger.move(pale.x + pale.width - 30 - dx, y);
      await page.waitForTimeout(16);
    }
    await finger.up();
    await page.waitForTimeout(900);
    seen.afterPaleSwipe = { pale: await page.locator('[data-todo-answered]').count(), crossed: await page.evaluate(() => [...document.querySelectorAll('[data-crossed]')].map((row) => row.textContent)) };
  });
  await step('kept in search', async () => {
    await click('[data-inbox-control] >> nth=0');
    await page.waitForTimeout(800);
    seen.kept = await page.evaluate(() => [...document.querySelectorAll('[data-kept]')].map((row) => row.textContent));
    await snap('7-search-kept');
    await click('[data-kept] >> nth=0');
    await page.waitForTimeout(1200);
    seen.keptOpens = await page.evaluate(() => document.querySelectorAll('[data-message-bubble]').length);
    await snap('7-kept-opens');
  });
  await step('chosen words', async () => {
    await open();
    const before = (await list()).length;
    await click('[data-todo] >> nth=1');
    await page.waitForTimeout(1200);
    // Some words of the last message, chosen as a finger would choose them.
    const choose = (from, to) => page.evaluate(([start, end]) => {
      const bubbles = document.querySelectorAll('[data-message-bubble]');
      const bubble = bubbles[bubbles.length - 1];
      const walker = document.createTreeWalker(bubble, NodeFilter.SHOW_TEXT);
      let node = walker.nextNode();
      while (node && node.data.trim().length < end) node = walker.nextNode();
      if (!node) return null;
      const range = document.createRange();
      range.setStart(node, start);
      range.setEnd(node, Math.min(node.data.length, end));
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      return selection.toString();
    }, [from, to]);
    // The bar over the words: today's row as it is, and under it the row of the two new ones.
    const bar = () => page.evaluate(() => {
      const found = document.querySelector('[role="toolbar"]');
      const box = found?.getBoundingClientRect();
      const row = (selector) => [...(found?.querySelector(selector)?.querySelectorAll('button') ?? [])].map((each) => `${each.textContent || each.getAttribute('aria-label')} ${Math.round(each.getBoundingClientRect().width)}`);
      const first = found?.querySelector('[data-selection-items]');
      return found && box ? {
        left: Math.round(box.left), right: Math.round(box.right), height: Math.round(box.height), view: window.innerWidth,
        today: row('[data-selection-items]'),
        added: row('[data-selection-keep]'),
        scrolls: first ? first.scrollWidth > first.clientWidth + 1 : null,
      } : null;
    });
    seen.chosen = await choose(0, 7);
    await page.waitForTimeout(500);
    seen.selectionBar = await bar();
    await snap('2-selection-bar');
    await click('[data-selection-todo]');
    await page.waitForTimeout(400);
    // A second passage of the same message: a second row, and still one sign under the message.
    seen.chosenAgain = await choose(2, 6);
    await page.waitForTimeout(500);
    await click('[data-selection-todo]');
    await page.waitForTimeout(400);
    // And words he keeps for himself.
    seen.keptChosen = await choose(1, 9);
    await page.waitForTimeout(500);
    await click('[data-selection-kept]');
    await page.waitForTimeout(400);
    seen.marksAfterChosen = await page.evaluate(() => [...document.querySelectorAll('[data-message-id]')].map((row) => ({ todo: row.querySelectorAll('[data-todo-mark]').length, kept: row.querySelectorAll('[data-kept-mark]').length })));
    await snap('2-chosen-marks');
    await click(`button[aria-label="${await page.evaluate(() => window.__DESIGN__?.t('chat.back') ?? 'Back')}"]`);
    await page.waitForTimeout(900);
    seen.afterChosen = { before, after: await list() };
    await snap('2-chosen-in-list');
    // The row leads to the message, and its words light up once.
    await page.locator('[data-todo]', { hasText: seen.chosen }).first().click({ timeout: 6_000 });
    let lit = 0;
    for (let tries = 0; tries < 25 && lit === 0; tries += 1) {
      await page.waitForTimeout(120);
      lit = await page.evaluate(() => document.querySelectorAll('[data-lit]').length);
    }
    seen.lit = lit;
    await snap('2-chosen-lit');
    await click(`button[aria-label="${await page.evaluate(() => window.__DESIGN__?.t('chat.back') ?? 'Back')}"]`);
    await page.waitForTimeout(900);
    // The kept words stand under the search box, and lead back the same way.
    await click('[data-inbox-control] >> nth=0');
    await page.waitForTimeout(800);
    seen.keptWords = await page.evaluate(() => [...document.querySelectorAll('[data-kept]')].map((row) => row.textContent));
    await snap('7-search-kept-words');
    await click('[data-kept] >> nth=0');
    lit = 0;
    for (let tries = 0; tries < 25 && lit === 0; tries += 1) {
      await page.waitForTimeout(120);
      lit = await page.evaluate(() => document.querySelectorAll('[data-lit]').length);
    }
    seen.keptLit = lit;
  });
  await step('the card, and adding himself', async () => {
    await open();
    seen.endings = await page.evaluate(() => document.querySelector('[data-folded="endings"]')?.textContent ?? null);
    await click('[data-folded="endings"] button');
    await page.waitForTimeout(400);
    await snap('6-list-endings-open');
    await click('[data-todo-kind="ending"] >> nth=0');
    await page.waitForTimeout(1200);
    seen.endCard = await page.evaluate(() => {
      const card = document.querySelector('[data-end-topic-card]');
      const box = card?.getBoundingClientRect();
      return card && box ? {
        words: card.textContent,
        sentence: card.querySelector('[data-end-topic-sentence]')?.textContent ?? null,
        buttons: [...card.querySelectorAll('button')].map((each) => each.textContent),
        width: Math.round(box.width), height: Math.round(box.height),
      } : null;
    });
    await snap('6-end-card');
    const bubble = await box('[data-message-bubble] >> nth=0');
    await page.mouse.click(bubble.x + 40, bubble.y + 16);
    await page.waitForTimeout(450);
    await click('[data-bar-todo]');
    await page.waitForTimeout(500);
    seen.marksAfterAdd = await page.evaluate(() => [...document.querySelectorAll('[data-todo-marks]')].map((each) => each.textContent));
    await snap('2-added');
    // The bar again on the same message: its words now name what the tap does, and it must still fit.
    const bar = () => page.evaluate(() => {
      const found = document.querySelector('[data-message-bar]');
      const box = found?.getBoundingClientRect();
      return found && box ? { left: Math.round(box.left), right: Math.round(box.right), view: window.innerWidth, items: [...found.querySelectorAll('[data-bar-todo], [data-bar-keep]')].map((each) => each.textContent) } : null;
    });
    await page.mouse.click(bubble.x + 40, bubble.y + 16);
    await page.waitForTimeout(450);
    seen.barOn = await bar();
    await click('[data-bar-keep]');
    await page.waitForTimeout(400);
    await page.mouse.click(bubble.x + 40, bubble.y + 16);
    await page.waitForTimeout(450);
    seen.barBothOn = await bar();
    await snap('2-bar-both-on');
    await click('[data-bar-keep]');
    await page.waitForTimeout(400);
    await click('[data-end-topic="end"]');
    await page.waitForTimeout(500);
    await snap('6-ended-toast');
    await page.waitForTimeout(1200);
    seen.afterEnd = await list();
    await snap('6-after-end');
    await click('[data-folded="crossed"] button');
    await page.waitForTimeout(400);
    seen.crossedAfterEnd = await page.evaluate(() => [...document.querySelectorAll('[data-crossed]')].map((row) => row.textContent));
    await snap('6-crossed-after-end');
  });
  await step('variants', async () => {
    await open('&endings=1');
    seen.oneEnding = await list();
    await snap('6-list-one-ending');
    await open('&empty=1');
    await snap('1-list-empty');
  });
  await step('a list handed in by the address', async () => {
    // The private page hands its list in by the fragment; here a made-up one of the same shape goes the same
    // way: two partners with names of their own, their main chats, his own messages, a card, a thing a partner
    // crossed out in its main chat.
    const ago = (minutes) => new Date(Date.now() - minutes * 60_000).toISOString();
    const handed = {
      cast: [
        { handle: 'main', name: '大福', role: '', avatar: { kind: 'mascot' } },
        { handle: 'product', name: '阿产', role: '', avatar: { kind: 'emoji', emoji: '🤩', hue: 330 } },
      ],
      chats: [
        { partner: 'main', title: null, messages: [{ id: 'm_w_main', by: 'agent', text: '**都检查好了，只等你回一条。**\n\n| 项 | 状态 |\n|---|---|\n| 余额 | 够 |\n\n```\nvibe send main\n```\n\n[一个链接](https://example.com)', at: ago(120) }] },
        { partner: 'product', title: null, messages: [{ id: 'm_w_p1', by: 'agent', text: '要不要再买一台？', at: ago(200) }, { id: 'm_w_p2', by: 'agent', text: '不用买了，有一台空着。', at: ago(90) }] },
        { id: 'topwalk000001', partner: 'product', title: '走查：地址里交来的清单', messages: [{ id: 'm_walk_1', by: 'agent', text: '**这一条是从地址里来的。** 回一句就行。', at: ago(40), replies: ['👍 看到了', '没看到'] }] },
        { id: 'topwalk000002', partner: 'product', title: '走查：聊完的话题', messages: [
          { id: 'm_w_u1', by: 'user', text: '那就收吧，排在最后。', at: ago(70) },
          { id: 'm_w_a1', by: 'agent', text: '收了，已经谢过作者。', at: ago(69) },
          { id: 'm_w_end', by: 'agent', text: '', at: ago(60), end: true },
        ] },
      ],
      todos: [
        { id: 't_w_a', what: '回一句能不能启动', chat: 'ses_main', message: 'm_w_main', at: ago(120), hurry: 'urgent' },
        { id: 't_w_b', what: '看看这一条在不在', chat: 'topwalk000001', message: 'm_walk_1', at: ago(40) },
        { id: 't_w_end', kind: 'ending', what: '结束这个话题？', chat: 'topwalk000002', message: 'm_w_end', at: ago(60), hurry: 'later' },
      ],
      crossed: [{ id: 't_w_x', what: '下单一台 8 核', chat: 'ses_product', message: 'm_w_p1', at: ago(200), crossedBy: 'partner', crossedAt: ago(90), why: '已经有一台空着的' }],
    };
    const packed = Buffer.from(JSON.stringify(handed), 'utf8').toString('base64').replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
    await page.goto('about:blank');
    await open(`#real=${packed}`);
    seen.handed = await list();
    await snap('0-handed-in');
    const inChat = () => page.evaluate(() => ({
      bubbles: document.querySelectorAll('[data-message-bubble]').length,
      marks: [...document.querySelectorAll('[data-todo-marks]')].map((each) => each.textContent),
      card: Boolean(document.querySelector('[data-end-topic-card]')),
      table: document.querySelectorAll('[data-message-bubble] table').length,
      head: document.querySelector('header')?.textContent?.slice(0, 40) ?? null,
    }));
    const back = async () => {
      await click(`button[aria-label="${await page.evaluate(() => window.__DESIGN__?.t('chat.back') ?? 'Back')}"]`);
      await page.waitForTimeout(800);
    };
    // The partner's main chat, the first row.
    await click('[data-todo] >> nth=0');
    await page.waitForTimeout(1200);
    seen.handedMain = await inChat();
    await snap('0-handed-in-main-chat');
    await back();
    await click('[data-todo] >> nth=1');
    await page.waitForTimeout(1200);
    seen.handedChat = await inChat();
    await snap('0-handed-in-chat');
    await back();
    await click('[data-todo-kind="ending"] >> nth=0');
    await page.waitForTimeout(1200);
    seen.handedEnding = await inChat();
    await snap('0-handed-in-ending');
    await back();
    await click('[data-folded="crossed"] button');
    await page.waitForTimeout(400);
    seen.handedCrossed = await page.evaluate(() => [...document.querySelectorAll('[data-crossed]')].map((row) => row.textContent));
    // What a partner crossed out in its main chat, put back, opens that chat.
    await click('[data-put-back] >> nth=0');
    await page.waitForTimeout(600);
    seen.handedAfterPutBack = await list();
    await snap('0-handed-in-put-back');
  });
  await page.close().catch(() => {});
  // The desk: a page of its own, with the pointer the machine has.
  page = await context.newPage();
  watch(page);
  await step('desktop', async () => {
    await open('', { width: 1280, height: 800 }, 'todo/lab/try-desk');
    seen.desk = await page.evaluate(() => ({ fine: matchMedia('(hover: hover) and (pointer: fine)').matches, rows: document.querySelectorAll('[data-todo]').length, sidebar: Boolean(document.querySelector('aside')) }));
    await snap('9-desk');
    const row = await box('[data-todo] >> nth=0');
    await page.mouse.move(row.x + row.width / 2, row.y + row.height / 2);
    await page.waitForTimeout(350);
    await snap('9-desk-hover');
    await click('[data-todo] >> nth=0 >> [data-todo-menu]');
    await page.waitForTimeout(400);
    await snap('9-desk-menu');
    await page.keyboard.press('Escape');
    await page.waitForTimeout(300);
    const before = await page.locator('[data-todo]').count();
    const second = await box('[data-todo] >> nth=1');
    await page.mouse.move(second.x + second.width / 2, second.y + second.height / 2);
    await page.waitForTimeout(300);
    await click('[data-todo] >> nth=1 >> [data-todo-cross]');
    await page.waitForTimeout(800);
    seen.deskCross = { before, after: await page.locator('[data-todo]').count() };
    await click('[data-todo] >> nth=1');
    await page.waitForTimeout(1200);
    await snap('9-desk-chat');
  });
  await save();
  await page.close().catch(() => {});
}

let failed = false;
const shots = [];
let all = [];
let selectedCount = 0;
let completedCount = 0;
try {
  // The frame list, without rendering the canvas (every frame in an iframe).
  const list = await context.newPage();
  await list.goto(`${base}design.html?list&lang=${lang}`);
  await list.waitForFunction(() => window.__DESIGN__);
  await assertPageFontWeights(list, lang);
  all = await list.evaluate(() => window.__DESIGN__.frames);
  await list.close();
  const tasks = selectShotTasks(all, prefixes, theme, shard);
  selectedCount = tasks.length;
  // Frames are shot side by side: most of a frame's time is waiting (reads, clicks, transitions).
  let next = 0;
  const worker = async () => {
    while (next < tasks.length) {
      const [frame, t] = tasks[next++];
      const { line, shot } = await shoot(frame, t);
      completedCount += 1;
      if (!shot || line.errors.length) failed = true;
      if (shot) shots.push(shot);
      // A frame that fails is named and the run goes on, so one run reports every failing frame.
      console.log(JSON.stringify(line));
    }
  };
  await Promise.all(Array.from({ length: Math.min(jobs, tasks.length) }, worker));
  if (completedCount !== selectedCount) throw new Error(`completed ${completedCount} of ${selectedCount} selected shots`);
  // SCRATCH (the 待办 lab): the page to hold as a small static app beside the pictures, then the prototype
  // walked by a finger, with pictures and what was measured. The walk has its time and never holds the run.
  if (lang === 'zh' && prefixes.length > 0 && prefixes.every((each) => each.startsWith('todo/lab'))) {
    const built = spawnSync(process.execPath, [join(uiRoot, 'scripts', 'design-build-todo.scratch.mjs'), join(out, '_todo')], { cwd: uiRoot, stdio: 'inherit', timeout: 300_000 });
    if (built.status !== 0) failed = true;
    // Over the built page, not the canvas's: what is read first differs between the two, and he gets the built one.
    const page = await serveBuilt(join(out, '_todo'));
    await Promise.race([
      todoWalk(page.base).catch((error) => console.error(`todo walk: ${String(error)}`)),
      new Promise((done) => setTimeout(done, 420_000)),
    ]);
    page.close();
  }
} catch (error) {
  failed = true;
  console.error(String(error));
} finally {
  await browser.close();
  await server.close();
}

if (manifestPath && shots.length) {
  // One manifest can index frames of several repositories (avibe-bot-backend exports into the same
  // Show Page), each entry naming its canvas; entries from before that live in `canvas`. Merge:
  // entries of other canvases stay; re-rendered shots replace their entries, and frames of this
  // canvas that no longer exist drop out.
  const known = new Set(all.map((f) => f.id));
  let previous = [];
  try {
    previous = JSON.parse(await readFile(manifestPath, 'utf8')).shots ?? [];
  } catch {
    previous = [];
  }
  const key = (s) => `${s.canvas ?? 'canvas'}:${s.id}.${s.theme}`;
  const fresh = new Map(
    shots.map((s) => [
      key({ ...s, canvas }),
      { id: s.id, file: s.file, title: s.title, status: s.status, theme: s.theme, lang, width: s.width, height: s.height, interaction: Boolean(s.hover || s.click?.length || s.press || s.drag || s.keyHold || s.safeArea), hash: s.hash, src: relative(dirname(manifestPath), s.png).split('\\').join('/'), canvas },
    ]),
  );
  const kept = previous.filter((s) => (s.canvas ?? 'canvas') !== canvas || (known.has(s.id) && !fresh.has(key(s))));
  const merged = [...kept, ...fresh.values()].sort((a, b) => key(a).localeCompare(key(b)));
  await mkdir(dirname(manifestPath), { recursive: true });
  await writeFile(manifestPath, JSON.stringify({ generatedAt: new Date().toISOString(), lang, shots: merged }, null, 2));
}
console.error(`DESIGN_SHOT_SUMMARY ${JSON.stringify({
  shard: shard ? `${shard.index}/${shard.total}` : '1/1',
  frames: all.length, selected: selectedCount, completed: completedCount,
  ms: Date.now() - started, failed,
})}`);
process.exit(failed ? 1 : 0);
