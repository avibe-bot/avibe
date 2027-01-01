import { expect, test, type Locator, type Page } from '../support/browserTest';
import en from '../../src/i18n/en.json' with { type: 'json' };

// Holding a Bot's avatar in the Bots strip to talk to that Bot (docs/plans/bots.md D5), with a real
// mouse and real touches in a real browser: the fake microphone records, the fixture transcribes,
// and a release posts the words, marked as spoken, to the held Bot's conversation. A click opens
// the conversation, a right-click opens the menu, leaving the avatar or Esc cancels, a finger slides
// up to cancel, and an upward swipe scrolls the strip without starting a hold.

const strip = async (page: Page) => {
  await page.goto('/e2e/voice-shortcut/fixture.html?surface=strip');
  const region = page.getByRole('region', { name: en.bots.sectionLabel });
  await expect(region.getByRole('button', { name: 'Product' })).toBeVisible();
  return region;
};

const centerOf = async (target: Locator) => {
  const box = (await target.boundingBox())!;
  return { x: box.x + box.width / 2, y: box.y + box.height / 2 };
};

const posted = (page: Page) => page.evaluate(() => window.voiceShortcutTest.posted);
const opened = (page: Page) => page.locator('[data-opened]').getAttribute('data-opened');

test.describe('with a mouse', () => {
  test('holding an avatar speaks to that Bot, a click opens its conversation, and a right-click opens its menu', async ({ page }) => {
    const region = await strip(page);
    const pm = region.getByRole('button', { name: 'Product' });
    const at = await centerOf(pm);

    await page.mouse.move(at.x, at.y);
    await page.mouse.down();
    const card = page.getByRole('dialog', { name: 'To Product' });
    await expect(card).toBeVisible();
    await expect(page.locator('[data-voice-hint]')).toHaveText(en.voice.hintHomeMouse);
    await page.waitForTimeout(1_200);
    await page.mouse.up();
    await expect.poll(() => posted(page)).toEqual([
      { session: 'ses_pm', text: 'Send this transcript', metadata: { input: 'voice', client_message_id: expect.any(String) } },
    ]);
    // Recognition heard it in the Product Bot's own conversation: its last reply, and what the
    // user last said there.
    expect(await page.evaluate(() => window.voiceShortcutTest.contextReads)).toEqual(['ses_pm']);
    expect(await page.evaluate(() => window.voiceShortcutTest.transcribed.at(-1))).toEqual({
      reply: 'Answer from ses_pm',
      user_previous: 'Question for ses_pm',
      vocabulary: ['Vibey', 'Product'],
    });
    // The reader stays where they are; the toast's View opens the conversation.
    const toast = page.getByRole('status').filter({ hasText: 'Sent to Product' });
    await expect(toast).toBeVisible();
    expect(await opened(page)).toBe('/');
    await toast.getByRole('button', { name: en.voice.view }).click();
    await expect.poll(() => opened(page)).toBe('/chat/ses_pm');

    // A click is a click: the conversation opens and nothing is recorded.
    await region.getByRole('button', { name: 'Research' }).click();
    await expect.poll(() => opened(page)).toBe('/chat/ses_research');
    // A right-click is the menu, never a hold.
    await region.getByRole('button', { name: 'Writer' }).click({ button: 'right' });
    await expect(page.getByRole('menu').getByRole('menuitem', { name: en.bots.menu.editProfile })).toBeVisible();
    await page.waitForTimeout(800);
    await expect(page.getByRole('dialog', { name: 'To Writer' })).toHaveCount(0);
    expect(await posted(page)).toHaveLength(1);
  });

  test('leaving the avatar arms cancel and a release there sends nothing; Esc cancels at once', async ({ page }) => {
    const region = await strip(page);
    const at = await centerOf(region.getByRole('button', { name: 'Product' }));

    await page.mouse.move(at.x, at.y);
    await page.mouse.down();
    await expect(page.getByRole('dialog', { name: 'To Product' })).toBeVisible();
    await page.waitForTimeout(700);
    await page.mouse.move(at.x + 120, at.y + 60, { steps: 4 });
    await expect(page.locator('[data-voice-hint]')).toHaveText(en.voice.hintCancel);
    await page.mouse.up();
    await expect(page.getByRole('status').filter({ hasText: en.voice.cancelledShort })).toBeVisible();

    await page.mouse.move(at.x, at.y);
    await page.mouse.down();
    await expect(page.getByRole('dialog', { name: 'To Product' })).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(page.getByRole('dialog', { name: 'To Product' })).toHaveCount(0);
    await page.mouse.up();
    await page.waitForTimeout(500);
    expect(await posted(page)).toEqual([]);
  });
});

test('a take the system interrupts keeps its words, and Send posts them to that Bot', async ({ page }) => {
  const region = await strip(page);
  const at = await centerOf(region.getByRole('button', { name: 'Product' }));

  await page.mouse.move(at.x, at.y);
  await page.mouse.down();
  await expect(page.getByRole('dialog', { name: 'To Product' })).toBeVisible();
  await page.waitForTimeout(1_000);
  // The window loses focus mid-take (another app, a notification): nothing is sent or lost.
  await page.evaluate(() => window.dispatchEvent(new Event('blur')));
  const card = page.getByRole('dialog', { name: 'To Product' });
  await expect(card).toContainText('Send this transcript');
  await page.mouse.up();
  expect(await posted(page)).toEqual([]);
  await page.getByRole('button', { name: en.voice.send }).click();
  await expect.poll(() => posted(page)).toEqual([
    { session: 'ses_pm', text: 'Send this transcript', metadata: { input: 'voice', client_message_id: expect.any(String) } },
  ]);
});

test.describe('with a finger', () => {
  test.use({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true });

  /** Real touch input: `moves` are the points the finger passes through after `holdMs`. */
  async function touch(page: Page, from: { x: number; y: number }, holdMs: number, moves: { x: number; y: number }[] = []) {
    const cdp = await page.context().newCDPSession(page);
    const send = (type: 'touchStart' | 'touchMove' | 'touchEnd', at?: { x: number; y: number }) => cdp.send('Input.dispatchTouchEvent', {
      type,
      touchPoints: at ? [{ x: at.x, y: at.y, id: 1 }] : [],
    });
    await send('touchStart', from);
    await page.waitForTimeout(holdMs);
    for (const point of moves) {
      await send('touchMove', point);
      await page.waitForTimeout(40);
    }
    if (moves.length) await page.waitForTimeout(300);
    await send('touchEnd');
    await cdp.detach();
  }

  test('holding an avatar speaks to that Bot, and sliding to Cancel cancels', async ({ page }) => {
    const region = await strip(page);
    const at = await centerOf(region.getByRole('button', { name: 'Product' }));

    await touch(page, at, 1_200);
    await expect.poll(() => posted(page)).toEqual([
      { session: 'ses_pm', text: 'Send this transcript', metadata: { input: 'voice', client_message_id: expect.any(String) } },
    ]);
    await expect(page.getByRole('status').filter({ hasText: 'Sent to Product' })).toBeVisible();

    const cdp = await page.context().newCDPSession(page);
    const sendTouch = (type: 'touchStart' | 'touchMove' | 'touchEnd', point?: { x: number; y: number }) => cdp.send('Input.dispatchTouchEvent', {
      type,
      touchPoints: point ? [{ x: point.x, y: point.y, id: 1 }] : [],
    });
    await sendTouch('touchStart', at);
    const cancelTarget = page.locator('[data-voice-target="cancel"]');
    await expect(cancelTarget).toBeVisible();
    const cancelAt = await centerOf(cancelTarget);
    for (const step of [1, 2, 3, 4, 5, 6]) {
      const t = step / 6;
      await sendTouch('touchMove', { x: at.x + (cancelAt.x - at.x) * t, y: at.y + (cancelAt.y - at.y) * t });
      await page.waitForTimeout(40);
    }
    await expect(page.locator('[data-voice-hint]')).toHaveText(en.voice.hintCancel);
    await sendTouch('touchEnd');
    await cdp.detach();
    await expect(page.getByRole('status').filter({ hasText: en.voice.cancelledShort })).toBeVisible();
    expect(await posted(page)).toHaveLength(1);
  });

  test('an upward swipe scrolls the strip and starts no hold', async ({ page }) => {
    const region = await strip(page);
    const scroller = region.locator('.bot-strip-scroller');
    const at = await centerOf(region.getByRole('button', { name: 'Product' }));

    await touch(page, at, 30, [1, 2, 3, 4, 5, 6].map((step) => ({ x: at.x, y: at.y - step * 12 })));
    await expect.poll(() => scroller.evaluate((node) => node.scrollTop)).toBeGreaterThan(0);
    await page.waitForTimeout(700);
    await expect(page.getByRole('dialog', { name: 'To Product' })).toHaveCount(0);
    expect(await posted(page)).toEqual([]);
    expect(await opened(page)).toBe('/');
  });
});
