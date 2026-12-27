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
    // A step may type instead (`{ fill, text }`) or hover (`{ hover }`, e.g. to reveal a row's ⋯ before clicking it).
    for (const step of frame.click ?? []) {
      const action = typeof step === 'string' ? 'click' : 'fill' in step ? 'fill' : 'hover';
      const spec = typeof step === 'string' ? step : 'fill' in step ? step.fill : step.hover;
      // `{t:<key>}` is copy in the frame's language, resolved by the page.
      let target = spec;
      for (const [token, key] of spec.matchAll(/\{t:([^}]+)\}/g)) {
        target = target.replace(token, await page.evaluate((k) => window.__DESIGN__.t(k), key));
      }
      const acted = await (action === 'click'
        ? page.click(target, { timeout: 5_000 })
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

// SCRATCH (the seen lab), never merged.
const seenLines = [];
// An emoji on some words of a message: each form walked as a hand would, and what moved when it landed.
// `c`: small, on the upper right corner of the words (what the page opens with); `a` in the line, `b` on the edge.
async function wordsWalk(dir, walkTheme, forms) {
  const all = {};
  for (const form of forms) {
    const page = await context.newPage();
    const notes = [];
    page.on('console', (message) => {
      if (message.type() === 'error') notes.push(`console: ${message.text()}`);
    });
    page.on('pageerror', (error) => notes.push(`page: ${String(error)}`));
    const seen = {};
    const step = async (name, act) => {
      try {
        await act();
      } catch (error) {
        notes.push(`${name}: ${String(error).split('\n')[0]}`);
      }
    };
    let shot = 0;
    const snap = (name) => page.screenshot({ path: join(dir, `words-${form}-${String(shot++).padStart(2, '0')}-${name}.png`) });
    const chip = (label) => page.click(`[data-agent-hidden] button:text-is("${label}")`, { timeout: 3000 });
    const facts = () => page.evaluate(() => {
      const of = (key) => {
        const bubble = document.querySelector(`[data-point-case="${key}"] [data-message-bubble]`);
        if (!bubble) return null;
        const home = bubble.getBoundingClientRect();
        const rel = (el) => {
          const box = el.getBoundingClientRect();
          return `${Math.round(box.left - home.left)},${Math.round(box.top - home.top)} ${Math.round(box.width)}x${Math.round(box.height)}`;
        };
        // The letter before an emoji in the line: the emoji must stand on its line, never begin one alone.
        const before = (el) => {
          let node = el.previousSibling;
          while (node && node.nodeType !== 3) node = node.lastChild;
          if (!node || !node.data.length) return null;
          const one = document.createRange();
          one.setStart(node, node.data.length - 1);
          one.setEnd(node, node.data.length);
          return one.getBoundingClientRect();
        };
        const inline = [...bubble.querySelectorAll('[data-words-mark]')];
        return {
          size: `${Math.round(home.width)}x${Math.round(home.height)}`,
          inline: inline.map((el) => `${el.dataset.emoji}@${rel(el.querySelector('[data-words-emoji]'))}${el.querySelector('svg') ? '' : ' (glyph)'}`),
          alone: inline.filter((el) => {
            const letter = before(el);
            const box = el.querySelector('[data-words-emoji]').getBoundingClientRect();
            return letter && Math.abs((letter.top + letter.bottom) / 2 - (box.top + box.bottom) / 2) > 8;
          }).length,
          chips: [...bubble.querySelectorAll(':scope > [data-words-chip]')].map((el) => `${el.dataset.emoji}@${rel(el)}`),
          corner: [...bubble.querySelectorAll(':scope > [data-words-corner]')].filter((el) => el.style.display !== 'none').map((el) => `${el.dataset.emoji}@${rel(el)}`),
          // An emoji on words that stands under the pill of the whole message.
          clash: [...bubble.querySelectorAll(':scope > [data-words-corner]')].filter((el) => {
            const pill = bubble.querySelector(':scope > [data-point-pill]')?.getBoundingClientRect();
            const box = el.getBoundingClientRect();
            return pill && box.left < pill.right && box.right > pill.left && box.top < pill.bottom && box.bottom > pill.top;
          }).length,
          lines: [...bubble.querySelectorAll('[data-words-lines] > span')].map(rel),
          pill: bubble.querySelector(':scope > [data-point-pill]') ? rel(bubble.querySelector(':scope > [data-point-pill]')) : null,
        };
      };
      return {
        four: of('four'),
        table: of('table'),
        bar: Boolean(document.querySelector('[data-point-bar]')),
        lights: document.querySelectorAll('[data-words-light]').length,
        moved: (window.__wordsMoved ?? []).length,
      };
    });
    const put = async (key, words, emoji, name) => {
      const selected = await page.evaluate(([k, w]) => window.__pointSelect?.(k, w) ?? false, [key, words]);
      if (!selected) {
        notes.push(`not selected: ${words}`);
        return;
      }
      await page.waitForTimeout(1100);
      if (name) await snap(`${name}-menu`);
      await page.click(`body > [role="toolbar"] [data-point-emojis] button[aria-label="${emoji}"]`, { timeout: 3000 });
      if (name) {
        await page.waitForTimeout(90);
        await snap(`${name}-landing`);
        await page.waitForTimeout(2100);
        await snap(`${name}-landed`);
      } else await page.waitForTimeout(700);
    };
    const mark = (key, emoji) => ({
      a: `[data-point-case="${key}"] [data-words-mark][data-emoji="${emoji}"] [data-words-emoji]`,
      b: `[data-point-case="${key}"] [data-words-chip][data-emoji="${emoji}"]`,
      c: `[data-point-case="${key}"] [data-words-corner][data-emoji="${emoji}"]`,
    })[form];
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(`${base}design.html?frame=${encodeURIComponent('chat/seen/point-try')}&theme=${walkTheme}&lang=zh&touch=1&form=${form}`);
    await page.waitForSelector('body[data-design-ready]', { timeout: 15_000 }).catch(() => notes.push('never ready'));
    await step('open', async () => { await page.waitForTimeout(900); await snap('open'); seen.open = await facts(); });
    // The open one of the four: words in the middle of its line, with text after them.
    await step('third', async () => { await put('four', '改之前是十分钟，现在是五分钟', '🎉', 'third'); seen.third = await facts(); });
    await step('same again', async () => { await put('four', '改之前是十分钟，现在是五分钟', '🎉'); seen.takenBack = await facts(); });
    // Words that reach into words marked already: the new one takes the old one's place.
    await step('overlap', async () => { await put('four', '先看标题。只留两个字', '❤️', 'overlap'); seen.overlap = await facts(); });
    await step('tap', async () => {
      await page.click(mark('four', '✅'), { timeout: 3000 });
      await page.waitForTimeout(350); await snap('tapped'); seen.tapped = await facts();
      await page.click('[data-point-bar] button[aria-label="😂"]', { timeout: 3000 });
      await page.waitForTimeout(700); await snap('another'); seen.another = await facts();
      await page.click(mark('four', '😂'), { timeout: 3000 });
      await page.waitForTimeout(350);
      await page.click('[data-point-bar] button[aria-label="😂"]', { timeout: 3000 });
      await page.waitForTimeout(500); seen.tappedBack = await facts();
    });
    // In a paragraph, in the middle of a line.
    await step('paragraph', async () => { await put('four', '草稿就在这个话题里', '✅', 'paragraph'); seen.paragraph = await facts(); });
    // At the very end of a list line.
    await step('line end', async () => { await put('four', '我想删掉，你说留就留。', '✅', 'line-end'); seen.lineEnd = await facts(); });
    await step('table', async () => {
      await chip('表格');
      await page.waitForTimeout(1400); await snap('table'); seen.table = await facts();
      await put('table', '只留「话题」两个字', '😂', 'cell'); seen.cell = await facts();
    });
    // The bubble gets another width under its marks (as when the page marks a row): lines and chips follow the text.
    await step('narrower', async () => {
      await page.evaluate(() => { document.querySelector('[data-point-case="table"] [data-message-bubble]').style.width = '292px'; });
      await page.waitForTimeout(400); await snap('narrower'); seen.narrower = await facts();
      await page.evaluate(() => { document.querySelector('[data-point-case="table"] [data-message-bubble]').style.width = ''; });
      await page.waitForTimeout(400); seen.wideAgain = await facts();
    });
    await step('other form', async () => {
      await chip(form === 'a' ? 'B 边上' : 'A 行内');
      await page.waitForTimeout(500); await snap('other-form'); seen.otherForm = await facts();
      await chip({ a: 'A 行内', b: 'B 边上', c: '角上' }[form]);
      await page.waitForTimeout(300);
    });
    await step('clear', async () => {
      await chip('四条'); await page.waitForTimeout(1200);
      await chip('清空'); await page.waitForTimeout(500); await snap('cleared'); seen.cleared = await facts();
    });
    seen.moved = await page.evaluate(() => window.__wordsMoved ?? []);
    // A list given by the address, as the page he holds is given the partner's own: a link, the partner's own
    // emojis in the lines, words in bold, words that reach across bold.
    await step('given by the address', async () => {
      const given = {
        text: [
          '**新版可以试了，三分钟：** https://example.com ，页面还开着就先刷新。找「歪比」开个新话题：',
          '',
          '1. 先问它一句。它答了以后，**碰一下它的气泡**，挑个 🎉。再碰一次就收回。',
          '2. 再碰气泡，挑「**引用**」，写句话发出去。',
          '3. 只选它回答里的**一句话**，「引用」，发出去。然后点那段引用，会跳回原句，↩ 回来。',
          '4. 发一句「这条不用回字，放个表情就行」。你消息上的 👀 会变成它放的表情。',
          '',
          '图我看过，和你定的一样。真手机还没人试过。',
        ].join('\n'),
        marks: [
          { words: '碰一下它的气泡', emoji: '✅' },
          { words: '挑「引用」，写句话发出去', emoji: '✅' },
          { words: '这条不用回字，放个表情就行', emoji: '👍' },
        ],
      };
      await page.goto(`${base}design.html?frame=${encodeURIComponent('chat/seen/point-try')}&theme=${walkTheme}&lang=zh&touch=1&form=${form}&four=${encodeURIComponent(JSON.stringify(given))}`);
      await page.waitForSelector('body[data-design-ready]', { timeout: 15_000 }).catch(() => notes.push('given: never ready'));
      await page.waitForTimeout(1200); await snap('given'); seen.given = await facts();
      await put('four', '只选它回答里的一句话', '🎉', 'given-third'); seen.givenThird = await facts();
      seen.movedGiven = await page.evaluate(() => window.__wordsMoved ?? []);
    });
    if (form === 'c') {
      const open = async (extra = '', touch = true) => {
        await page.goto(`${base}design.html?frame=${encodeURIComponent('chat/seen/point-try')}&theme=${walkTheme}&lang=zh${touch ? '&touch=1' : ''}&form=c${extra}`);
        await page.waitForSelector('body[data-design-ready]', { timeout: 15_000 }).catch(() => notes.push('never ready'));
        await page.waitForTimeout(1000);
      };
      // Where a passage stands in the window: the lines under its words, and its emoji.
      const passage = (key, words) => page.evaluate(([k, w]) => {
        const bubble = document.querySelector(`[data-point-case="${k}"] [data-message-bubble]`);
        const emoji = [...(bubble?.querySelectorAll(':scope > [data-words-corner]') ?? [])].find((el) => el.getAttribute('aria-label')?.endsWith(` ${w}`));
        if (!emoji) return null;
        const box = emoji.getBoundingClientRect();
        return {
          lines: [...bubble.querySelectorAll(`[data-words-of="${emoji.dataset.wordsCorner}"]`)].map((el) => { const at = el.getBoundingClientRect(); return { left: at.left, right: at.right, y: at.top - 8 }; }),
          emoji: { x: box.left + box.width / 2, y: box.top + box.height / 2 },
        };
      }, [key, words]);
      const away = async () => { await page.mouse.click(4, 420); await page.waitForTimeout(700); };
      // The words and their emoji are one thing to the finger: a tap on the words does what a tap on the emoji does.
      await step('tap on the words', async () => {
        await open();
        const at = await passage('four', '只留两个字');
        await page.mouse.click((at.lines[0].left + at.lines[0].right) / 2, at.lines[0].y);
        await page.waitForTimeout(350); await snap('words-tapped'); seen.wordsTapped = await facts();
        await page.mouse.click((at.lines[0].left + at.lines[0].right) / 2, at.lines[0].y);
        await page.waitForTimeout(350); seen.wordsTappedAgain = await facts();
        await page.waitForTimeout(700);
        await page.mouse.click((at.lines[0].left + at.lines[0].right) / 2, at.lines[0].y);
        await page.waitForTimeout(350);
        await page.click('[data-point-bar] button[aria-label="✅"]', { timeout: 3000 });
        await page.waitForTimeout(500); seen.wordsTakenBack = await facts();
        await put('four', '只留两个字', '✅');
      });
      // Two passages that touch; one right under another; the end of the first line beside the whole message's pill.
      await step('side by side', async () => { await put('four', '先看标题。', '🎉', 'side-by-side'); seen.sideBySide = await facts(); });
      await step('one under another', async () => {
        await put('four', '「多久更新」', '❤️');
        await put('four', '现在是五分钟', '👍', 'stacked'); seen.stacked = await facts();
      });
      await step('beside the pill', async () => {
        await page.click('[data-point-case="four"] [data-message-bubble]', { position: { x: 150, y: 5 }, timeout: 3000 });
        await page.waitForTimeout(350);
        await page.click('[data-point-bar] button[aria-label="❤️"]', { timeout: 3000 });
        await page.waitForTimeout(900);
        await put('four', '就在这个话题', '😂', 'first-line-edge'); seen.besidePill = await facts();
      });
      // A heading, a code word, a link inside marked words, and an emoji that stands over a link's corner.
      await step('heading, code, link', async () => {
        const given = {
          text: [
            '### 新版可以试了',
            '',
            '**三分钟：** https://example.com ，页面还开着就先刷新。',
            '',
            '1. 先问它一句，**碰一下它的气泡**。',
            '2. 或者敲 `vibe send`，再碰一次就收回。',
          ].join('\n'),
          marks: [
            { words: '新版可以试了', emoji: '🎉' },
            { words: '三分钟：', emoji: '✅' },
            { words: 'https://example.com，页面还开着', emoji: '👍' },
            { words: 'vibe send', emoji: '❤️' },
          ],
        };
        await open(`&four=${encodeURIComponent(JSON.stringify(given))}`);
        await page.evaluate(() => {
          window.__linkTaps = 0;
          document.addEventListener('click', (event) => {
            if (event.target instanceof Element && event.target.closest('a[href]')) { window.__linkTaps += 1; event.preventDefault(); }
          }, true);
        });
        await snap('heading-code-link'); seen.given2 = await facts();
        const link = await page.locator('[data-point-case="four"] [data-message-bubble] a[href^="https://example.com"]').first().boundingBox();
        // The link inside marked words opens; the row of emojis does not come.
        await page.mouse.click(link.x + link.width / 2, link.y + link.height / 2);
        await page.waitForTimeout(350);
        seen.linkInWords = { taps: await page.evaluate(() => window.__linkTaps), bar: (await facts()).bar };
        // The same passage's other words bring the row.
        const words = await passage('four', 'https://example.com，页面还开着');
        const last = words.lines[words.lines.length - 1];
        await page.mouse.click(last.right - 16, last.y);
        await page.waitForTimeout(350); await snap('words-beside-link'); seen.wordsBesideLink = { taps: await page.evaluate(() => window.__linkTaps), bar: (await facts()).bar };
        await away();
        // The emoji that stands over the link's corner takes a tap on its drawing; the link keeps the rest.
        const before = await passage('four', '三分钟：');
        await page.mouse.click(before.emoji.x, before.emoji.y);
        await page.waitForTimeout(350); seen.emojiOverLink = { taps: await page.evaluate(() => window.__linkTaps), bar: (await facts()).bar, emoji: before.emoji, link };
        await away();
        await page.mouse.click(link.x + 14, link.y + link.height / 2 + 2);
        await page.waitForTimeout(350); seen.linkBesideEmoji = { taps: await page.evaluate(() => window.__linkTaps), bar: (await facts()).bar };
      });
      // With a mouse: the pointer over the words or over the emoji shows both as one.
      await step('pointer', async () => {
        await page.setViewportSize({ width: 1280, height: 800 });
        await open('', false);
        const at = await passage('four', '只留两个字');
        const hot = () => page.evaluate(() => [...document.querySelectorAll('[data-hot]')].map((el) => (el.dataset.wordsCorner !== undefined ? 'emoji' : 'line')).join(' '));
        await page.mouse.move((at.lines[0].left + at.lines[0].right) / 2, at.lines[0].y);
        await page.waitForTimeout(300); await snap('pointer-on-words');
        seen.pointerOnWords = await hot();
        await page.mouse.move(at.emoji.x, at.emoji.y);
        await page.waitForTimeout(300); seen.pointerOnEmoji = await hot();
        await page.mouse.move(at.lines[0].left - 60, at.lines[0].y);
        await page.waitForTimeout(300); seen.pointerAway = await hot();
        await page.setViewportSize({ width: 390, height: 844 });
      });
      // For choosing: size, how far it stands right of and above the corner, the ring.
      for (const variant of ['11,3,-2,1.5', '12,3,-1,1.5', '13,2,-1,1.5', '12,4,-3,1.5', '12,3,-1,0', '14,3,-1,1.5']) {
        await step(`variant ${variant}`, async () => {
          const name = `variant-${variant.replace(/[^0-9]+/g, '_')}`;
          await open(`&corner=${variant}`);
          await put('four', '现在是五分钟', '🎉');
          await snap(name);
          await chip('表格'); await page.waitForTimeout(1300); await snap(`${name}-table`);
        });
      }
    }
    all[form] = { notes, seen };
    await page.close();
  }
  await writeFile(join(dir, 'words.json'), JSON.stringify(all, null, 1));
}

// Pointing at one message: the eyes, reactions and quotes, walked as a hand would.
async function pointWalk(dir, walkTheme) {
  const page = await context.newPage();
  const notes = [];
  page.on('console', (message) => {
    if (message.type() === 'error') notes.push(`console: ${message.text()}`);
  });
  page.on('pageerror', (error) => notes.push(`page: ${String(error)}`));
  const seen = {};
  const step = async (name, act) => {
    try {
      await act();
    } catch (error) {
      notes.push(`${name}: ${String(error).split('\n')[0]}`);
    }
  };
  let shot = 0;
  const snap = (name) => page.screenshot({ path: join(dir, `point-${String(shot++).padStart(2, '0')}-${name}.png`) });
  const chip = (label) => page.click(`[data-agent-hidden] button:text-is("${label}")`, { timeout: 3000 });
  const facts = () => page.evaluate(() => ({
    pills: [...document.querySelectorAll('[data-point-pill]')].map((el) => { const b = el.getBoundingClientRect(); return `${Math.round(b.left)},${Math.round(b.top)} ${[...el.querySelectorAll('[data-emoji]')].map((item) => item.dataset.emoji + (item.querySelector('svg') ? '(drawn)' : '') + (item.textContent ?? '').replace(/[^0-9]/g, '')).join(' ')}${el.querySelector('[data-point-eyes]') ? ' +eyes' + (el.querySelector('[data-point-eyes] svg') ? '(drawn)' : '') : ''}`; }).slice(-5),
    quotes: [...document.querySelectorAll('[data-point-quote]')].map((el) => (el.textContent ?? '').slice(0, 24)).slice(-4),
    draft: document.querySelector('[data-point-draft]')?.textContent ?? null,
    bar: Boolean(document.querySelector('[data-point-bar]')),
    back: Boolean(document.querySelector('[data-point-back] button')),
    rows: document.querySelectorAll('[data-message-id]').length,
    last: [...document.querySelectorAll('[data-message-id]')].slice(-1)[0]?.textContent?.slice(0, 40) ?? '',
  }));
  // A tap on the partner's last bubble, on its own words (its quote, at the top, is another target).
  const tapLast = async () => {
    const box = await page.locator('[data-message-bubble]').last().boundingBox();
    await page.mouse.click(box.x + 24, box.y + box.height - 16);
  };
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(`${base}design.html?frame=${encodeURIComponent('chat/seen/point-try')}&theme=${walkTheme}&lang=zh&touch=1`);
  await page.waitForSelector('body[data-design-ready]', { timeout: 15_000 }).catch(() => notes.push('never ready'));
  await step('open', async () => { await page.waitForTimeout(600); await snap('open'); seen.open = await facts(); });
  await step('only reacts', async () => {
    await chip('只表态'); await page.waitForTimeout(120); await snap('eyes-turning');
    for (const at of [300, 350, 400]) { await page.waitForTimeout(at); await snap('thumb-plays'); }
    await page.waitForTimeout(600); await snap('eyes-turned'); seen.reacted = await facts();
  });
  await step('he sends', async () => {
    await chip('我发一条'); await page.waitForTimeout(700); await snap('sent');
    await page.waitForTimeout(850);
    for (const at of [200, 350, 400, 400, 400, 500]) { await page.waitForTimeout(at); await snap('eyes-playing'); }
    seen.seen = await facts();
  });
  await step('it answers', async () => {
    await chip('回最后一条');
    for (const at of [40, 30, 30, 30, 30, 30, 60]) { await page.waitForTimeout(at); await snap('eyes-flying'); }
    await page.waitForTimeout(600); await snap('answered'); seen.answered = await facts();
  });
  await step('drawn eyes', async () => {
    await chip('画的'); await chip('我发一条');
    await page.waitForTimeout(1600);
    for (const at of [150, 300, 400, 500, 600, 900]) { await page.waitForTimeout(at); await snap('drawn-eyes-rolling'); }
    await chip('只表态'); await page.waitForTimeout(700); await snap('drawn-eyes-turned');
    await chip('我发一条'); await page.waitForTimeout(1900 + 3000);
    await chip('回最后一条'); await page.waitForTimeout(170); await snap('drawn-eyes-flying'); await page.waitForTimeout(700);
    await chip('成套的');
  });
  await step('answers an older one', async () => {
    await chip('我发一条'); await page.waitForTimeout(1900);
    await chip('我发一条'); await page.waitForTimeout(1900);
    await chip('回前面的'); await page.waitForTimeout(800); await snap('answer-older'); seen.older = await facts();
  });
  await step('quotes a sentence', async () => { await chip('引一句'); await page.waitForTimeout(800); await snap('quote-sentence'); seen.sentence = await facts(); });
  await step('jump and back', async () => {
    await page.locator('[data-point-quote]:not([disabled])').last().click({ timeout: 3000 });
    await page.waitForTimeout(900); await snap('jumped-words-lit'); seen.jumped = await facts();
    await page.click('[data-point-back] button', { timeout: 3000 });
    await page.waitForTimeout(1200); await snap('back'); seen.back = await facts();
  });
  await step('tap a bubble', async () => {
    await tapLast();
    await page.waitForTimeout(300); await snap('bar'); seen.bar = await facts();
    await page.click('[data-point-bar] button[aria-label="❤️"]', { timeout: 3000 });
    for (const at of [250, 400, 500]) { await page.waitForTimeout(at); await snap('his-reaction-plays'); }
    await page.waitForTimeout(500); await snap('his-reaction'); seen.hisReaction = await facts();
    await page.locator('[data-point-pill] button[data-emoji="❤️"]').last().click({ timeout: 3000 });
    await page.waitForTimeout(400); seen.takenBack = await facts();
  });
  await step('he quotes', async () => {
    await tapLast();
    await page.click(`[data-point-bar] button:has-text("引用")`, { timeout: 3000 });
    await page.waitForTimeout(300); await snap('draft-quote'); seen.draft = await facts();
    const field = page.locator('[contenteditable="true"]:visible').first();
    await field.click({ timeout: 3000 });
    await page.keyboard.type('这句再短一点');
    await page.keyboard.press('Enter');
    await page.waitForTimeout(900); await snap('sent-with-quote'); seen.sentWithQuote = await facts();
  });
  await step('selects words', async () => {
    await page.evaluate(() => {
      const bubble = [...document.querySelectorAll('[data-message-bubble]')].slice(-1)[0];
      const walker = document.createTreeWalker(bubble, NodeFilter.SHOW_TEXT, { acceptNode: (node) => (node.parentElement?.closest('[data-point-quote], [data-point-pill]') ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT) });
      const node = walker.nextNode();
      const range = document.createRange();
      range.setStart(node, 0);
      range.setEnd(node, Math.min(4, node.data.length));
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      document.dispatchEvent(new Event('selectionchange'));
    });
    await page.waitForTimeout(1100); await snap('selection-bar');
    seen.selectionBar = await page.evaluate(() => { const bar = document.querySelector('body > [role="toolbar"]:not([data-point-bar])'); return bar ? { dressed: bar.dataset.pointDressed !== undefined, text: (bar.textContent ?? '').slice(0, 60), box: (() => { const b = bar.getBoundingClientRect(); return `${Math.round(b.left)},${Math.round(b.top)} ${Math.round(b.width)}x${Math.round(b.height)}`; })() } : null; });
    await page.click('body > [role="toolbar"] [data-point-emojis] button[aria-label="😂"]', { timeout: 3000 });
    await page.waitForTimeout(500); await snap('reacted-from-selection'); seen.fromSelection = await facts();
  });
  await step('more emojis', async () => {
    await tapLast();
    await page.click('[data-point-bar] button[aria-label="更多表情"]', { timeout: 3000 });
    await page.waitForTimeout(900); await snap('catalog');
    await page.keyboard.press('Escape'); await page.waitForTimeout(400);
  });
  await step('the seeded ones', async () => {
    // Screen by screen through the end of the conversation as it was opened.
    await page.evaluate(() => { const row = document.querySelector('[data-message-id]'); let el = row?.parentElement; while (el && el.scrollHeight <= el.clientHeight + 4) el = el.parentElement; window.__scroller = el; });
    for (let index = 0; index < 5; index += 1) {
      await page.evaluate(() => { window.__scroller.scrollTop += 520; });
      await page.waitForTimeout(450); await snap(`scroll-${index}`);
    }
  });
  await writeFile(join(dir, 'point.json'), JSON.stringify({ notes, seen }, null, 1));
  await page.close();
}
async function seenWalk() {
  const dir = join(out, '_walk');
  await mkdir(dir, { recursive: true });
  const walkTheme = theme ?? 'light';
  if (prefixes.every((each) => each.startsWith('chat/seen/point-words'))) {
    await wordsWalk(dir, walkTheme, prefixes.every((each) => each.startsWith('chat/seen/point-words-c')) ? ['c'] : ['a', 'b', 'c']);
    return;
  }
  if (prefixes.every((each) => each.startsWith('chat/seen/point'))) {
    await pointWalk(dir, walkTheme);
    return;
  }
  // The changed mark and its sheet: opened, gone back through, rewritten while it is open, five rewrites.
  {
    const page = await context.newPage();
    const notes = [];
    page.on('console', (message) => {
      if (message.type() === 'error') notes.push(`console: ${message.text()}`);
    });
    page.on('pageerror', (error) => notes.push(`page: ${String(error)}`));
    const step = async (name, act) => {
      try {
        await act();
      } catch (error) {
        notes.push(`${name}: ${String(error).split('\n')[0]}`);
      }
    };
    const snap = (name) => page.screenshot({ path: join(dir, `changed-${name}.png`) });
    const head = () => page.evaluate(() => (document.querySelector('[data-history-head]')?.textContent ?? '').trim());
    const marked = () => page.evaluate(() => ({
      ins: [...document.querySelectorAll('[data-history-body] ins')].map((el) => el.textContent).slice(0, 6),
      del: [...document.querySelectorAll('[data-history-body] del')].map((el) => el.textContent).slice(0, 6),
      pieces: [...document.querySelectorAll('[data-history-body] [data-changed-piece]')].map((el) => `${el.dataset.changedPiece}:${el.tagName}:${(el.textContent ?? '').trim().slice(0, 24)}`).slice(0, 8),
      scroll: Math.round(document.querySelector('[data-history-body]')?.scrollTop ?? -1),
      seen: (() => { const el = document.querySelector('[data-history-body] ins, [data-history-body] del, [data-history-body] [data-changed-piece]'); const b = document.querySelector('[data-history-body]'); if (!el || !b) return ''; const r = el.getBoundingClientRect(); const v = b.getBoundingClientRect(); return r.top >= v.top && r.bottom <= v.bottom ? 'first change in view' : 'FIRST CHANGE OUT OF VIEW'; })(),
      sheet: (() => { const box = document.querySelector('[data-history-sheet]')?.getBoundingClientRect(); return box ? `${Math.round(box.top)},${Math.round(box.height)}` : ''; })(),
    }));
    const place = () => page.evaluate(() => {
      const el = document.querySelector('[data-changed-mark="last"]');
      const box = el?.getBoundingClientRect();
      return box ? `${Math.round(box.left)},${Math.round(box.top)} ${el.dataset.look}` : '';
    });
    const chip = (label) => page.click(`[data-agent-hidden] button:text-is("${label}")`, { timeout: 3000 });
    const seen = {};
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(`${base}design.html?frame=${encodeURIComponent('chat/seen/changed-try')}&theme=${walkTheme}&lang=zh&touch=1`);
    await page.waitForSelector('body[data-design-ready]', { timeout: 15_000 }).catch(() => notes.push('never ready'));
    await step('open', async () => { await page.waitForTimeout(500); await snap('00-open'); seen.rest = await place(); });
    for (const [key, back] of [['short', 1], ['anew', 1], ['progress', 11], ['long', 2]]) {
      await step(key, async () => {
        await chip({ short: '短句', anew: '重写', progress: '进度', long: '长文' }[key]);
        await page.waitForTimeout(300);
        await page.click(`[data-changed-mark="${key}"]`, { timeout: 3000 });
        await page.waitForTimeout(500);
        const walk = [{ head: await head(), ...(await marked()) }];
        for (let index = 0; index < back; index += 1) {
          await page.click('[data-history-older]', { timeout: 3000 });
          await page.waitForTimeout(120);
          walk.push({ head: await head(), ...(await marked()) });
        }
        seen[key] = walk;
        await page.keyboard.press('Escape');
        await page.waitForTimeout(400);
      });
    }
    await step('while open', async () => {
      await chip('最新');
      await chip('5 秒后改');
      await page.click('[data-changed-mark="last"]', { timeout: 3000 });
      await page.waitForTimeout(600); await snap('01-last-open'); const first = { head: await head(), ...(await marked()) };
      await page.waitForTimeout(5200); await snap('02-rewritten-while-open'); const arrived = { head: await head(), ...(await marked()) };
      await page.click('[data-history-newer]', { timeout: 3000 });
      await page.waitForTimeout(200); await snap('03-the-new-one'); const next = { head: await head(), ...(await marked()) };
      seen.whileOpen = [first, arrived, next];
      await page.keyboard.press('Escape');
      await page.waitForTimeout(400);
    });
    await step('burst', async () => {
      await chip('连改五次');
      const places = [];
      for (let index = 0; index < 22; index += 1) {
        await page.waitForTimeout(500);
        places.push(await place());
      }
      // Where the mark stood through five rewrites: one place.
      seen.burst = [...new Set(places)];
      await snap('04-burst-end');
    });
    await step('own', async () => { await chip('我发一条'); await page.waitForTimeout(2000); await snap('05-his-own-seen'); });
    await writeFile(join(dir, 'changed.json'), JSON.stringify({ notes, seen }, null, 1));
    await page.close();
  }
  if (prefixes.every((each) => each.startsWith('chat/seen/changed'))) return;
  for (const variant of ['emoji', 'tick', 'face', 'bubble', 'eyes']) {
    const page = await context.newPage();
    const notes = [];
    page.on('console', (message) => {
      if (message.type() === 'error') notes.push(`console: ${message.text()}`);
    });
    page.on('pageerror', (error) => notes.push(`page: ${String(error)}`));
    const step = async (name, act) => {
      try {
        await act();
      } catch (error) {
        notes.push(`${name}: ${String(error).split('\n')[0]}`);
      }
    };
    const snap = (name) => page.screenshot({ path: join(dir, `${variant}-${name}.png`) });
    const marks = () => page.evaluate(() => [...document.querySelectorAll('[data-seen-mark]')].map((el) => {
      const box = el.getBoundingClientRect();
      return `${el.dataset.seenMark}@${Math.round(box.left)},${Math.round(box.top)}`;
    }));
    const chip = (label) => page.click(`[data-agent-hidden] button:text-is("${label}")`, { timeout: 3000 });
    const seen = {};
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(`${base}design.html?frame=${encodeURIComponent('chat/seen/try')}&theme=${walkTheme}&lang=zh&v=${variant}&touch=1`);
    await page.waitForSelector('body[data-design-ready]', { timeout: 15_000 }).catch(() => notes.push('never ready'));
    await step('open', async () => { await snap('00-open'); });
    await step('short', async () => {
      await chip('短');
      await page.waitForTimeout(700); await snap('01-sent'); seen.sent = await marks();
      await page.waitForTimeout(1250); await snap('02-seen'); seen.seen = await marks();
      await page.waitForTimeout(2700); await snap('03-answered'); seen.answered = await marks();
    });
    await step('typed', async () => {
      const field = page.locator('[contenteditable="true"]:visible').first();
      await field.click({ timeout: 3000 });
      await page.keyboard.type('标题再短一点');
      await page.keyboard.press('Enter');
      await page.waitForTimeout(250);
      const typed = page.locator('[data-message-id]', { hasText: '标题再短一点' });
      if ((await typed.count()) === 0) await page.click('role=button[name="发送"]', { timeout: 3000 });
      await page.waitForTimeout(120); await snap('04-typed-pending');
      await page.waitForTimeout(600); await snap('05-typed-sent');
      await page.waitForTimeout(1500); await snap('06-typed-seen'); seen.typed = await marks();
      await page.waitForTimeout(2800); await snap('07-typed-no-answer'); seen.noAnswer = await marks();
      seen.typedRows = [String(await typed.count())];
    });
    await step('three', async () => {
      await chip('三条');
      await page.waitForTimeout(1250); await snap('08-three-sent');
      await page.waitForTimeout(1900); await snap('09-three-seen'); seen.three = await marks();
      await page.waitForTimeout(2700); await snap('10-three-answered');
    });
    await step('kinds', async () => {
      for (const label of ['语音', '图片', '长']) {
        await chip(label);
        await page.waitForTimeout(350);
      }
      await page.waitForTimeout(600); await snap('11-kinds-sent');
      await page.waitForTimeout(1800); await snap('12-kinds-seen'); seen.kinds = await marks();
      await page.waitForTimeout(2800); await snap('13-kinds-end');
    });
    await step('busy', async () => {
      await chip('正忙');
      await chip('短');
      await page.waitForTimeout(900);
      await chip('短');
      await page.waitForTimeout(1500); await snap('14-busy-waiting'); seen.busyWaiting = await marks();
      await page.waitForTimeout(7200); await snap('15-busy-seen'); seen.busySeen = await marks();
      await page.waitForTimeout(2800); await snap('16-busy-end');
    });
    await step('scroll', async () => {
      await page.evaluate(() => {
        const row = document.querySelector('[data-message-id]');
        let el = row?.parentElement;
        while (el && el.scrollHeight <= el.clientHeight + 4) el = el.parentElement;
        if (el) el.scrollTop = el.scrollHeight / 2;
      });
      await page.waitForTimeout(500); await snap('17-scrolled-back'); seen.scrolled = await marks();
    });
    await step('reduced', async () => {
      await page.emulateMedia({ reducedMotion: 'reduce' });
      await chip('空闲');
      await chip('短');
      await page.waitForTimeout(1620); await snap('18-reduced-seen'); seen.reduced = await marks();
      seen.said = [await page.evaluate(() => document.querySelector('[role="status"][aria-live]')?.textContent ?? '')];
    });
    await writeFile(join(dir, `${variant}.json`), JSON.stringify({ notes, seen }, null, 1));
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
      seenLines.push(line);
    }
  };
  await Promise.all(Array.from({ length: Math.min(jobs, tasks.length) }, worker));
  // SCRATCH (the seen lab): the page to hold, walked as a hand would, a picture after each step.
  if (lang === 'zh' && prefixes.some((each) => each.startsWith('chat/seen'))) await seenWalk();
  if (completedCount !== selectedCount) throw new Error(`completed ${completedCount} of ${selectedCount} selected shots`);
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
      { id: s.id, file: s.file, title: s.title, status: s.status, theme: s.theme, lang, width: s.width, height: s.height, interaction: Boolean(s.hover || s.click?.length || s.press || s.keyHold || s.safeArea), hash: s.hash, src: relative(dirname(manifestPath), s.png).split('\\').join('/'), canvas },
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
// SCRATCH (the seen lab): what each frame logged, and the page to hold as a small static app, come down
// with the pictures; the run stays green so that they do.
if (lang === 'zh' && prefixes.some((each) => each.startsWith('chat/seen'))) {
  await writeFile(join(out, '_lines.json'), JSON.stringify(seenLines, null, 1));
  const { spawnSync } = await import('node:child_process');
  const built = spawnSync(process.execPath, [join(uiRoot, 'scripts', 'design-build-seen.scratch.mjs'), join(out, '_seen')], { cwd: uiRoot, stdio: 'inherit' });
  console.error(`SEEN_BUILD ${built.status}`);
  process.exit(0);
}
process.exit(failed ? 1 : 0);
