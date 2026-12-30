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

// SCRATCH (a new device), never merged: the BUILT page to hold, walked as three pages of one browser: the
// known device, the new device and the mail, which share one state. What was seen goes to `_walk/newdevice.json`.
async function newDeviceWalk() {
  const dir = join(out, '_walk');
  await mkdir(dir, { recursive: true });
  const root = resolve(out);
  const types = { '.html': 'text/html; charset=utf-8', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml', '.json': 'application/json', '.png': 'image/png', '.woff2': 'font/woff2' };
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
  const address = (frame) => `http://127.0.0.1:${built.address().port}/_newdevice/design.html?frame=device%2Fnew%2F${frame}&theme=light&lang=zh`;
  const walker = await launchSafeBrowser({ contextOptions: { viewport: { width: 390, height: 844 }, deviceScaleFactor: 2 } });
  const open = async (frame, ready) => {
    const page = await walker.context.newPage();
    page.on('pageerror', (error) => errors.push(`${frame}: ${String(error)}`));
    await page.goto(address(frame));
    await page.locator(ready).first().waitFor({ timeout: 40_000 });
    await page.waitForTimeout(400);
    return page;
  };
  const part = async (name, what) => {
    try {
      await what();
    } catch (error) {
      errors.push(`${name}: ${String(error).slice(0, 400)}`);
    }
  };
  const text = (page, selector) => page.locator(selector).first().innerText({ timeout: 8000 }).catch(() => null);
  const count = (page, selector) => page.locator(selector).count();
  const names = (page) => page.evaluate(() => [...document.querySelectorAll('section button .truncate.font-medium')].map((each) => each.textContent));
  let known, fresh, mail;
  await part('open', async () => {
    known = await open('try-known', '[data-guard]');
    fresh = await open('try-new', '[data-new-device="idle"]');
    mail = await open('try-mail', '[data-mail-pane="empty"]');
    seen.atStart = { switchOn: await known.locator('[data-guard] [role="switch"]').getAttribute('aria-checked'), devices: await names(known) };
  });
  await part('switch off: it signs in', async () => {
    await fresh.locator('[data-new-sign-in]').click();
    await fresh.locator('[data-mail-pane], nav, [data-testid]').first().waitFor({ timeout: 15_000 }).catch(() => undefined);
    await fresh.waitForTimeout(900);
    seen.offSignedIn = {
      newDevicePage: await fresh.evaluate(() => ({ waiting: Boolean(document.querySelector('[data-wait-page]')), idle: Boolean(document.querySelector('[data-new-device]')), text: document.body.innerText.slice(0, 80) })),
      cardOnKnown: await count(known, '[data-knock-card]'),
      devices: await names(known),
      mailRow: await text(mail, '[data-mail-row]'),
    };
    await mail.locator('[data-mail-row]').click();
    await mail.locator('[data-mail="signedIn"]').waitFor({ timeout: 8000 });
    await mail.screenshot({ path: join(dir, 'nd-1-mail-signed-in.png'), fullPage: true });
    await mail.locator('[data-mail-open]').click();
    await mail.locator('[data-strike-page="ask"]').waitFor({ timeout: 8000 });
    seen.linkOpened = { devicesStill: await names(known), button: await text(mail, '[data-strike]') };
    await mail.locator('[data-strike]').click();
    await mail.locator('[data-strike-page="done"]').waitFor({ timeout: 8000 });
    await known.waitForTimeout(600);
    seen.struck = {
      page: (await text(mail, '[data-strike-page]'))?.slice(0, 160),
      devices: await names(known),
      newDevice: await fresh.evaluate(() => document.querySelector('[data-new-device]')?.getAttribute('data-new-device') ?? null),
    };
    await mail.screenshot({ path: join(dir, 'nd-2-struck.png') });
  });
  await part('the switch', async () => {
    await known.locator('[data-guard] [role="switch"]').click();
    await known.locator('[data-guard-just-on]').waitFor({ timeout: 8000 });
    seen.justOn = { switchOn: await known.locator('[data-guard] [role="switch"]').getAttribute('aria-checked'), lines: await text(known, '[data-guard-just-on]') };
    await known.screenshot({ path: join(dir, 'nd-3-switch-on.png') });
    await known.locator('[data-guard-just-on] button:has-text("看过了")').click();
    seen.justOnDismissed = await count(known, '[data-guard-just-on]');
  });
  await part('switch on: it waits, and is kept out', async () => {
    await fresh.locator('[data-new-sign-in]').click();
    await fresh.locator('[data-wait-page="waiting"]').waitFor({ timeout: 8000 });
    await known.locator('[data-knock-card="asks"]').waitFor({ timeout: 8000 });
    seen.waiting = {
      ways: await fresh.evaluate(() => [...document.querySelectorAll('[data-wait-way]')].map((each) => each.textContent)),
      passkeyButton: await count(fresh, '[data-wait-passkey]'),
      card: await text(known, '[data-knock-card]'),
      firstRow: (await names(known))[0],
      rowSays: await text(known, '[data-device-waiting]'),
    };
    await fresh.screenshot({ path: join(dir, 'nd-4-waiting.png') });
    await known.screenshot({ path: join(dir, 'nd-5-card.png') });
    await known.locator('[data-knock-no]').first().click();
    await known.locator('[data-knock-card="no"]').waitFor({ timeout: 8000 });
    await fresh.locator('[data-wait-page="refused"]').waitFor({ timeout: 8000 });
    seen.keptOut = { card: await text(known, '[data-knock-card]'), newDevice: await text(fresh, '[data-wait-page]'), devices: await names(known) };
    await known.screenshot({ path: join(dir, 'nd-6-kept-out.png') });
    await known.locator('[data-knock-card] button[aria-label="收起"]').click();
    seen.cardPutAway = await count(known, '[data-knock-card]');
  });
  await part('switch on: it waits, and is let in', async () => {
    await fresh.locator('button:has-text("退出登录")').click();
    await fresh.locator('[data-new-sign-in]').click();
    await fresh.locator('[data-wait-page="waiting"]').waitFor({ timeout: 8000 });
    await known.locator('[data-knock-card="asks"]').waitFor({ timeout: 8000 });
    await mail.reload();
    await mail.locator('[data-mail-row]').waitFor({ timeout: 40_000 });
    seen.mailAsks = await text(mail, '[data-mail-row]');
    await mail.locator('[data-mail-row]').click();
    await mail.locator('[data-mail="asks"]').waitFor({ timeout: 8000 });
    await mail.screenshot({ path: join(dir, 'nd-7-mail-asks.png'), fullPage: true });
    await known.locator('[data-knock-yes]').first().click();
    await known.locator('[data-knock-card="yes"]').waitFor({ timeout: 8000 });
    await fresh.locator('[data-wait-page]').waitFor({ state: 'detached', timeout: 8000 });
    await fresh.waitForTimeout(900);
    seen.letIn = { card: await text(known, '[data-knock-card]'), newDeviceWaits: await count(fresh, '[data-wait-page]'), devices: await names(known) };
    await known.locator('[data-knock-card]').waitFor({ state: 'detached', timeout: 8000 });
    await known.locator('button:has-text("Safari · iPhone")').first().click();
    await known.locator('[data-device-record]').first().waitFor({ timeout: 8000 });
    seen.record = await known.evaluate(() => [...document.querySelectorAll('[data-device-record]')].map((each) => each.textContent));
    await known.screenshot({ path: join(dir, 'nd-8-record.png') });
    await known.keyboard.press('Escape');
  });
  await part('signed out from the list, and the passkey', async () => {
    // He signs it out in its detail: the sentence there says what coming back takes now.
    await known.locator('button:has-text("Safari · iPhone")').first().click();
    seen.wayOutSentence = await known.evaluate(() => [...document.querySelectorAll('[role="dialog"] p')].pop()?.textContent ?? null);
    await known.locator('[role="dialog"] button:has-text("退出这台设备")').click();
    await fresh.locator('[data-new-device="idle"]').waitFor({ timeout: 8000 });
    seen.signedOut = { devices: await names(known), newDevice: (await text(fresh, '[data-new-device]'))?.slice(0, 60) };
    // He has a passkey now, as the control beside the panes sets it, and the device comes again.
    await known.evaluate(() => window.__lab.act({ type: 'passkeyOwned', owned: true }));
    await fresh.locator('[data-new-sign-in]').click();
    await fresh.locator('[data-wait-passkey]').click();
    await fresh.locator('[data-passkey-fail]').click();
    seen.passkeyFailed = await text(fresh, '[data-wait-page] [role="alert"]');
    await fresh.locator('[data-wait-passkey]').click();
    await fresh.locator('[data-passkey-pass]').click();
    await fresh.locator('[data-wait-page]').waitFor({ state: 'detached', timeout: 8000 });
    await known.waitForTimeout(700);
    seen.passkeyIn = { cardOnKnown: await count(known, '[data-knock-card]'), devices: await names(known) };
    await known.locator('button:has-text("全部")').first().click();
    await known.waitForTimeout(500);
    seen.activity = await known.evaluate(() => [...document.querySelectorAll('section .flex.items-baseline')].map((each) => each.textContent).slice(0, 16));
    await known.screenshot({ path: join(dir, 'nd-9-activity.png'), fullPage: true });
  });
  await part('a pane opened later knows where things stand', async () => {
    const late = await open('try-known', '[data-guard]');
    await late.waitForTimeout(600);
    seen.latePane = { switchOn: await late.locator('[data-guard] [role="switch"]').getAttribute('aria-checked'), devices: await names(late) };
    await late.close();
  });
  await writeFile(join(dir, 'newdevice.json'), JSON.stringify({ seen, errors }, null, 2));
  await walker.close();
  built.close();
}

// SCRATCH (a new device), never merged: the page to hold as a small static app beside the pictures.
if (prefixes.some((prefix) => prefix.startsWith('device/new')) && lang === 'zh') {
  const built = spawnSync(process.execPath, [join(uiRoot, 'scripts', 'design-build-newdevice.scratch.mjs'), join(out, '_newdevice')], { cwd: uiRoot, stdio: 'inherit', timeout: 300_000 });
  if (built.status !== 0) console.error(`new device build: exit ${built.status}`);
  else await Promise.race([newDeviceWalk().catch((error) => console.error(`new device walk: ${String(error)}`)), new Promise((done) => setTimeout(done, 300_000))]);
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
