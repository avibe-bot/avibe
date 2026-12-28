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
import { dirname, join, relative, resolve } from 'node:path';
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
async function todoWalk() {
  const dir = join(out, '_walk');
  await mkdir(dir, { recursive: true });
  const seen = {};
  const notes = [];
  const walkTheme = theme === 'dark' ? 'dark' : 'light';
  const page = await context.newPage();
  const errors = [];
  page.on('console', (message) => { if (message.type() === 'error') errors.push(message.text()); });
  page.on('pageerror', (error) => errors.push(String(error)));
  const cdp = await context.newCDPSession(page);
  const touch = async (on) => {
    await cdp.send('Emulation.setTouchEmulationEnabled', { enabled: on, maxTouchPoints: 5 });
    await cdp.send('Emulation.setEmitTouchEventsForMouse', { enabled: on, configuration: 'mobile' });
  };
  const open = async (extra = '', size = { width: 390, height: 844 }) => {
    await page.setViewportSize(size);
    await page.goto(`${base}design.html?frame=${encodeURIComponent('todo/lab/try')}&theme=${walkTheme}&lang=zh${extra}`);
    await page.waitForSelector('body[data-design-ready]', { timeout: 20_000 });
    await page.waitForTimeout(500);
  };
  const snap = (name) => page.screenshot({ path: join(dir, `${name}.${walkTheme}.png`) });
  const list = () => page.evaluate(() => [...document.querySelectorAll('[data-todo-tab] [data-todo]')].map((row) => ({
    what: row.querySelector('a')?.textContent ?? '',
    hurry: row.querySelector('[data-hurry]')?.textContent ?? '',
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
  const step = async (name, run) => {
    try {
      await run();
    } catch (error) {
      notes.push(`${name}: ${String(error).split('\n')[0]}`);
      await snap(`failed-${name}`).catch(() => {});
    }
  };
  await touch(true);
  await step('list', async () => {
    await open();
    seen.coarse = await page.evaluate(() => ({ coarse: matchMedia('(pointer: coarse)').matches, fine: matchMedia('(hover: hover) and (pointer: fine)').matches }));
    seen.tabs = await page.evaluate(() => [...document.querySelectorAll('[data-inbox-filter]')].map((tab) => tab.textContent));
    seen.list = await list();
    await snap('1-list');
  });
  await step('long press', async () => {
    const row = await box('[data-todo] >> nth=1');
    await page.mouse.move(row.x + row.width / 2, row.y + row.height / 2);
    await page.mouse.down();
    await page.waitForTimeout(750);
    await page.mouse.up();
    await page.waitForTimeout(450);
    seen.sheet = await page.evaluate(() => [...document.querySelectorAll('[role="dialog"] button')].map((each) => `${each.textContent}${each.getAttribute('aria-checked') === 'true' ? ' ✓' : ''}`));
    await snap('5-sheet');
    await page.click('[data-hurry-choice="urgent"]');
    await page.waitForTimeout(700);
    seen.afterHurry = await list();
    await snap('5-after-urgent');
  });
  await step('swipe', async () => {
    const rows = await list();
    const row = await box(`[data-todo] >> nth=${rows.length - 2}`);
    const y = row.y + row.height / 2;
    await page.mouse.move(row.x + row.width - 30, y);
    await page.mouse.down();
    for (let dx = 0; dx <= 170; dx += 17) {
      await page.mouse.move(row.x + row.width - 30 - dx, y + (dx > 60 ? 3 : 0));
      await page.waitForTimeout(16);
    }
    await page.waitForTimeout(200);
    await snap('4-swipe-held');
    await page.mouse.up();
    await page.waitForTimeout(900);
    seen.afterSwipe = { before: rows.length, after: (await list()).length };
    await snap('4-after-swipe');
    await page.click('[data-folded="crossed"] button');
    await page.waitForTimeout(400);
    seen.crossed = await page.evaluate(() => [...document.querySelectorAll('[data-crossed]')].map((row) => row.textContent));
    await snap('4-crossed-open');
    await page.click('[data-put-back] >> nth=0');
    await page.waitForTimeout(700);
    seen.afterPutBack = (await list()).length;
  });
  await step('vertical scroll is not a swipe', async () => {
    const row = await box('[data-todo] >> nth=0');
    const before = (await list()).length;
    await page.mouse.move(row.x + row.width / 2, row.y + row.height / 2);
    await page.mouse.down();
    for (let dy = 0; dy <= 120; dy += 12) {
      await page.mouse.move(row.x + row.width / 2 - (dy > 40 ? 30 : 0), row.y + row.height / 2 + dy);
      await page.waitForTimeout(16);
    }
    await page.mouse.up();
    await page.waitForTimeout(500);
    seen.afterDownThenAcross = { before, after: (await list()).length, dialog: await page.locator('[role="dialog"]').count() };
  });
  await step('open and answer', async () => {
    await open();
    const first = await list();
    await page.click('[data-todo] >> nth=1');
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
    await page.click('[data-bar-keep]');
    await page.waitForTimeout(400);
    seen.marksAfterKeep = await page.evaluate(() => [...document.querySelectorAll('[data-todo-marks]')].map((each) => `${each.textContent}${each.querySelector('[data-kept-mark]') ? ' +kept' : ''}`));
    await snap('2-kept');
    const reply = await page.evaluate(() => [...document.querySelectorAll('button')].find((each) => /^👍/.test(each.textContent ?? ''))?.textContent ?? null);
    seen.reply = reply;
    if (reply) await page.click(`button:has-text("${reply}")`);
    await page.waitForTimeout(1200);
    await snap('3-after-button');
    await page.click(`button[aria-label="${await page.evaluate(() => window.__DESIGN__?.t('chat.back') ?? 'Back')}"]`);
    await page.waitForTimeout(900);
    seen.afterAnswer = { before: first.length, after: (await list()).length };
    await snap('3-back-in-list');
    await page.click('[data-folded="crossed"] button');
    await page.waitForTimeout(400);
    seen.crossedAfterAnswer = await page.evaluate(() => [...document.querySelectorAll('[data-crossed]')].map((row) => row.textContent));
    await snap('3-crossed-after-answer');
  });
  await step('kept in search', async () => {
    await page.click('[data-inbox-control] >> nth=0');
    await page.waitForTimeout(800);
    seen.kept = await page.evaluate(() => [...document.querySelectorAll('[data-kept]')].map((row) => row.textContent));
    await snap('7-search-kept');
    await page.click('[data-kept] >> nth=0');
    await page.waitForTimeout(1200);
    seen.keptOpens = await page.evaluate(() => document.querySelectorAll('[data-message-bubble]').length);
    await snap('7-kept-opens');
  });
  await step('add himself', async () => {
    await open();
    await page.click('[data-todo-kind="ending"]');
    await page.waitForTimeout(1200);
    seen.endCard = await page.evaluate(() => document.querySelector('[data-end-topic-card]')?.textContent ?? null);
    await snap('6-end-card');
    const bubble = await box('[data-message-bubble] >> nth=0');
    await page.mouse.click(bubble.x + 40, bubble.y + 16);
    await page.waitForTimeout(450);
    await page.click('[data-bar-todo]');
    await page.waitForTimeout(500);
    seen.marksAfterAdd = await page.evaluate(() => [...document.querySelectorAll('[data-todo-marks]')].map((each) => each.textContent));
    await snap('2-added');
    await page.click('[data-end-topic="end"]');
    await page.waitForTimeout(1500);
    seen.afterEnd = await list();
    await snap('6-after-end');
  });
  await step('variants', async () => {
    await open('&form=b');
    await snap('1-list-chip');
    await open('&endings=3');
    seen.endings = await page.evaluate(() => document.querySelector('[data-folded="endings"]')?.textContent ?? null);
    await snap('6-list-endings-folded');
    await page.click('[data-folded="endings"] button');
    await page.waitForTimeout(400);
    await snap('6-list-endings-open');
    await open('&empty=1');
    await snap('1-list-empty');
  });
  await step('desktop', async () => {
    await touch(false);
    await open('', { width: 1280, height: 800 });
    seen.desk = await page.evaluate(() => ({ fine: matchMedia('(hover: hover) and (pointer: fine)').matches, rows: document.querySelectorAll('[data-todo]').length, sidebar: Boolean(document.querySelector('aside')) }));
    await snap('9-desk');
    const row = await box('[data-todo] >> nth=1');
    await page.mouse.move(row.x + row.width / 2, row.y + row.height / 2);
    await page.waitForTimeout(350);
    await snap('9-desk-hover');
    await page.click('[data-todo] >> nth=1 >> [data-todo-menu]');
    await page.waitForTimeout(400);
    await snap('9-desk-menu');
  });
  await writeFile(join(dir, `todo.${walkTheme}.json`), JSON.stringify({ seen, notes, errors: [...new Set(errors)].slice(0, 30) }, null, 2));
  await page.close();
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
  // SCRATCH (the 待办 lab): the prototype walked by a finger, with pictures and what was measured.
  if (lang === 'zh' && prefixes.length > 0 && prefixes.every((each) => each.startsWith('todo/lab'))) await todoWalk();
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
// SCRATCH (the 待办 lab): the page to hold, as a small static app beside the pictures.
if (lang === 'zh' && prefixes.length > 0 && prefixes.every((each) => each.startsWith('todo/lab'))) {
  const built = spawnSync(process.execPath, [join(uiRoot, 'scripts', 'design-build-todo.scratch.mjs'), join(out, '_todo')], { cwd: uiRoot, stdio: 'inherit' });
  if (built.status !== 0) failed = true;
}
console.error(`DESIGN_SHOT_SUMMARY ${JSON.stringify({
  shard: shard ? `${shard.index}/${shard.total}` : '1/1',
  frames: all.length, selected: selectedCount, completed: completedCount,
  ms: Date.now() - started, failed,
})}`);
process.exit(failed ? 1 : 0);
