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
import { dirname, extname, join, relative, resolve } from 'node:path';
import { createServer as createHttpServer } from 'node:http';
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
      await page.waitForTimeout(Math.max(800, frame.hoverWait ?? 0));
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
} catch (error) {
  failed = true;
  console.error(String(error));
} finally {
  await browser.close();
  await server.close();
}

// SCRATCH (the voice lab), never merged: the BUILT page walked on a phone's width with real sounds beside it,
// as the page that holds it has them. Three sounds are made here (a second of a low tone); the fourth is
// left out, so that one tap meets a sound that cannot be loaded. What was seen goes to `_walk/voice.json`.
function tone(seconds) {
  const rate = 8000;
  const count = Math.round(rate * seconds);
  const wav = Buffer.alloc(44 + count * 2);
  wav.write('RIFF', 0); wav.writeUInt32LE(36 + count * 2, 4); wav.write('WAVEfmt ', 8); wav.writeUInt32LE(16, 16);
  wav.writeUInt16LE(1, 20); wav.writeUInt16LE(1, 22); wav.writeUInt32LE(rate, 24); wav.writeUInt32LE(rate * 2, 28);
  wav.writeUInt16LE(2, 32); wav.writeUInt16LE(16, 34); wav.write('data', 36); wav.writeUInt32LE(count * 2, 40);
  for (let i = 0; i < count; i += 1) wav.writeInt16LE(Math.round(Math.sin((i / rate) * 2 * Math.PI * 220) * 1500), 44 + i * 2);
  return wav;
}
async function voiceWalk() {
  const dir = join(out, '_walk');
  await mkdir(join(dir, 'sounds'), { recursive: true });
  for (const id of ['longanhuan', 'longanlingxin', 'longanfengyue']) await writeFile(join(dir, 'sounds', `${id}_02_weather.mp3`), tone(1.2));
  const root = resolve(out);
  const types = { '.html': 'text/html; charset=utf-8', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml', '.json': 'application/json', '.png': 'image/png', '.mp3': 'audio/wav', '.woff2': 'font/woff2' };
  const built = createHttpServer(async (request, response) => {
    const file = resolve(root, `.${decodeURIComponent(new URL(request.url ?? '/', 'http://built').pathname)}`);
    if (!file.startsWith(root)) return void response.writeHead(403).end();
    // Read first: a file that is not there must answer 404, not break off a begun answer.
    const body = await readFile(file).catch(() => null);
    if (body === null) return void response.writeHead(404).end();
    response.writeHead(200, { 'content-type': types[extname(file)] ?? 'application/octet-stream' }).end(body);
  });
  await new Promise((done) => built.listen(0, '127.0.0.1', done));
  const walker = await launchSafeBrowser({ contextOptions: { viewport: { width: 390, height: 844 }, deviceScaleFactor: 2 } });
  const seen = {};
  const errors = [];
  const address = (more = '') => `http://127.0.0.1:${built.address().port}/_voice/design.html?frame=voice%2Flab%2Ftry&theme=light&lang=zh&sounds=..%2F_walk%2Fsounds%2F${more}`;
  const opened = async (more) => {
    const page = await walker.context.newPage();
    page.on('pageerror', (error) => errors.push(String(error)));
    await page.goto(address(more));
    await page.locator('[data-partner-voice]').waitFor({ timeout: 30_000 });
    return page;
  };
  try {
    const page = await opened();
    const stateOf = (id) => page.evaluate((voice) => document.querySelector(`[data-voice="${voice}"]`)?.getAttribute('data-voice-state') ?? null, id);
    const checked = () => page.evaluate(() => document.querySelector('[data-voice][aria-checked="true"]')?.getAttribute('data-voice') ?? null);
    const tap = (id) => page.locator(`[data-voice="${id}"]`).click({ timeout: 10_000 });
    const row = () => page.locator('[data-partner-voice]').innerText();
    // 「它的设置」 of the main partner: the row, first of its group.
    seen.rowBefore = await row();
    seen.rowsOfItsGroup = await page.evaluate(() => [...(document.querySelector('[data-partner-voice]')?.parentElement?.children ?? [])].map((each) => each.textContent));
    await page.screenshot({ path: join(dir, 'voice-settings.png'), fullPage: true });
    await page.locator('[data-partner-voice]').click();
    await page.locator('[data-voice-sheet]').waitFor({ timeout: 10_000 });
    seen.atOpen = { checked: await checked(), where: await page.locator('[data-voice-where]').innerText() };
    // A tap: it speaks and is chosen; the sound ends by itself.
    await tap('longanhuan');
    await page.waitForTimeout(300);
    seen.afterTap = { state: await stateOf('longanhuan'), checked: await checked() };
    await page.screenshot({ path: join(dir, 'voice-speaking.png') });
    await page.waitForTimeout(2200);
    seen.afterItsEnd = { state: await stateOf('longanhuan'), checked: await checked() };
    // A tap on the one that speaks stops it.
    await tap('longanfengyue');
    await page.waitForTimeout(300);
    seen.second = await stateOf('longanfengyue');
    await tap('longanfengyue');
    await page.waitForTimeout(200);
    seen.secondTappedAgain = { state: await stateOf('longanfengyue'), checked: await checked() };
    // One whose sound is not there: chosen, and the row says that it did not sound.
    await tap('xunanchuan');
    await page.waitForTimeout(1200);
    seen.missing = { state: await stateOf('xunanchuan'), checked: await checked(), row: await page.locator('[data-voice="xunanchuan"]').innerText() };
    // Two taps at once: the first is cut off, and is not called failed for it.
    await tap('longanhuan');
    await tap('longanlingxin');
    await page.waitForTimeout(400);
    seen.twoAtOnce = { first: await stateOf('longanhuan'), second: await stateOf('longanlingxin'), missingStill: await stateOf('xunanchuan'), checked: await checked() };
    await tap('longanfengyue');
    await page.waitForTimeout(300);
    // Closed while it speaks: silence, and the row bears the new name.
    await page.keyboard.press('Escape');
    await page.waitForTimeout(600);
    seen.rowAfter = await row();
    // The way there, as today: close the settings, its card, ⋯, 它的设置.
    await page.locator('[data-partner-detail] button[aria-label="关闭"]').first().click({ timeout: 10_000 });
    await page.locator('[data-partner-menu]').click({ timeout: 10_000 });
    seen.cardMenu = await page.locator('[role="group"]').last().innerText();
    await page.screenshot({ path: join(dir, 'voice-card-menu.png') });
    await page.locator('a[href^="/agents?agent="]').click({ timeout: 10_000 });
    await page.locator('[data-partner-voice]').waitFor({ timeout: 10_000 });
    seen.backOnSettings = await row();
    await page.close();
    // A choice that cannot be saved: the mark goes back, and the row says so.
    const refused = await opened('&nosave=longanfengyue');
    await refused.locator('[data-partner-voice]').click();
    await refused.locator('[data-voice="longanfengyue"]').click({ timeout: 10_000 });
    await refused.waitForTimeout(250);
    const markAtOnce = await refused.evaluate(() => document.querySelector('[data-voice][aria-checked="true"]')?.getAttribute('data-voice') ?? null);
    await refused.waitForTimeout(1300);
    seen.notSaved = {
      markAtOnce,
      markAfter: await refused.evaluate(() => document.querySelector('[data-voice][aria-checked="true"]')?.getAttribute('data-voice') ?? null),
      row: await refused.locator('[data-voice="longanfengyue"]').innerText(),
    };
    await refused.screenshot({ path: join(dir, 'voice-not-saved.png') });
    await refused.keyboard.press('Escape');
    await refused.waitForTimeout(500);
    seen.notSaved.rowAfterClose = await refused.locator('[data-partner-voice]').innerText();
  } catch (error) {
    errors.push(String(error));
  }
  await writeFile(join(dir, 'voice.json'), JSON.stringify({ seen, errors }, null, 2));
  await walker.close();
  built.close();
}

// SCRATCH (the voice lab), never merged: the page to hold as a small static app beside the pictures.
if (prefixes.some((prefix) => prefix.startsWith('voice/lab')) && lang === 'zh') {
  const built = spawnSync(process.execPath, [join(uiRoot, 'scripts', 'design-build-voice.scratch.mjs'), join(out, '_voice')], { cwd: uiRoot, stdio: 'inherit', timeout: 300_000 });
  if (built.status !== 0) console.error(`voice build: exit ${built.status}`);
  else await Promise.race([voiceWalk().catch((error) => console.error(`voice walk: ${String(error)}`)), new Promise((done) => setTimeout(done, 120_000))]);
}

// SCRATCH (the read-aloud lab), never merged: the BUILT chat walked at a phone's width with sounds beside it,
// as the page that holds it has them. Two sentences sound (a tone each); the third is left out, so that one
// tap meets a sound that does not come. What was seen goes to `_walk/aloud.json`.
async function aloudWalk() {
  const dir = join(out, '_walk');
  await mkdir(join(dir, 'aloud-sounds'), { recursive: true });
  await writeFile(join(dir, 'aloud-sounds', 'longanlingxin_02_weather.mp3'), tone(2.5));
  await writeFile(join(dir, 'aloud-sounds', 'longanlingxin_01_schedule.mp3'), tone(6));
  const root = resolve(out);
  const types = { '.html': 'text/html; charset=utf-8', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml', '.json': 'application/json', '.png': 'image/png', '.mp3': 'audio/wav', '.woff2': 'font/woff2' };
  const built = createHttpServer(async (request, response) => {
    const file = resolve(root, `.${decodeURIComponent(new URL(request.url ?? '/', 'http://built').pathname)}`);
    if (!file.startsWith(root)) return void response.writeHead(403).end();
    const body = await readFile(file).catch(() => null);
    if (body === null) return void response.writeHead(404).end();
    response.writeHead(200, { 'content-type': types[extname(file)] ?? 'application/octet-stream' }).end(body);
  });
  await new Promise((done) => built.listen(0, '127.0.0.1', done));
  const seen = {};
  const errors = [];
  const address = (frame, more = '') => `http://127.0.0.1:${built.address().port}/_aloud/design.html?frame=aloud%2Flab%2F${frame}&theme=light&sounds=..%2F_walk%2Faloud-sounds%2F&wait=900${more.includes('lang=') ? '' : '&lang=zh'}${more}`;
  const bubble = (id) => `[data-message-id="${id}"] [data-message-bubble]`;
  const opened = async (walker, frame, more) => {
    const page = await walker.context.newPage();
    page.on('pageerror', (error) => errors.push(String(error)));
    // Every sound the page makes can be asked how it stands.
    await page.addInitScript(() => {
      const Real = window.Audio;
      window.__sounds = [];
      window.Audio = function Audio(...args) {
        const made = new Real(...args);
        window.__sounds.push(made);
        return made;
      };
    });
    await page.goto(address(frame, more));
    await page.locator(bubble('m_weather')).waitFor({ timeout: 30_000 });
    await page.waitForTimeout(400);
    return page;
  };
  const part = async (name, what) => {
    try {
      await what();
    } catch (error) {
      errors.push(`${name}: ${String(error)}`);
    }
  };
  const mark = (page) => page.evaluate(() => {
    const el = document.querySelector('[data-aloud]');
    const line = document.querySelector('[data-aloud-line]');
    return {
      phase: el?.getAttribute('data-aloud') ?? null,
      on: (el ?? line)?.closest('[data-message-id]')?.getAttribute('data-message-id') ?? null,
      line: line ? `${line.getAttribute('data-aloud-line')}: ${line.textContent}` : null,
      sounds: (window.__sounds ?? []).map((each) => ({ file: each.src.split('/').pop(), paused: each.paused, at: Math.round(each.currentTime * 10) / 10, ended: each.ended })),
    };
  });
  const bar = (page) => page.evaluate(() => {
    const el = document.querySelector('[data-message-bar]');
    if (!el) return null;
    const row = el.lastElementChild;
    const box = el.getBoundingClientRect();
    return {
      window: window.innerWidth,
      left: Math.round(box.left),
      right: Math.round(box.right),
      width: Math.round(box.width),
      rowNeeds: row.scrollWidth,
      rowHas: row.clientWidth,
      items: [...row.querySelectorAll('button')].map((each) => `${each.textContent} ${Math.round(each.getBoundingClientRect().width)}`),
      form: row.getAttribute('data-bar-row'),
      iconsShown: [...row.querySelectorAll('svg')].filter((each) => each.getClientRects().length).length,
      lastEndsAt: Math.round([...row.querySelectorAll('button')].pop().getBoundingClientRect().right),
    };
  });
  const read = async (page, id) => {
    await page.locator(bubble(id)).click({ timeout: 10_000 });
    await page.locator('[data-bar-read]').click({ timeout: 10_000 });
  };
  const until = async (page, selector, limit = 8000) => {
    const from = Date.now();
    await page.locator(selector).first().waitFor({ timeout: limit });
    return Date.now() - from;
  };
  const gone = async (page, selector, limit = 12_000) => {
    const from = Date.now();
    await page.locator(selector).first().waitFor({ state: 'detached', timeout: limit });
    return Date.now() - from;
  };

  const phone = await launchSafeBrowser({ contextOptions: { viewport: { width: 375, height: 812 }, deviceScaleFactor: 2 } });
  await part('the way', async () => {
    const page = await opened(phone, 'try-small');
    seen.before = await mark(page);
    await page.locator(bubble('m_weather')).click();
    await page.locator('[data-message-bar]').waitFor({ timeout: 10_000 });
    await page.waitForTimeout(300);
    seen.bar375 = await bar(page);
    await page.screenshot({ path: join(dir, 'aloud-1-bar.png') });
    await page.locator('[data-bar-read]').click();
    await page.waitForTimeout(250);
    seen.afterTap = { ...(await mark(page)), barStillThere: await page.locator('[data-message-bar]').count() };
    await page.screenshot({ path: join(dir, 'aloud-2-waiting.png') });
    seen.msToSpeaking = 250 + await until(page, '[data-aloud="speaking"]');
    await page.waitForTimeout(300);
    seen.speaking = await mark(page);
    await page.screenshot({ path: join(dir, 'aloud-3-speaking.png') });
    seen.msToItsEnd = await gone(page, '[data-aloud]');
    seen.afterItsEnd = await mark(page);
    // Another message read: the first stops.
    await read(page, 'm_schedule');
    await until(page, '[data-aloud="speaking"]');
    await read(page, 'm_weather');
    await page.waitForTimeout(200);
    seen.another = await mark(page);
    seen.marksAtOnce = await page.locator('[data-aloud]').count();
    await until(page, '[data-aloud="speaking"]');
    // A tap on the bars stops it.
    await page.locator('[data-aloud]').click();
    await page.waitForTimeout(200);
    seen.barsTapped = await mark(page);
    // The bar of the one that is read says 「停下」.
    await read(page, 'm_schedule');
    await until(page, '[data-aloud="speaking"]');
    await page.locator(bubble('m_schedule')).click();
    await page.locator('[data-message-bar]').waitFor({ timeout: 10_000 });
    await page.waitForTimeout(300);
    seen.barWhileRead = await bar(page);
    await page.screenshot({ path: join(dir, 'aloud-4-stop-in-bar.png') });
    await page.locator('[data-bar-read]').click();
    await page.waitForTimeout(200);
    seen.stoppedFromBar = await mark(page);
    // Stopped before the first sound: nothing sounds later.
    await read(page, 'm_weather');
    await page.waitForTimeout(250);
    await page.locator('[data-aloud="waiting"]').click();
    await page.waitForTimeout(1500);
    seen.stoppedWhileWaiting = await mark(page);
    // One whose sound does not come: a line in the same place, gone by itself.
    await read(page, 'm_release');
    await until(page, '[data-aloud-line]');
    seen.missing = await mark(page);
    await page.screenshot({ path: join(dir, 'aloud-5-not-read.png') });
    seen.msLineStood = await gone(page, '[data-aloud-line]');
    await page.close();
  });
  await part('leaving', async () => {
    // Leaving the chat stops it.
    const page = await opened(phone, 'try-small');
    await read(page, 'm_schedule');
    await until(page, '[data-aloud="speaking"]');
    await page.locator('button:has(svg.lucide-arrow-left)').first().click({ timeout: 10_000 });
    await page.locator(bubble('m_weather')).waitFor({ timeout: 10_000 });
    await page.waitForTimeout(400);
    seen.afterLeaving = await mark(page);
    await page.close();
  });
  await part('used up', async () => {
    const page = await opened(phone, 'try-small', '&aloud=used');
    await read(page, 'm_weather');
    await page.waitForTimeout(250);
    const atOnce = await mark(page);
    await until(page, '[data-aloud-line]');
    seen.usedUp = { atOnce: atOnce.phase, ...(await mark(page)) };
    await page.screenshot({ path: join(dir, 'aloud-6-used-up.png') });
    seen.usedUp.msLineStood = await gone(page, '[data-aloud-line]');
    await page.close();
  });
  await part('not set up', async () => {
    const page = await opened(phone, 'try-small', '&aloud=off');
    await page.locator(bubble('m_weather')).click();
    await page.locator('[data-message-bar]').waitFor({ timeout: 10_000 });
    await page.waitForTimeout(300);
    seen.notSetUp = { ...(await bar(page)), readItems: await page.locator('[data-bar-read]').count() };
    await page.close();
  });
  await part('his own', async () => {
    const page = await opened(phone, 'try-small');
    await page.locator('[data-message-id="u_weather"] [data-own-bubble]').click();
    await page.locator('[data-message-bar]').waitFor({ timeout: 10_000 });
    await page.waitForTimeout(300);
    seen.hisOwn = { ...(await bar(page)), readItems: await page.locator('[data-bar-read]').count() };
    await page.close();
  });
  // How the row of five stands at other widths, and in English.
  seen.widths = {};
  for (const [width, more] of [[320, ''], [360, ''], [375, ''], [390, ''], [430, ''], [320, '&lang=en'], [360, '&lang=en'], [375, '&lang=en'], [390, '&lang=en'], [430, '&lang=en'], [768, '&lang=en']]) {
    await part(`width ${width}${more}`, async () => {
      const page = await opened(phone, 'try-small', more);
      await page.setViewportSize({ width, height: 812 });
      await page.waitForTimeout(300);
      await page.locator(bubble('m_weather')).click();
      await page.locator('[data-message-bar]').waitFor({ timeout: 10_000 });
      await page.waitForTimeout(300);
      seen.widths[`${width}${more.replace('&lang=', ' ')}`] = await bar(page);
      if (more) await page.screenshot({ path: join(dir, `aloud-bar-en-${width}.png`) });
      await page.close();
    });
  }
  await phone.close();

  const desk = await launchSafeBrowser({ contextOptions: { viewport: { width: 1280, height: 800 }, deviceScaleFactor: 1 } });
  await part('with a mouse', async () => {
    const page = await opened(desk, 'try-desk');
    await page.locator(bubble('m_weather')).hover();
    await page.waitForTimeout(400);
    const beside = () => page.evaluate(() => {
      const el = document.querySelector('[data-beside-read]');
      const box = el?.getBoundingClientRect();
      const bubbleBox = document.querySelector('[data-message-id="m_weather"] [data-message-bubble]').getBoundingClientRect();
      return el ? { label: el.getAttribute('aria-label'), hidden: el.hidden, left: Math.round(box.left), top: Math.round(box.top), bubbleRight: Math.round(bubbleBox.right), siblings: el.parentElement.children.length } : null;
    });
    seen.beside = await beside();
    await page.screenshot({ path: join(dir, 'aloud-7-desk-beside.png') });
    await page.locator('[data-beside-read]').click({ timeout: 10_000 });
    await page.waitForTimeout(250);
    seen.deskAfterClick = { ...(await mark(page)), beside: await beside() };
    await until(page, '[data-aloud="speaking"]');
    await page.screenshot({ path: join(dir, 'aloud-8-desk-speaking.png') });
    await page.locator(bubble('m_weather')).hover();
    await page.locator('[data-beside-read]').click({ timeout: 10_000 });
    await page.waitForTimeout(200);
    seen.deskStopped = await mark(page);
    // His own bubble has two small buttons, as today.
    await page.locator('[data-message-id="u_weather"] [data-own-bubble]').hover();
    await page.waitForTimeout(400);
    seen.besideHisOwn = await page.evaluate(() => ({ read: document.querySelectorAll('[data-beside-read]').length, small: document.querySelectorAll('button[aria-label="引用"]').length }));
    await page.close();
  });
  await desk.close();
  await writeFile(join(dir, 'aloud.json'), JSON.stringify({ seen, errors }, null, 2));
  built.close();
}

// SCRATCH (the read-aloud lab), never merged: the chat to hold as a small static app beside the pictures.
if (prefixes.some((prefix) => prefix.startsWith('aloud/lab')) && lang === 'zh') {
  const built = spawnSync(process.execPath, [join(uiRoot, 'scripts', 'design-build-aloud.scratch.mjs'), join(out, '_aloud')], { cwd: uiRoot, stdio: 'inherit', timeout: 300_000 });
  if (built.status !== 0) console.error(`aloud build: exit ${built.status}`);
  else await Promise.race([aloudWalk().catch((error) => console.error(`aloud walk: ${String(error)}`)), new Promise((done) => setTimeout(done, 300_000))]);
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
