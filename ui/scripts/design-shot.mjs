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

// SCRATCH (a new device), never merged: the BUILT page to hold, walked as he holds it: the page AROUND the
// panes, on a phone (one pane at a time under the black bar) and on a wide screen (side by side). What was
// seen goes to `_walk/newdevice.json`, with a picture of the whole page at each step.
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
  const seen = { phone: {}, wide: {} };
  const errors = [];
  const address = `http://127.0.0.1:${built.address().port}/_newdevice/design.html?frame=device%2Fnew%2Ftry&theme=light&lang=zh`;
  const walker = await launchSafeBrowser({ contextOptions: { viewport: { width: 390, height: 844 }, deviceScaleFactor: 2 } });
  const SWITCH = '[data-guard] [role="switch"]';
  const LINES = '[data-guard-just-on]';
  // What was seen is written after every part, so a walk that is cut short still says how far it came. A
  // page that never opened is not walked further.
  const part = async (where, name, what) => {
    if (name !== 'open' && !seen[where].atStart) return;
    try {
      await what();
    } catch (error) {
      errors.push(`${where} · ${name}: ${String(error).slice(0, 400)}`);
    }
    await writeFile(join(dir, 'newdevice.json'), JSON.stringify({ seen, errors }, null, 2));
  };
  const text = (scope, selector) => scope.locator(selector).first().innerText({ timeout: 8000 }).catch(() => null);
  const count = (scope, selector) => scope.locator(selector).count();
  const names = (scope) => scope.locator('section button .truncate.font-medium').allTextContents();
  const checked = (scope) => scope.locator(SWITCH).getAttribute('aria-checked', { timeout: 8000 }).catch(() => null);
  const mailPane = (scope) => scope.locator('[data-mail-pane]').first().getAttribute('data-mail-pane', { timeout: 8000 }).catch(() => null);
  const picture = (page, name) => page.screenshot({ path: join(dir, `${name}.png`) }).catch(() => undefined);

  // ----- A phone: one pane at a time -----
  const phone = await walker.context.newPage();
  phone.on('pageerror', (error) => errors.push(`phone: ${String(error)}`));
  const P = seen.phone;
  const known = phone.frameLocator('iframe[data-pane="known"]');
  const fresh = phone.frameLocator('iframe[data-pane="new"]');
  const mail = phone.frameLocator('iframe[data-pane="mail"]');
  const tab = async (id, ready) => {
    await phone.locator(`[data-around-tab="${id}"]`).click();
    if (ready) await phone.frameLocator(`iframe[data-pane="${id}"]`).locator(ready).first().waitFor({ timeout: 40_000 });
    await phone.waitForTimeout(300);
  };
  const dots = async () => ({ known: await count(phone, '[data-around-tab="known"] [data-around-dot]'), mail: await count(phone, '[data-around-tab="mail"] [data-around-dot]') });
  const signIn = async () => {
    await tab('new', '[data-new-device="idle"]');
    await fresh.locator('[data-new-sign-in]').click();
    await fresh.locator('[data-new-device]').waitFor({ state: 'detached', timeout: 15_000 });
    await phone.waitForTimeout(500);
  };
  await part('phone', 'open', async () => {
    await phone.goto(address);
    await phone.locator('[data-around="phone"]').waitFor({ timeout: 40_000 });
    await picture(phone, 'phone-00-opened');
    await known.locator('[data-guard]').first().waitFor({ timeout: 40_000 });
    await phone.waitForTimeout(500);
    P.atStart = { bar: await text(phone, '[data-around-bar]'), switchOn: await checked(known), devices: await names(known), panesLoaded: await count(phone, 'iframe[data-pane]') };
    await picture(phone, 'phone-01-start');
  });
  await part('phone', 'switch off: it signs in, and the letter is in the mailbox', async () => {
    await signIn();
    P.off = { dots: await dots(), waits: await count(fresh, '[data-wait-page]') };
    await picture(phone, 'phone-02-new-device-in');
    await tab('mail', '[data-mail-pane]');
    P.off.mailPane = await mailPane(mail);
    P.off.mailRow = await text(mail, '[data-mail-row]');
    await picture(phone, 'phone-03-mail-row');
    await mail.locator('[data-mail-row]').click();
    await mail.locator('[data-mail="signedIn"]').waitFor({ timeout: 8000 });
    P.off.mailButton = await text(mail, '[data-mail-open]');
    await picture(phone, 'phone-04-mail');
    await mail.locator('[data-mail-open]').click();
    await mail.locator('[data-strike-page="ask"]').waitFor({ timeout: 8000 });
    P.offLink = { ask: await text(mail, '[data-strike-page] h1'), lead: await text(mail, '[data-strike-page] h1 + p'), button: await text(mail, '[data-strike]') };
    await tab('known', '[data-guard]');
    P.offLink.openingDidNothing = await names(known);
    await tab('mail', '[data-strike-page="ask"]');
    await picture(phone, 'phone-05-link');
    await mail.locator('[data-strike]').click();
    await mail.locator('[data-strike-page="done"]').waitFor({ timeout: 8000 });
    P.offLink.done = await text(mail, '[data-strike-page] h1');
    P.offLink.then = await text(mail, '[data-strike-page] p');
    await picture(phone, 'phone-06-signed-out-by-link');
    await tab('known', '[data-guard]');
    P.offLink.devicesAfter = await names(known);
    await tab('new', '[data-new-device="idle"]');
    P.offLink.newDevice = (await text(fresh, '[data-new-device]'))?.slice(0, 70);
  });
  await part('phone', 'switch on: it holds from pane to pane, the device waits and is asked about', async () => {
    await tab('known', '[data-guard]');
    await known.locator(SWITCH).click();
    await known.locator(LINES).waitFor({ timeout: 8000 });
    P.justOn = await text(known, LINES);
    await picture(phone, 'phone-07-switch-on');
    await tab('new', '[data-new-device="idle"]');
    await fresh.locator('[data-new-sign-in]').click();
    await fresh.locator('[data-wait-page="waiting"]').waitFor({ timeout: 8000 });
    await phone.waitForTimeout(400);
    P.waiting = { head: await text(fresh, '[data-wait-ways]'), ways: await fresh.locator('[data-wait-way]').allTextContents(), passkeyButton: await count(fresh, '[data-wait-passkey]'), dots: await dots() };
    await picture(phone, 'phone-08-waiting-without-passkey');
    await tab('known', '[data-knock-card="asks"]');
    P.asked = { switchOn: await checked(known), card: await text(known, '[data-knock-card]'), lines: await text(known, LINES), firstRow: (await names(known))[0], rowSays: await text(known, '[data-device-waiting]') };
    await picture(phone, 'phone-09-card');
    await tab('mail', '[data-mail-pane]');
    P.asked.mailPane = await mailPane(mail);
    P.asked.mailRow = await text(mail, '[data-mail-row]');
    P.asked.oldLinkPageStill = await count(mail, '[data-strike-page]');
    await picture(phone, 'phone-10-new-letter');
    await tab('known', '[data-knock-card="asks"]');
    await known.locator('[data-knock-yes]').first().click();
    await known.locator('[data-knock-card="yes"]').waitFor({ timeout: 8000 });
    P.yes = { card: await text(known, '[data-knock-card]'), linesLeft: await count(known, LINES) };
    await picture(phone, 'phone-11-let-in');
    await tab('new');
    await fresh.locator('[data-wait-page]').waitFor({ state: 'detached', timeout: 8000 });
    P.yes.newDeviceWaits = await count(fresh, '[data-wait-page]');
    await picture(phone, 'phone-12-new-device-inside');
    await tab('known', '[data-guard]');
    await known.locator('[data-knock-card]').waitFor({ state: 'detached', timeout: 8000 });
    P.yes.devices = await names(known);
    P.yes.switchOn = await checked(known);
  });
  await part('phone', 'from the start', async () => {
    await tab('mail', '[data-mail-pane]');
    await phone.locator('[data-around-reset]').click();
    await known.locator('[data-guard]').first().waitFor({ timeout: 40_000 });
    await phone.waitForTimeout(500);
    P.reset = { tabKnown: await phone.locator('[data-around-tab="known"]').getAttribute('aria-pressed'), switchOn: await checked(known), devices: await names(known), panesLoaded: await count(phone, 'iframe[data-pane]') };
    await tab('new', '[data-new-device]');
    P.reset.newDevice = await fresh.locator('[data-new-device]').first().getAttribute('data-new-device');
    P.reset.canSignIn = await count(fresh, '[data-new-sign-in]');
    await tab('mail', '[data-mail-pane]');
    P.reset.mailPane = await mailPane(mail);
    await picture(phone, 'phone-13-from-the-start');
  });
  await part('phone', 'with a passkey: three ways, not passed, passed, the record', async () => {
    await phone.locator('[data-around-passkey]').click();
    P.passkey = { bar: await text(phone, '[data-around-passkey]') };
    await tab('known', '[data-guard]');
    await known.locator(SWITCH).click();
    await known.locator(LINES).waitFor({ timeout: 8000 });
    P.passkey.justOn = await text(known, LINES);
    await tab('new', '[data-new-device="idle"]');
    await fresh.locator('[data-new-sign-in]').click();
    await fresh.locator('[data-wait-page="waiting"]').waitFor({ timeout: 8000 });
    P.passkey.head = await text(fresh, '[data-wait-ways]');
    P.passkey.ways = await fresh.locator('[data-wait-way]').allTextContents();
    await picture(phone, 'phone-14-waiting-with-passkey');
    await fresh.locator('[data-wait-passkey]').click();
    await fresh.locator('[data-passkey-fail]').waitFor({ timeout: 8000 });
    await phone.waitForTimeout(300);
    await picture(phone, 'phone-15-passkey-window');
    await fresh.locator('[data-passkey-fail]').click();
    P.passkey.failed = await text(fresh, '[data-wait-page] [role="alert"]');
    await fresh.locator('[data-wait-passkey]').click();
    await fresh.locator('[data-passkey-pass]').click();
    await fresh.locator('[data-wait-page]').waitFor({ state: 'detached', timeout: 8000 });
    await tab('known', '[data-guard]');
    P.passkey.devices = await names(known);
    P.passkey.card = await count(known, '[data-knock-card]');
    P.passkey.lines = await text(known, LINES);
    await known.locator('button:has-text("Safari · iPhone")').first().click();
    await known.locator('[data-device-record]').first().waitFor({ timeout: 8000 });
    P.passkey.record = await known.locator('[data-device-record]').allTextContents();
    P.passkey.wayOut = await known.locator('[role="dialog"] p').last().textContent();
    await phone.waitForTimeout(300);
    await picture(phone, 'phone-16-record');
    await known.locator('[role="dialog"] button:has-text("退出这台设备")').click();
    await phone.waitForTimeout(600);
    P.passkey.afterSignOut = { devices: await names(known), lines: await text(known, LINES) };
  });
  await part('phone', 'still outside, and kept out by the link in the mail', async () => {
    await tab('new', '[data-new-device="idle"]');
    P.block = { newDeviceSays: (await text(fresh, '[data-new-device]'))?.slice(0, 70) };
    await fresh.locator('[data-new-sign-in]').click();
    await fresh.locator('[data-wait-page="waiting"]').waitFor({ timeout: 8000 });
    P.block.failedLineStill = await count(fresh, '[data-wait-page] [role="alert"]');
    await tab('mail', '[data-mail-row]');
    P.block.mailRow = await text(mail, '[data-mail-row]');
    await mail.locator('[data-mail-row]').click();
    await mail.locator('[data-mail="asks"]').waitFor({ timeout: 8000 });
    P.block.mailButton = await text(mail, '[data-mail-open]');
    await picture(phone, 'phone-17-mail-asks');
    await mail.locator('[data-mail-open]').click();
    await mail.locator('[data-strike-page="ask"]').waitFor({ timeout: 8000 });
    P.block.ask = await text(mail, '[data-strike-page] h1');
    P.block.lead = await text(mail, '[data-strike-page] h1 + p');
    P.block.button = await text(mail, '[data-strike]');
    await picture(phone, 'phone-18-link-while-outside');
    await mail.locator('[data-strike]').click();
    await mail.locator('[data-strike-page="done"]').waitFor({ timeout: 8000 });
    P.block.done = await text(mail, '[data-strike-page] h1');
    await picture(phone, 'phone-19-kept-out-by-link');
    await tab('new', '[data-wait-page="refused"]');
    P.block.newDevice = await text(fresh, '[data-wait-page]');
    await tab('known', '[data-guard]');
    P.block.card = await count(known, '[data-knock-card]');
    P.block.devices = await names(known);
    await known.locator('button:has-text("全部")').first().click();
    await phone.waitForTimeout(500);
    P.activity = (await known.locator('section .flex.items-baseline').allTextContents()).slice(0, 14);
    await picture(phone, 'phone-20-activity');
  });
  await part('phone', 'after a reload, on a wider phone', async () => {
    await phone.setViewportSize({ width: 430, height: 932 });
    await phone.reload();
    await phone.locator('[data-around="phone"]').waitFor({ timeout: 40_000 });
    await known.locator('[data-guard]').first().waitFor({ timeout: 40_000 });
    await phone.waitForTimeout(500);
    const box = (scope) => scope.locator('[data-frame-root]').first().evaluate((each) => { const { width, height } = each.getBoundingClientRect(); return [Math.round(width), Math.round(height), window.innerWidth, window.innerHeight]; });
    P.afterReload = { switchOn: await checked(known), passkey: await text(phone, '[data-around-passkey]'), devices: await names(known), paneBox: await box(known), dots: await dots() };
    await picture(phone, 'phone-21-wider-phone');
    await tab('mail', '[data-mail-pane]');
    P.afterReload.mailPane = await mailPane(mail);
    await tab('new', '[data-wait-page]');
    P.afterReload.newDevice = await fresh.locator('[data-wait-page]').first().getAttribute('data-wait-page');
    await picture(phone, 'phone-22-wider-phone-new-device');
  });
  await phone.close();

  // ----- A wide screen: the panes side by side, and the computer that runs Avibe -----
  const wide = await walker.context.newPage();
  wide.on('pageerror', (error) => errors.push(`wide: ${String(error)}`));
  const W = seen.wide;
  const wKnown = wide.frameLocator('iframe[data-pane="known"]');
  const wFresh = wide.frameLocator('iframe[data-pane="new"]');
  const wMail = wide.frameLocator('iframe[data-pane="mail"]');
  const wHost = wide.frameLocator('iframe[data-pane="host"]');
  await part('wide', 'open', async () => {
    await wide.setViewportSize({ width: 1440, height: 1960 });
    await wide.goto(address);
    await wide.locator('[data-around="wide"]').waitFor({ timeout: 40_000 });
    await wKnown.locator('[data-guard]').first().waitFor({ timeout: 40_000 });
    await wHost.locator('[data-guard]').first().waitFor({ timeout: 40_000 });
    await wFresh.locator('[data-new-device="idle"]').waitFor({ timeout: 40_000 });
    await wMail.locator('[data-mail-pane="empty"]').waitFor({ timeout: 40_000 });
    await wide.waitForTimeout(500);
    W.atStart = { switchOn: await checked(wKnown), hostSwitchOn: await checked(wHost), devices: await names(wKnown) };
    await picture(wide, 'wide-01-start');
  });
  await part('wide', 'it goes in once, is signed out by the link, and everything starts over', async () => {
    await wFresh.locator('[data-new-sign-in]').click();
    await wFresh.locator('[data-new-device]').waitFor({ state: 'detached', timeout: 15_000 });
    await wMail.locator('[data-mail-row]').waitFor({ timeout: 8000 });
    W.off = { mailRow: await text(wMail, '[data-mail-row]'), devices: await names(wKnown), hostDevices: await names(wHost) };
    await picture(wide, 'wide-02-in');
    await wide.locator('[data-around-reset]').click();
    await wFresh.locator('[data-new-device="idle"]').waitFor({ timeout: 40_000 });
    await wMail.locator('[data-mail-pane]').first().waitFor({ timeout: 40_000 });
    await wKnown.locator('[data-guard]').first().waitFor({ timeout: 40_000 });
    await wHost.locator('[data-guard]').first().waitFor({ timeout: 40_000 });
    await wide.waitForTimeout(500);
    W.reset = { newDevice: await wFresh.locator('[data-new-device]').first().getAttribute('data-new-device'), mailPane: await mailPane(wMail), devices: await names(wKnown), hostDevices: await names(wHost) };
    await picture(wide, 'wide-03-from-the-start');
    await wFresh.locator('[data-new-sign-in]').click();
    await wFresh.locator('[data-new-device]').waitFor({ state: 'detached', timeout: 15_000 });
    await wMail.locator('[data-mail-row]').waitFor({ timeout: 8000 });
    W.again = { mailRow: await text(wMail, '[data-mail-row]'), devices: await names(wKnown) };
    await wMail.locator('[data-mail-row]').click();
    await wMail.locator('[data-mail-open]').click();
    await wMail.locator('[data-strike]').click();
    await wMail.locator('[data-strike-page="done"]').waitFor({ timeout: 8000 });
    await wide.waitForTimeout(400);
    W.again.done = await text(wMail, '[data-strike-page] h1');
    W.again.newDevice = (await text(wFresh, '[data-new-device]'))?.slice(0, 70);
    await picture(wide, 'wide-04-signed-out-by-link');
  });
  await part('wide', 'switch on: a new letter is a new row, both are asked, the computer answers', async () => {
    await wKnown.locator(SWITCH).click();
    await wKnown.locator(LINES).waitFor({ timeout: 8000 });
    await wide.waitForTimeout(300);
    W.on = { lines: await text(wKnown, LINES), hostLines: await text(wHost, LINES), hostSwitchOn: await checked(wHost) };
    await wFresh.locator('[data-new-sign-in]').click();
    await wFresh.locator('[data-wait-page="waiting"]').waitFor({ timeout: 8000 });
    await wMail.locator('[data-mail-row]').waitFor({ timeout: 8000 });
    await wHost.locator('[data-knock-card="asks"]').waitFor({ timeout: 8000 });
    W.asked = {
      mailRow: await text(wMail, '[data-mail-row]'), oldLinkPageStill: await count(wMail, '[data-strike-page]'),
      card: await text(wKnown, '[data-knock-card]'), hostCard: await text(wHost, '[data-knock-card]'),
      head: await text(wFresh, '[data-wait-ways]'), lines: await text(wKnown, LINES),
    };
    await picture(wide, 'wide-05-asked');
    await wHost.locator('[data-knock-yes]').first().click();
    await wHost.locator('[data-knock-card="yes"]').waitFor({ timeout: 8000 });
    await wFresh.locator('[data-wait-page]').waitFor({ state: 'detached', timeout: 8000 });
    await wide.waitForTimeout(400);
    W.yes = { linesLeft: await count(wKnown, LINES), hostLinesLeft: await count(wHost, LINES), devices: await names(wKnown) };
    await picture(wide, 'wide-06-let-in');
    await wKnown.locator('[data-knock-card]').waitFor({ state: 'detached', timeout: 8000 });
    await wKnown.locator('button:has-text("Safari · iPhone")').first().click();
    await wKnown.locator('[data-device-record]').first().waitFor({ timeout: 8000 });
    W.yes.record = await wKnown.locator('[data-device-record]').allTextContents();
    await wide.keyboard.press('Escape');
  });
  await part('wide', 'the other controls', async () => {
    await wide.locator('[data-around-pick="passkey"] button:has-text("他有通行密钥")').click();
    W.passkey = await text(wide, '[data-around-pick="passkey"] [aria-pressed="true"]');
    await wide.locator('[data-around-pick="theme"] button:has-text("深色")').click();
    await wKnown.locator('[data-guard]').first().waitFor({ timeout: 40_000 });
    await wHost.locator('[data-guard]').first().waitFor({ timeout: 40_000 });
    await wMail.locator('[data-mail-pane]').first().waitFor({ timeout: 40_000 });
    await wide.waitForTimeout(900);
    W.dark = {
      page: await wide.evaluate(() => document.documentElement.getAttribute('data-theme')), pane: await wKnown.locator('html').getAttribute('data-theme'),
      switchOn: await checked(wKnown), devices: await names(wKnown), mailPane: await mailPane(wMail),
    };
    await picture(wide, 'wide-07-dark');
  });
  await writeFile(join(dir, 'newdevice.json'), JSON.stringify({ seen, errors }, null, 2));
  await walker.close();
  built.close();
}

// SCRATCH (a new device), never merged: the page to hold as a small static app beside the pictures.
if (prefixes.some((prefix) => prefix.startsWith('device/new')) && lang === 'zh') {
  const built = spawnSync(process.execPath, [join(uiRoot, 'scripts', 'design-build-newdevice.scratch.mjs'), join(out, '_newdevice')], { cwd: uiRoot, stdio: 'inherit', timeout: 300_000 });
  if (built.status !== 0) console.error(`new device build: exit ${built.status}`);
  else await Promise.race([newDeviceWalk().catch((error) => console.error(`new device walk: ${String(error)}`)), new Promise((done) => setTimeout(done, 420_000))]);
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
