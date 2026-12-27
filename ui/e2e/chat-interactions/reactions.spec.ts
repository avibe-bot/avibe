import type { Page } from '@playwright/test';

import { expect, test } from '../support/browserTest';

import { AT_HAND } from '../../src/lib/reactionEmojis';

/**
 * A drawing plays once, when it is put there, and stands still before and after. Only a browser can say so: the
 * player, the moving file and the picture are loaded one after the other, and the motion is the player's own.
 */
const open = async (page: Page) => {
  const errors: string[] = [];
  page.on('pageerror', (error) => errors.push(error.message));
  const asked: string[] = [];
  page.on('request', (request) => asked.push(request.url()));
  await page.goto('/e2e/chat-interactions/reactions-fixture.html');
  await expect(page.locator('[data-reaction] img')).toHaveCount(1);
  return { errors, asked };
};
const put = (page: Page, emoji: string) => page.getByTestId('hand').getByRole('button', { name: emoji, exact: true }).click();
const moving = (page: Page) => page.locator('[data-drawing][data-playing] svg');
/** The shortest drawing is over in less than half a second, so the page itself keeps what happened. */
type Played = { times: number; moved: boolean; pictureHidden: boolean };
const keepWhatPlays = (page: Page) => page.evaluate(() => {
  const played = { times: 0, moved: false, pictureHidden: false };
  (window as unknown as { played: typeof played }).played = played;
  let now: Element | null = null;
  let first = '';
  new MutationObserver(() => {
    const svg = document.querySelector('[data-drawing][data-playing] svg');
    if (svg !== now) {
      now = svg;
      if (svg) {
        played.times += 1;
        first = svg.innerHTML;
      }
    }
    if (!svg) return;
    if (!played.moved) played.moved = svg.innerHTML !== first;
    const picture = svg.closest('[data-drawing]')!.querySelector('img');
    if (picture && getComputedStyle(picture).visibility === 'hidden') played.pictureHidden = true;
  }).observe(document.body, { subtree: true, childList: true, attributes: true });
});
const played = (page: Page) => page.evaluate(() => (window as unknown as { played: Played }).played);

for (const emoji of AT_HAND.slice(1)) {
  test(`${emoji} plays once and stands`, async ({ page }) => {
    const { errors, asked } = await open(page);
    // What stood there already does not move, and brings no player.
    await expect(moving(page)).toHaveCount(0);
    expect(asked.filter((url) => /lottie|noto\/[^/]*\.json|drawingFiles/.test(url))).toEqual([]);

    await keepWhatPlays(page);
    await put(page, emoji);
    const drawing = page.locator(`[data-drawing="${emoji}"]`).first();
    await expect.poll(() => played(page), { timeout: 15_000 }).toEqual({ times: 1, moved: true, pictureHidden: true });
    await expect(moving(page)).toHaveCount(0, { timeout: 15_000 });
    await expect(drawing.locator('img')).toHaveCSS('visibility', 'visible');
    await expect(drawing).not.toHaveAttribute('data-playing', '');
    await page.waitForTimeout(500);
    expect((await played(page)).times).toBe(1);
    expect(errors).toEqual([]);
    // Everything comes from the page's own address.
    expect(asked.filter((url) => !url.startsWith(new URL(page.url()).origin) && !/^(data|blob):/.test(url))).toEqual([]);
  });
}

test('for who wants less motion it stands there at once', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  const { asked } = await open(page);
  await put(page, AT_HAND[3]);
  await expect(page.locator('[data-reaction]')).toHaveCount(2);
  await page.waitForTimeout(800);
  await expect(moving(page)).toHaveCount(0);
  expect(asked.filter((url) => /lottie|drawingFiles/.test(url))).toEqual([]);
});

test('on some words it stands over the end of the last line, and no letter moves for it', async ({ page }) => {
  const { errors } = await open(page);
  const bubble = page.locator('[data-message-id="two"] [data-message-bubble]');
  /** Where every letter stands, and how large the bubble is. */
  const letters = () => bubble.evaluate((node) => {
    const home = node.getBoundingClientRect();
    const all = [`${home.width} ${home.height}`];
    const one = document.createRange();
    const walker = document.createTreeWalker(node, NodeFilter.SHOW_TEXT);
    for (let text = walker.nextNode() as Text | null; text; text = walker.nextNode() as Text | null) {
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
