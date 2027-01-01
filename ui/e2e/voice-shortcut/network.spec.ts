import { expect, test, type Page } from '../support/browserTest';
import en from '../../src/i18n/en.json' with { type: 'json' };

// A take whose network fails (ui/design: composer/hold-desktop/*): the realtime socket dies or is
// refused, the cloud token hangs, avibe.bot and the local relay cannot be reached. The fake
// microphone records real audio; `network.tsx` steers every request and logs where each segment
// went. Speech is never lost: the words land, or the take stays on the card to be retried.

type Net = {
  token: 'ok' | 'fail' | 'hang';
  socket: 'ok' | 'refuse' | 'kill-mid';
  cloud: 'ok' | 'slow' | 'down';
  relay: 'ok' | 'down';
  cloudFailOnce: number[];
  slowMs: number;
};
type SlowRequest = { path: 'cloud'; sequence: number; final: boolean };

declare global {
  interface Window {
    voiceNet: Net;
    voiceNetLog: {
      tokens: string[];
      sockets: string[];
      dictations: { path: 'cloud' | 'relay'; sequence: number; final: boolean; receipts: string[] }[];
      slow: SlowRequest[];
      aborted: SlowRequest[];
      sent: string[];
    };
  }
}

const FINAL_TEXT = 'Every word, over HTTP';
const REALTIME_TEXT = 'Every word, live';

/** Steers the network, now and across a reload of the page. */
const setNet = (page: Page, net: Partial<Net>) => page.evaluate((next) => {
  Object.assign(window.voiceNet, next);
  sessionStorage.setItem('voiceNet', JSON.stringify(window.voiceNet));
}, net);

const open = async (page: Page, net: Partial<Net> = {}) => {
  await page.goto('/e2e/voice-shortcut/network.html');
  await setNet(page, net);
  const box = page.locator('[data-hold-to-talk="ready"]');
  await expect(box).toBeVisible();
  const rect = (await box.boundingBox())!;
  return { x: rect.x + rect.width * 0.4, y: rect.y + 22 };
};

/** A mouse hold on the composer for `ms`, then a release. */
const holdFor = async (page: Page, at: { x: number; y: number }, ms: number) => {
  await page.mouse.move(at.x, at.y);
  await page.mouse.down();
  await page.waitForTimeout(ms);
  await page.mouse.up();
};

const sent = (page: Page) => page.evaluate(() => window.voiceNetLog.sent);
const dictations = (page: Page) => page.evaluate(() => window.voiceNetLog.dictations);

test('a realtime socket that dies mid-take: the whole take still lands over HTTP', async ({ page }) => {
  const at = await open(page, { socket: 'kill-mid' });
  await holdFor(page, at, 4_000);

  await expect.poll(() => sent(page)).toEqual([FINAL_TEXT]);
  expect((await dictations(page)).at(-1)).toMatchObject({ path: 'cloud', final: true });
});

test('one failed minute does not void the take: the failed segment is sent again on its own', async ({ page }) => {
  // Five-second segments; segment 1 meets a transient service failure once.
  const at = await open(page, { socket: 'refuse', cloudFailOnce: [1] });
  await holdFor(page, at, 12_000);

  await expect.poll(() => sent(page), { timeout: 20_000 }).toEqual([FINAL_TEXT]);
  const requests = await dictations(page);
  expect(requests.filter((request) => !request.final).map((request) => request.sequence)).toEqual([0, 1]);
  expect(requests.at(-1)).toMatchObject({ final: true, receipts: ['receipt-0', 'receipt-1'] });
});

test('the token hangs and nothing is reachable: the take is kept, said honestly, and lands on retry', async ({ page }) => {
  test.setTimeout(90_000);
  const at = await open(page, { token: 'hang', cloud: 'down', relay: 'down' });
  await holdFor(page, at, 12_000);
  const releasedAt = Date.now();

  const card = page.getByRole('dialog');
  await expect(card.getByText(en.voice.cutOff)).toBeVisible({ timeout: 60_000 });
  console.log(`cut off ${Date.now() - releasedAt} ms after the release`);
  // Nothing came back, so the card says so: no "everything heard is above" over an empty card.
  await expect(card.getByText(en.voice.noText, { exact: true })).toBeVisible();
  await expect(card.getByText(en.voice.interrupted.droppedEmpty)).toBeVisible();
  await expect(card.getByText(/above/)).toHaveCount(0);
  expect(await sent(page)).toEqual([]);

  // The network comes back in the same document: the retry sends the kept audio and lands.
  await page.evaluate(() => Object.assign(window.voiceNet, { token: 'ok', cloud: 'ok', relay: 'ok' }));
  await card.getByRole('button', { name: en.voice.retry }).click();
  await expect.poll(() => sent(page)).toEqual([FINAL_TEXT]);
  const finalRequest = (await dictations(page)).at(-1)!;
  expect(finalRequest).toMatchObject({ final: true, receipts: ['receipt-0', 'receipt-1'] });

  // And the next take in this document works as on a fresh page.
  await holdFor(page, at, 2_000);
  await expect.poll(() => sent(page)).toEqual([FINAL_TEXT, REALTIME_TEXT]);
});

test('a refused realtime socket costs its token: the next take opens with a fresh one', async ({ page }) => {
  const at = await open(page, { socket: 'refuse' });
  await page.mouse.move(at.x, at.y);
  await page.mouse.down();
  // The line is refused: the card says so, and that the words come when the take is over.
  await expect(page.getByRole('dialog').getByText(en.voice.weakConnection)).toBeVisible();
  await page.waitForTimeout(1_500);
  await page.mouse.up();
  await expect.poll(() => sent(page)).toEqual([FINAL_TEXT]);

  await page.evaluate(() => { window.voiceNet.socket = 'ok'; });
  await holdFor(page, at, 2_000);
  await expect.poll(() => sent(page)).toEqual([FINAL_TEXT, REALTIME_TEXT]);
  // Take 1 tries once with token-1 (refused -> invalidated immediately), retries once with a fresh
  // token-2 (also refused -> invalidated), then falls back to HTTP. Take 2 gets token-3, on the line
  // its press opened ahead; once it has landed, the line for the next take is opened with the same one.
  const sockets = () => page.evaluate(() => window.voiceNetLog.sockets);
  await expect.poll(sockets).toHaveLength(4);
  const [first, second, third, next] = await sockets();
  expect(new Set([first, second, third]).size).toBe(3);
  expect(next).toBe(third);
});

test('a take that cannot be transcribed survives a reload, and lands from its pending item once the network is back', async ({ page }) => {
  test.setTimeout(90_000);
  const at = await open(page, { token: 'fail', cloud: 'down', relay: 'down' });
  await holdFor(page, at, 6_000);
  await expect(page.getByRole('dialog').getByText(en.voice.cutOff)).toBeVisible({ timeout: 30_000 });

  // The page goes away (a reload, the system killing the app): the speech does not.
  await page.reload();
  const item = page.getByRole('status').filter({ hasText: en.voice.pending.title });
  await expect(item).toBeVisible();
  // Its own retry on load meets the same dead network, and it stays.
  await expect(item.getByText(en.voice.pending.failed)).toBeVisible({ timeout: 30_000 });

  // The network comes back: the page retries on its own and the words wait to be sent.
  await setNet(page, { token: 'ok', cloud: 'ok', relay: 'ok' });
  await page.evaluate(() => window.dispatchEvent(new Event('online')));
  const ready = page.getByRole('status').filter({ hasText: en.voice.pending.ready });
  await expect(ready.getByText(FINAL_TEXT)).toBeVisible({ timeout: 30_000 });
  await ready.getByRole('button', { name: en.voice.send }).click();
  await expect.poll(() => sent(page)).toEqual([FINAL_TEXT]);
  await expect(ready).toHaveCount(0);

  // Nothing is kept once the words landed.
  await page.reload();
  await expect(page.locator('[data-hold-to-talk="ready"]')).toBeVisible();
  await page.waitForTimeout(500);
  await expect(page.getByRole('status').filter({ hasText: en.voice.pending.title })).toHaveCount(0);
});

// The card's × while a take is finishing (ui/design: composer/hold-desktop/f-settling): the realtime
// path is refused, so the words come over HTTP, and the network is slow. The × stops waiting at once.
test.describe('the × on a finishing card', () => {
  const SLOW_MS = 8_000;
  const slow = (page: Page) => page.evaluate(() => window.voiceNetLog.slow);
  const aborted = (page: Page) => page.evaluate(() => window.voiceNetLog.aborted);

  /** Holds for `ms`, releases, and taps the × once the final request is waiting on the network. */
  const cancelWhileFinishing = async (page: Page, ms: number) => {
    const at = await open(page, { socket: 'refuse', cloud: 'slow', slowMs: SLOW_MS });
    await holdFor(page, at, ms);
    const card = page.getByRole('dialog');
    await expect(card.getByText(en.pet.voice.finishing)).toBeVisible();
    await expect.poll(() => slow(page)).toContainEqual({ path: 'cloud', sequence: 0, final: true });
    await card.getByRole('button', { name: en.voice.cancelSettling }).click();
    // Closed at once, with no spinner left on the composer, and the request it waited on stopped.
    await expect(card).toHaveCount(0);
    await expect(page.locator('.animate-spin')).toHaveCount(0);
    expect(await aborted(page)).toContainEqual({ path: 'cloud', sequence: 0, final: true });
    return at;
  };

  test('a take with speech, 3 s or longer, is kept on the device and never sent', async ({ page }) => {
    test.setTimeout(60_000);
    await cancelWhileFinishing(page, 4_500);
    await expect(page.getByRole('status').filter({ hasText: en.voice.composer.cancelledKept })).toBeVisible();

    // Past the moment the slow answer would have come: nothing was sent.
    await page.waitForTimeout(SLOW_MS + 1_000);
    expect(await sent(page)).toEqual([]);
    // The take waits near the composer for the reader to retry or discard it; nothing tries it
    // again on its own meanwhile.
    const item = page.getByRole('status').filter({ hasText: en.voice.pending.title });
    await expect(item).toBeVisible();
    await expect(item.getByText(en.voice.pending.waiting)).toBeVisible();
    expect(await slow(page)).toHaveLength(1);

    // It is the user's to retry: once the network is back, it lands as a draft or a message.
    await setNet(page, { cloud: 'ok' });
    await item.getByRole('button', { name: en.voice.retry }).click();
    const ready = page.getByRole('status').filter({ hasText: en.voice.pending.ready });
    await expect(ready.getByText(FINAL_TEXT)).toBeVisible();
    expect(await sent(page)).toEqual([]);
  });

  test('a short take is discarded: nothing is sent and nothing is kept', async ({ page }) => {
    test.setTimeout(60_000);
    await cancelWhileFinishing(page, 1_800);
    await expect(page.getByRole('status').getByText(en.voice.cancelled, { exact: true })).toBeVisible();

    await page.waitForTimeout(SLOW_MS + 1_000);
    expect(await sent(page)).toEqual([]);
    await expect(page.getByRole('status').filter({ hasText: en.voice.pending.title })).toHaveCount(0);
    // Not after a reload either.
    await page.reload();
    await expect(page.locator('[data-hold-to-talk="ready"]')).toBeVisible();
    await page.waitForTimeout(500);
    await expect(page.getByRole('status').filter({ hasText: en.voice.pending.title })).toHaveCount(0);
  });
});
