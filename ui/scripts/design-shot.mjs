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

async function mailWalk(base) {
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
  // The phone: the page is told that its pointer is a finger, and taps are real touch events.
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
  const open = async (extra = '', size = { width: 390, height: 844 }, frame = 'threads/lab/try') => {
    await page.setViewportSize(size);
    await page.goto(`${base}design.html?frame=${encodeURIComponent(frame)}&theme=${walkTheme}&lang=zh${extra}`);
    await page.waitForSelector('body[data-design-ready]', { timeout: 20_000 });
    await page.waitForTimeout(600);
  };
  const snap = (name) => page.screenshot({ path: join(dir, `${name}.${walkTheme}.png`) });
  const click = (selector) => page.click(selector, { timeout: 6_000 });
  const list = () => page.evaluate(() => [...document.querySelectorAll('[data-thread]')].map((row) => ({
    id: row.getAttribute('data-thread'),
    unread: row.hasAttribute('data-thread-unread'),
    posing: row.hasAttribute('data-thread-posing'),
    count: row.querySelector('[data-thread-count]')?.textContent ?? '',
    strange: Boolean(row.querySelector('[data-thread-strange]')),
    state: row.querySelector('[data-thread-state]')?.textContent ?? '',
    text: (row.textContent ?? '').slice(0, 60),
    height: Math.round(row.getBoundingClientRect().height),
  })));
  const thread = () => page.evaluate(() => ({
    subject: document.querySelector('[data-thread-subject]')?.textContent ?? null,
    status: [...document.querySelectorAll('[data-thread-status]')].map((each) => each.textContent),
    acts: [...document.querySelectorAll('[data-thread-acts] button')].map((each) => each.textContent || each.getAttribute('aria-label')),
    headAdded: document.querySelector('[data-thread-added]')?.textContent ?? null,
    // Where 加进通讯录 stands in the head, and where its answer stands afterwards: the same place.
    addAt: (() => { const box = (document.querySelector('[data-thread-act="add"]') ?? document.querySelector('[data-thread-added]'))?.getBoundingClientRect(); return box ? { left: Math.round(box.left), top: Math.round(box.top + window.scrollY), height: Math.round(box.height) } : null; })(),
    // 加进通讯录 stands once: how often it (or its mark) stands beside 发送.
    addBeside: document.querySelectorAll('[data-send-decision] [data-send="add"], [data-send-decision] [data-send-added]').length,
    // One row: every act's middle on one height.
    actsRows: new Set([...document.querySelectorAll('[data-thread-acts] > *')].map((each) => { const box = each.getBoundingClientRect(); return Math.round((box.top + box.height / 2) / 6); })).size,
    // Left edges: the subject, the first act's box, and its sign (a ghost alone must put its sign on the subject's edge).
    actsEdge: (() => {
      const left = (each) => (each ? Math.round(each.getBoundingClientRect().left) : null);
      const first = document.querySelector('[data-thread-acts] button');
      return { subject: left(document.querySelector('[data-thread-subject]')), box: left(first), sign: left(first?.querySelector('svg')) };
    })(),
    talk: document.querySelectorAll('[data-letter-talk] button').length,
    why: [...document.querySelectorAll('[data-asks-why]')].map((each) => each.textContent),
    signature: document.querySelector('[data-send-signature]')?.textContent ?? null,
    lastWords: [...document.querySelectorAll('[data-letter-open] [data-letter-body]')].map((each) => (each.textContent ?? '').slice(-18)).pop() ?? null,
    sheet: (() => { const box = document.querySelector('[data-thread-open]')?.getBoundingClientRect(); return box ? { left: Math.round(box.left), width: Math.round(box.width) } : null; })(),
    open: document.querySelectorAll('[data-letter-open]').length,
    folded: document.querySelectorAll('[data-letter-folded]').length,
    earlier: document.querySelector('[data-thread-earlier]')?.textContent ?? null,
    unproven: document.querySelectorAll('[data-unproven]').length,
    left: [...document.querySelectorAll('[data-letter-left]')].map((each) => each.textContent),
    waits: document.querySelectorAll('[data-letter-waits]').length,
    decision: [...document.querySelectorAll('[data-send-decision] button')].map((each) => each.textContent),
    state: [...document.querySelectorAll('[data-send-state], [data-letter-state]')].map((each) => each.textContent),
  }));
  const save = () => writeFile(join(dir, `mail.${walkTheme}.json`), JSON.stringify({ seen, notes, errors: [...new Set(errors)].slice(0, 30) }, null, 2));
  const step = async (name, run) => {
    let timer;
    try {
      await Promise.race([
        run(),
        new Promise((_, reject) => { timer = setTimeout(() => reject(new Error('took longer than 60 s')), 60_000); }),
      ]);
    } catch (error) {
      notes.push(`${name}: ${String(error).split('\n')[0]}`);
      await Promise.race([snap(`failed-${name.replace(/[^a-z0-9]+/gi, '-')}`).catch(() => {}), new Promise((done) => setTimeout(done, 5_000))]);
    } finally {
      clearTimeout(timer);
      await save().catch(() => {});
    }
  };
  await step('list', async () => {
    await open();
    seen.clock = await page.evaluate(() => ({ now: new Date().toISOString(), runs: Math.abs(Date.now() - (performance.timeOrigin + performance.now())) < 5_000 }));
    seen.tabs = await page.evaluate(() => [...document.querySelectorAll('[data-mail-tab]')].map((tab) => `${tab.textContent}${tab.getAttribute('aria-selected') === 'true' ? ' ✓' : ''}`));
    seen.list = await list();
    await snap('1-list');
  });
  await step('a thread of three', async () => {
    await click('[data-thread="t_chen"]');
    await page.waitForTimeout(500);
    seen.three = await thread();
    await snap('2-thread-three');
    await click('[data-letter-folded] >> nth=0');
    await page.waitForTimeout(400);
    seen.threeFirstOpen = await thread();
    await snap('2-thread-first-open');
    // The ⓘ at the row's end: what the buttons do, for a finger.
    seen.info = await page.evaluate(() => Boolean(document.querySelector('[data-thread-acts] button[aria-label]')));
    await click('[data-thread-back]');
    await page.waitForTimeout(500);
    seen.afterRead = (await list()).find((row) => row.id === 't_chen');
  });
  await step('a stranger, and the letter that waits', async () => {
    await click('[data-thread="t_zhou"]');
    await page.waitForTimeout(500);
    seen.waiting = await thread();
    await snap('3-waiting');
    await page.locator('[data-thread-acts] button[aria-label]').last().click({ timeout: 6_000 });
    await page.waitForTimeout(400);
    seen.infoWords = await page.evaluate(() => [...document.querySelectorAll('[role="dialog"] li, [data-radix-popper-content-wrapper] li')].map((each) => each.textContent));
    await snap('3-info-open');
    await page.keyboard.press('Escape');
    await page.waitForTimeout(300);
    await page.locator('[data-send-decision]').scrollIntoViewIfNeeded({ timeout: 5_000 });
    await snap('3-waiting-decision');
    // The signature: left out, and in again; the text above follows.
    await click('[data-send-signature] button');
    await page.waitForTimeout(300);
    seen.unsigned = (await thread()).lastWords;
    await click('[data-send-signature] button');
    await page.waitForTimeout(300);
    seen.signedAgain = (await thread()).lastWords;
    // The head offers 加进通讯录, so nothing beside 发送 repeats it; the line says the condition alone, no day of deletion.
    if (seen.waiting.addBeside !== 0) notes.push(`waiting: 加进通讯录 stands beside 发送 as well (${seen.waiting.addBeside})`);
    if (seen.waiting.status.join('|') !== '不在通讯录里') notes.push(`waiting: the status reads ${JSON.stringify(seen.waiting.status)}`);
    await click('[data-thread-act="add"]');
    await page.waitForTimeout(400);
    seen.afterAdd = await thread();
    seen.added = seen.afterAdd.headAdded;
    if (seen.added !== '已在通讯录') notes.push(`after 加进通讯录 the head says ${JSON.stringify(seen.added)}`);
    if (seen.afterAdd.addBeside !== 0) notes.push('after 加进通讯录 a mark stands beside 发送 too');
    if (Math.abs((seen.afterAdd.addAt?.top ?? -99) - (seen.waiting.addAt?.top ?? 99)) > 1) notes.push(`the answer to 加进通讯录 moved: ${JSON.stringify(seen.waiting.addAt)} -> ${JSON.stringify(seen.afterAdd.addAt)}`);
    await snap('3-added');
    await page.locator('[data-send-decision]').scrollIntoViewIfNeeded({ timeout: 5_000 });
    await click('[data-send="send"]');
    await page.waitForTimeout(350);
    seen.sending = await thread();
    await snap('3-sending');
    await page.waitForTimeout(1400);
    seen.sent = await thread();
    await snap('3-sent');
  });
  await step('the one in Li\'s name', async () => {
    await open();
    await click('[data-thread="t_posing"]');
    await page.waitForTimeout(500);
    seen.posing = await thread();
    await snap('4-posing');
  });
  await step('twelve, and a name', async () => {
    await open();
    await click('[data-thread="t_lin"]');
    await page.waitForTimeout(500);
    seen.twelve = await thread();
    await snap('5-twelve');
    await click('[data-thread-earlier]');
    await page.waitForTimeout(400);
    seen.twelveUnfolded = await thread();
    await snap('5-twelve-unfolded');
    await page.locator('[data-letter-open] [data-letter-name]').last().click({ timeout: 6_000 });
    await page.waitForTimeout(600);
    seen.narrowed = { rows: (await list()).map((row) => row.id), chip: await page.evaluate(() => document.querySelector('[data-mail-narrowed]')?.parentElement?.textContent ?? null) };
    await snap('5-narrowed');
    await click('[data-mail-narrowed]');
    await page.waitForTimeout(400);
  });
  await step('tabs, search, empty', async () => {
    await click('[data-mail-tab="strangers"]');
    await page.waitForTimeout(400);
    seen.strangers = await list();
    await snap('6-strangers');
    await click('[data-mail-tab="junk"]');
    await page.waitForTimeout(400);
    seen.junk = await list();
    await snap('6-junk');
    await click('[data-thread="t_prize"]');
    await page.waitForTimeout(500);
    seen.junkThread = await thread();
    await snap('6-junk-thread');
    await open();
    await page.fill('input[type="search"], input[placeholder]', '账单');
    await page.waitForTimeout(500);
    seen.search = (await list()).map((row) => row.id);
    await snap('6-search');
    await page.fill('input[type="search"], input[placeholder]', '发票');
    await page.waitForTimeout(500);
    seen.searchNone = await page.evaluate(() => document.querySelector('[data-mail-empty]')?.textContent ?? null);
    await snap('6-search-none');
    await open('&empty=1');
    seen.empty = await page.evaluate(() => document.querySelector('[data-mail-empty]')?.textContent ?? null);
    await snap('6-empty');
  });
  await step('the card in the chat', async () => {
    await open();
    await click('[data-thread="t_editor"]');
    await page.waitForTimeout(500);
    seen.outreach = await thread();
    // A thread we began has no head acts: there 加进通讯录 stands beside 发送.
    if (seen.outreach.addBeside !== 1) notes.push(`outreach: 加进通讯录 beside 发送 stands ${seen.outreach.addBeside} times`);
    await snap('7-outreach');
    await page.goto(`${base}design.html?frame=${encodeURIComponent('threads/lab/phone-card')}&theme=${walkTheme}&lang=zh`);
    await page.waitForSelector('body[data-design-ready]', { timeout: 20_000 });
    await page.waitForSelector('[data-send-card]', { timeout: 15_000 });
    await page.waitForTimeout(900);
    seen.cards = await page.evaluate(() => [...document.querySelectorAll('[data-send-card]')].map((card) => ({
      words: (card.textContent ?? '').slice(0, 50),
      whole: card.querySelector('[data-letter-whole]')?.textContent ?? null,
      buttons: [...card.querySelectorAll('[data-send-decision] button')].map((each) => each.textContent),
      warning: card.querySelector('[data-send-warning]')?.textContent ?? null,
      width: Math.round(card.getBoundingClientRect().width),
    })));
    await snap('7-cards');
    await click('[data-letter-whole] >> nth=0');
    await page.waitForTimeout(300);
    await click('[data-send="decline"] >> nth=0');
    await page.waitForTimeout(400);
    seen.cardsAfter = await page.evaluate(() => [...document.querySelectorAll('[data-send-card]')].map((card) => card.querySelector('[data-send-state]')?.textContent ?? [...card.querySelectorAll('[data-send-decision] button')].map((each) => each.textContent).join(' ')));
    await snap('7-cards-after');
  });
  await page.close().catch(() => {});
  // The desk: a page of its own, with the pointer the machine has.
  page = await context.newPage();
  watch(page);
  await step('desktop', async () => {
    await open('', { width: 1440, height: 900 }, 'threads/lab/try-desk');
    const column = () => page.evaluate(() => {
      const first = document.querySelector('[data-thread]');
      const box = first?.getBoundingClientRect();
      return box ? { left: Math.round(box.left), width: Math.round(box.width) } : null;
    });
    seen.deskBefore = { column: await column(), nothing: await page.evaluate(() => document.querySelector('[data-mail-nothing-open]')?.textContent ?? null) };
    await snap('9-desk');
    await click('[data-thread="t_zhou"]');
    await page.waitForTimeout(500);
    seen.deskAfter = { column: await column(), thread: await thread(), pane: await page.evaluate(() => { const box = document.querySelector('[data-mail-thread-pane]')?.getBoundingClientRect(); return box ? { left: Math.round(box.left), width: Math.round(box.width) } : null; }) };
    await snap('9-desk-thread');
    const act = await page.locator('[data-thread-act="add"]').boundingBox({ timeout: 5_000 });
    await page.mouse.move(act.x + act.width / 2, act.y + act.height / 2);
    await page.waitForTimeout(700);
    seen.explained = await page.evaluate(() => document.querySelector('[data-explained]')?.textContent ?? null);
    await snap('9-desk-explained');
    await page.mouse.move(10, 10);
    await page.waitForTimeout(300);
    seen.explainedGone = await page.evaluate(() => document.querySelector('[data-explained]') === null);
    await click('[data-thread="t_posing"]');
    await page.waitForTimeout(500);
    seen.deskPosing = (await thread()).actsEdge;
    await snap('9-desk-posing');
    await click('[data-thread="t_lin"]');
    await page.waitForTimeout(500);
    await snap('9-desk-twelve');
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
  if (lang === 'zh' && prefixes.length > 0 && prefixes.every((each) => each.startsWith('threads/lab'))) {
    const built = spawnSync(process.execPath, [join(uiRoot, 'scripts', 'design-build-lab.scratch.mjs'), join(out, '_mail'), 'threads/lab', 'abilities/mail'], { cwd: uiRoot, stdio: 'inherit', timeout: 300_000 });
    if (built.status !== 0) failed = true;
    // Over the built page, not the canvas's: he gets the built one.
    const page = await serveBuilt(join(out, '_mail'));
    await Promise.race([
      mailWalk(page.base).catch((error) => console.error(`mail walk: ${String(error)}`)),
      new Promise((done) => setTimeout(done, 480_000)),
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
