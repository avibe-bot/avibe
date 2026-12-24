import { expect, test, type Page } from '../support/browserTest';

const transcript = (page: Page) => page.locator('[data-testid="chat-transcript"]');
const unreadDivider = (page: Page) => page.locator('[data-unread-divider]');
const unreadChip = (page: Page) => page.locator('[data-unread-jump-chip]');
const toLatest = (page: Page) => page.getByRole('button', { name: /scroll to (bottom|latest)|滚动到底部|回到最新/i });

async function openLab(page: Page, query: string) {
  await page.goto(`/e2e/chat-scroll/fixture.html?${query}`);
  await transcript(page).waitFor({ state: 'visible' });
  // Match motion.spec.ts: the lazy MentionEditor mounts after the transcript and
  // grows the composer by one line (~36px). Wait for it on writable views so
  // initial pin-to-bottom assertions don't race the editor swap on slow runners.
  if (!/(^|&)viewer=1(&|$)/.test(query)) {
    await expect(page.locator('[contenteditable="true"]').first()).toBeAttached();
  }
  await expect.poll(() => fromBottom(page)).toBeLessThanOrEqual(1);
  await page.waitForTimeout(300);
}

const fromBottom = (page: Page) =>
  transcript(page).evaluate((el) => Math.max(0, el.scrollHeight - el.clientHeight - el.scrollTop));

// Wait until a jump/glide animation has finished moving the transcript rather
// than using a fixed timeout that can race reloadLatest + 250-350ms glideToLatest.
const waitForScrollSettled = (page: Page) =>
  transcript(page).evaluate(
    (el) =>
      new Promise<void>((resolve) => {
        const deadline = performance.now() + 3000;
        let lastTop = el.scrollTop;
        let lastHeight = el.scrollHeight;
        let stableFrames = 0;
        const tick = () => {
          const top = el.scrollTop;
          const height = el.scrollHeight;
          if (top === lastTop && height === lastHeight) {
            stableFrames += 1;
            if (stableFrames >= 4) {
              resolve();
              return;
            }
          } else {
            lastTop = top;
            lastHeight = height;
            stableFrames = 0;
          }
          if (performance.now() >= deadline) {
            resolve();
            return;
          }
          requestAnimationFrame(tick);
        };
        requestAnimationFrame(tick);
      }),
  );

const dividerOffsetFromViewportTop = (page: Page) =>
  page.evaluate(() => {
    const scroller = document.querySelector<HTMLElement>('[data-testid="chat-transcript"]')!;
    const divider = scroller.querySelector<HTMLElement>('[data-unread-divider]');
    if (!divider) return null;
    return divider.getBoundingClientRect().top - scroller.getBoundingClientRect().top;
  });

test('3 short unread messages: divider visible on open, no chip, lands at bottom, marks read after bootstrap', async ({ page }) => {
  await openLab(page, 'delay=0&images=0&count=5&unread=3&short=1');

  expect(await fromBottom(page)).toBeLessThanOrEqual(1);
  await expect(unreadDivider(page)).toBeVisible();
  await expect(unreadChip(page)).toBeHidden();
  expect(await page.evaluate(() => window.__scrollLab.markReadCount())).toBe(1);
});

test('40 unread messages: chip count equals badge, lands at bottom, tap scrolls divider to top and dismisses permanently', async ({ page }) => {
  await openLab(page, 'delay=0&images=0&count=50&unread=40');

  expect(await fromBottom(page)).toBeLessThanOrEqual(1);
  const badge = await page.evaluate(() => window.__scrollLab.badgeCount());
  expect(badge).toBe(40);
  await expect(unreadChip(page)).toBeVisible();
  await expect(unreadChip(page)).toContainText('40');
  expect(await page.evaluate(() => window.__scrollLab.markReadCount())).toBe(1);

  // Tap chip -> jumps to divider near top of viewport, hides chip, shows bottom jump-to-latest.
  await unreadChip(page).click();
  await page.waitForTimeout(250);
  await expect(unreadChip(page)).toBeHidden();
  await expect(unreadDivider(page)).toBeVisible();
  const topOffset = await dividerOffsetFromViewportTop(page);
  expect(topOffset).not.toBeNull();
  expect(Math.abs(topOffset! - 16)).toBeLessThanOrEqual(24);
  await expect(toLatest(page)).toBeVisible();

  // Scrolling back down to latest must NOT resurrect the chip in this visit,
  // even after new live messages arrive while pinned at the bottom.
  await toLatest(page).click();
  await expect(toLatest(page)).toBeHidden();
  await waitForScrollSettled(page);
  expect(await fromBottom(page)).toBeLessThanOrEqual(1);
  await expect(unreadChip(page)).toBeHidden();
  await page.evaluate(() => window.__scrollLab.push('New live reply after returning to bottom.'));
  await page.waitForTimeout(200);
  expect(await fromBottom(page)).toBeLessThanOrEqual(1);
  await expect(unreadChip(page)).toBeHidden();
  // Divider stays placed for the rest of this visit.
  await expect(unreadDivider(page)).toHaveCount(1);
});

test('once-per-visit rule: scroll into view dismisses chip, backgrounding keeps state, leaving and returning clears both', async ({ page }) => {
  await openLab(page, 'delay=0&images=0&count=50&unread=40');

  await expect(unreadChip(page)).toBeVisible();
  await expect(unreadDivider(page)).toHaveCount(1);

  // Backgrounding the app/tab does NOT count as leaving the conversation.
  await page.evaluate(() => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
    document.dispatchEvent(new Event('visibilitychange'));
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    document.dispatchEvent(new Event('visibilitychange'));
  });
  await page.waitForTimeout(100);
  await expect(unreadChip(page)).toBeVisible();
  await expect(unreadDivider(page)).toHaveCount(1);

  // Scrolling up until the divider enters view dismisses the chip permanently for this visit.
  await page.evaluate(() => {
    const scroller = document.querySelector<HTMLElement>('[data-testid="chat-transcript"]')!;
    const divider = scroller.querySelector<HTMLElement>('[data-unread-divider]')!;
    const sRect = scroller.getBoundingClientRect();
    const dRect = divider.getBoundingClientRect();
    window.__scrollLab.reader();
    scroller.scrollTop = Math.max(0, scroller.scrollTop + (dRect.top - sRect.top) - 40);
    scroller.dispatchEvent(new Event('scroll'));
  });
  await page.waitForTimeout(150);
  await expect(unreadChip(page)).toBeHidden();

  // Scrolling back to the bottom keeps the chip dismissed.
  await transcript(page).evaluate((el) => {
    window.__scrollLab.reader();
    el.scrollTop = el.scrollHeight;
    el.dispatchEvent(new Event('scroll'));
  });
  await page.waitForTimeout(150);
  await expect(unreadChip(page)).toBeHidden();

  // Leaving to another Session and coming back drops both divider and chip.
  await page.evaluate(() => window.__scrollLab.navigate('/chat/sesscrolllab02'));
  await page.waitForTimeout(250);
  await page.evaluate(() => window.__scrollLab.navigate('/chat/sesscrolllab01'));
  await page.waitForTimeout(300);
  await expect(unreadDivider(page)).toHaveCount(0);
  await expect(unreadChip(page)).toBeHidden();
});

test('long single reply (1 unread taller than the viewport): chip shown at open, tap lands on its start', async ({ page }) => {
  await openLab(page, 'delay=0&images=0&count=6&unread=1&longReply=1');

  expect(await fromBottom(page)).toBeLessThanOrEqual(1);
  await expect(unreadChip(page)).toBeVisible();
  await expect(unreadChip(page)).toContainText('1');

  await unreadChip(page).click();
  await page.waitForTimeout(250);
  await expect(unreadChip(page)).toBeHidden();
  await expect(unreadDivider(page)).toBeVisible();
  const topOffset = await dividerOffsetFromViewportTop(page);
  expect(topOffset).not.toBeNull();
  expect(Math.abs(topOffset! - 16)).toBeLessThanOrEqual(24);
});

test('more than 50 unread (outside loaded tail window): shows 99+ cap and loads around_id on tap', async ({ page }) => {
  await openLab(page, 'delay=0&images=0&count=150&unread=120');

  expect(await fromBottom(page)).toBeLessThanOrEqual(1);
  await expect(unreadDivider(page)).toHaveCount(0);
  await expect(unreadChip(page)).toBeVisible();
  await expect(unreadChip(page)).toContainText('99+');

  await unreadChip(page).click();
  await page.waitForTimeout(350);
  expect(await page.evaluate(() => window.__scrollLab.aroundReads())).toBe(1);
  await expect(unreadChip(page)).toBeHidden();
  await expect(unreadDivider(page)).toBeVisible();
  const topOffset = await dividerOffsetFromViewportTop(page);
  expect(topOffset).not.toBeNull();
  expect(Math.abs(topOffset! - 16)).toBeLessThanOrEqual(24);
  await expect(toLatest(page)).toBeVisible();

  // Bottom jump-to-latest button reloads the live tail as before.
  await toLatest(page).click();
  await expect(toLatest(page)).toBeHidden();
  await waitForScrollSettled(page);
  expect(await fromBottom(page)).toBeLessThanOrEqual(1);
});

test('non-owner viewer without chat capability gets neither divider nor chip and does not mark read', async ({ page }) => {
  await openLab(page, 'delay=0&images=0&count=50&unread=40&viewer=1');

  expect(await fromBottom(page)).toBeLessThanOrEqual(1);
  await expect(unreadDivider(page)).toHaveCount(0);
  await expect(unreadChip(page)).toBeHidden();
  expect(await page.evaluate(() => window.__scrollLab.markReadCount())).toBe(0);
});

test('sending a message cancels an in-flight off-window around_id unread jump', async ({ page }) => {
  await openLab(page, 'delay=0&images=0&count=150&unread=120&aroundDelay=400&sendDelay=30');

  await expect(unreadChip(page)).toBeVisible();
  await unreadChip(page).click();
  await expect(unreadChip(page)).toBeHidden();

  // Send a message while the slow around_id request is still in flight.
  const composer = page.locator('[contenteditable="true"], textarea').first();
  await composer.click();
  await composer.fill('Staying at the live tail');
  await page.keyboard.press('Enter');

  // Wait past aroundDelay so any uncancelled around_id response would have landed.
  await page.waitForTimeout(700);
  expect(await page.evaluate(() => window.__scrollLab.aroundReads())).toBe(1);
  await expect(page.getByText('Staying at the live tail')).toBeVisible();
  expect(await fromBottom(page)).toBeLessThanOrEqual(1);
  await expect(unreadDivider(page)).toHaveCount(0);
});
