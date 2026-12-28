import { readFileSync } from 'node:fs';

import type { Page } from '@playwright/test';

import { expect, test } from '../support/browserTest';

const { at_hand: AT_HAND } = JSON.parse(readFileSync(new URL('../../../vibe/data/reaction_emojis.json', import.meta.url), 'utf8')) as { at_hand: string[] };

/**
 * An emoji plays once, when it is put there, and stands still before and after. Only a browser can say so: the glyph is
 * the system's own, and what moves it are animations of the browser, one handing over to the next.
 */
const open = async (page: Page) => {
  const errors: string[] = [];
  page.on('pageerror', (error) => errors.push(error.message));
  const asked: string[] = [];
  page.on('request', (request) => asked.push(request.url()));
  await page.goto('/e2e/chat-interactions/reactions-fixture.html');
  await expect(page.locator('[data-reaction]')).toHaveCount(1);
  return { errors, asked };
};
const button = (page: Page, emoji: string) => page.getByTestId('hand').getByRole('button', { name: emoji, exact: true });
/** What is seen of the emoji in every frame, from the tap until it has long been still: where its middle is, how large. */
type Seen = { x: number; y: number; size: number; flies: boolean };
const watch = (page: Page, emoji: string, ms = 2_200) => page.evaluate(async ([emoji, ms]) => {
  const at = (el: Element) => { const box = el.getBoundingClientRect(); return { x: box.x + box.width / 2, y: box.y + box.height / 2, size: box.width }; };
  const frames: (Seen | null)[] = [];
  const until = performance.now() + Number(ms);
  while (performance.now() < until) {
    await new Promise((next) => { requestAnimationFrame(next); });
    const home = Array.from(document.querySelectorAll<HTMLElement>('[data-reaction] [data-drawing]')).find((each) => each.dataset.drawing === emoji);
    if (!home) continue;
    const flying = document.querySelector('[data-emoji-sky] > span > [data-glyph]');
    const shown = getComputedStyle(home).opacity !== '0';
    // Here or on its way: never both, and never neither.
    frames.push(Boolean(flying) === shown ? null : { ...at(flying ?? home.querySelector('[data-glyph]')!), flies: Boolean(flying) });
  }
  return frames;
}, [emoji, ms] as const);
const still = (page: Page) => page.evaluate(() => document.getAnimations().filter((each) => !(each instanceof CSSTransition)).length + document.querySelectorAll('[data-emoji-sky], [data-playing]').length);

for (const emoji of [...AT_HAND.slice(1), '🚀', '🥂', '🐢']) {
  test(`${emoji} comes from under the finger, plays once and stands`, async ({ page }) => {
    const { errors, asked } = await open(page);
    expect(await still(page)).toBe(0);
    const from = (await button(page, emoji).boundingBox())!;
    const seen = watch(page, emoji);
    await button(page, emoji).click();
    const frames = await seen;
    // In every frame it is somewhere, and there is one of it.
    expect(frames.filter((each) => !each)).toEqual([]);
    const all = frames as Seen[];
    expect(all[0].flies).toBe(true);
    expect(Math.hypot(all[0].x - from.x - from.width / 2, all[0].y - from.y - from.height / 2)).toBeLessThan(60);
    // Once there, it plays larger than it stands, and never flies again.
    const there = all.findIndex((each) => !each.flies);
    expect(all.slice(there).some((each) => each.flies)).toBe(false);
    expect(Math.max(...all.slice(there).map((each) => each.size))).toBeGreaterThan(24);
    const last = all.at(-1)!;
    expect(last.size).toBeCloseTo(18, 0);
    const place = (await page.locator(`[data-reaction="${emoji}"]`).boundingBox())!;
    expect(Math.abs(last.x - place.x - place.width / 2)).toBeLessThan(1);
    expect(await still(page)).toBe(0);
    // Whole again, also one that came apart.
    const parts = page.locator(`[data-reaction="${emoji}"] [data-glyph] > *`);
    await expect(parts).toHaveCount(1);
    await expect(parts).toBeVisible();
    expect(errors).toEqual([]);
    // The drawing is the system's: no picture, and nothing from anywhere else.
    expect(asked.filter((url) => /assets\/noto\//.test(url))).toEqual([]);
    expect(asked.filter((url) => !url.startsWith(new URL(page.url()).origin) && !/^(data|blob):/.test(url))).toEqual([]);
  });
}

test('one the partner puts there comes where it stands, and what flies from it goes along when the page is scrolled', async ({ page }) => {
  await open(page);
  await page.evaluate(() => { document.body.style.height = '3000px'; });
  await page.getByTestId('partner').click();
  const apart = () => page.evaluate(() => {
    const home = Array.from(document.querySelectorAll<HTMLElement>('[data-reaction] [data-drawing]')).at(-1)!.getBoundingClientRect();
    const paper = document.querySelector('[data-emoji-sky] > span')?.getBoundingClientRect();
    return paper ? Math.hypot(paper.x - home.x - home.width / 2, paper.y - home.y - home.height / 2) : null;
  });
  expect(await page.locator('[data-emoji-sky] > span > [data-glyph]').count()).toBe(0);
  expect(await apart()).toBeLessThan(1);
  await page.evaluate(async () => {
    document.documentElement.scrollTop = 60;
    await new Promise((next) => { requestAnimationFrame(() => requestAnimationFrame(next)); });
  });
  expect(await apart()).toBeLessThan(1);
  await expect.poll(() => still(page)).toBe(0);
});

test('what flies for it goes with it when its row leaves the page', async ({ page }) => {
  await open(page);
  await button(page, AT_HAND[3]).click();
  await expect(page.locator('[data-emoji-sky]')).toHaveCount(1);
  await page.getByTestId('gone').click();
  expect(await page.locator('[data-emoji-sky]').count()).toBe(0);
});

test('for who wants less motion it stands there at once', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await open(page);
  const seen = watch(page, AT_HAND[3], 800);
  await button(page, AT_HAND[3]).click();
  const frames = await seen;
  expect(new Set(frames.map((each) => each && `${each.x} ${each.y} ${each.size} ${each.flies}`)).size).toBe(1);
  expect(await still(page)).toBe(0);
});

test('on some words it stands over the end of the last line, and no letter moves for it', async ({ page }) => {
  const { errors } = await open(page);
  const bubble = page.locator('[data-message-id="two"] [data-message-bubble]');
  /** Where every letter of the message stands, and how large the bubble is. */
  const letters = () => bubble.evaluate((node) => {
    const home = node.getBoundingClientRect();
    const all = [`${home.width} ${home.height}`];
    const one = document.createRange();
    const walker = document.createTreeWalker(node, NodeFilter.SHOW_TEXT);
    for (let text = walker.nextNode() as Text | null; text; text = walker.nextNode() as Text | null) {
      if (text.parentElement!.closest('[data-word-marks]')) continue;
      for (let at = 0; at < text.data.length; at += 1) {
        one.setStart(text, at);
        one.setEnd(text, at + 1);
        const box = one.getBoundingClientRect();
        if (box.width) all.push(`${text.data[at]} ${Math.round(box.left - home.left)} ${Math.round(box.top - home.top)}`);
      }
    }
    return all;
  });
  const before = await letters();
  await page.getByTestId('mark').click();
  // The third is in the part of the table that is out of sight.
  await expect(bubble.locator('[data-word-mark]')).toHaveCount(2);
  await page.waitForTimeout(1_200);
  expect(await letters()).toEqual(before);

  const from = await bubble.evaluate((node) => {
    const text = Array.from(node.querySelectorAll('p')).flatMap((each) => Array.from(each.childNodes)).find((each) => each.textContent?.includes('or drop')) as Text;
    const words = document.createRange();
    words.setStart(text, text.data.lastIndexOf('the end'));
    words.setEnd(text, text.data.lastIndexOf('the end') + 'the end'.length);
    const lines = words.getClientRects();
    return { right: lines[lines.length - 1].right, top: lines[lines.length - 1].top };
  });
  const mark = (await bubble.locator('[data-word-mark]').last().boundingBox())!;
  expect(Math.abs(mark.x + mark.width / 2 - from.right - 3)).toBeLessThan(1);
  expect(Math.abs(mark.y + mark.height / 2 - from.top + 1)).toBeLessThan(1);
  // The first passage goes over the end of a line and has one under each part; the other has one.
  await expect(bubble.locator('[data-word-line]')).toHaveCount(3);

  await bubble.evaluate((node) => {
    let box = node.querySelector('table')!.parentElement!;
    while (box !== node && box.scrollWidth <= box.clientWidth) box = box.parentElement!;
    box.scrollLeft = box.scrollWidth;
  });
  await expect(bubble.locator('[data-word-mark]')).toHaveCount(3);
  expect(errors).toEqual([]);
});
