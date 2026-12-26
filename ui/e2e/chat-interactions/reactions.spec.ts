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
