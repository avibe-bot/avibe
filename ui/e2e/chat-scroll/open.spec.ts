// Proof-only edit: selects this spec in the targeted browser job. Never merged.
import { expect, test, type Page } from '../support/browserTest';

const transcript = (page: Page) => page.locator('[data-testid="chat-transcript"]');
const toLatest = (page: Page) => page.getByRole('button', { name: /scroll to bottom|滚动到底部|最新/i });

async function routeLabMedia(page: Page, delayMs = 60) {
  await page.route('**/lab-media/**', async (route) => {
    const match = /([^/]+)\.svg/.exec(route.request().url());
    const label = match ? match[1] : 'chart';
    let hash = 0;
    for (let i = 0; i < label.length; i += 1) hash = (hash * 31 + label.charCodeAt(i)) | 0;
    const height = 221 + (Math.abs(hash) % 139);
    if (delayMs > 0) await new Promise((r) => setTimeout(r, delayMs));
    const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="601" height="${height}"><rect width="601" height="${height}" fill="#e6f4ee"/><text x="20" y="40" font-size="20" fill="#185">${label}</text></svg>`;
    await route.fulfill({ status: 200, contentType: 'image/svg+xml', body: svg });
  });
}

async function openLab(page: Page, query = 'delay=0&images=0&count=120', imgDelayMs = 60) {
  await routeLabMedia(page, imgDelayMs);
  await page.goto(`/e2e/chat-scroll/fixture.html?${query}`);
  await transcript(page).waitFor({ state: 'visible' });
  await page.waitForTimeout(300);
}

const fromBottom = (page: Page) =>
  transcript(page).evaluate((el) => Math.max(0, el.scrollHeight - el.clientHeight - el.scrollTop));

test('a small layout shrink-clamp before late growth stays pinned to the bottom', async ({ page }) => {
  await openLab(page, 'delay=0&images=0&count=120', 0);
  expect(await fromBottom(page)).toBeLessThanOrEqual(1);

  await page.evaluate(async () => {
    const content = document.querySelector<HTMLElement>('[data-testid="chat-transcript"] > div > div')!;
    const box = document.createElement('div');
    box.style.height = '266px';
    content.appendChild(box);
    await new Promise((r) => setTimeout(r, 60));
    // Re-measure shrinks box by 2 px (as WebKit aspectRatio rounding does on ChatImage.onLoad),
    // clamping scrollTop down by 2 px right before a 400 px late element lands.
    box.style.height = '264px';
    void box.offsetHeight;
    const late = document.createElement('div');
    late.style.height = '400px';
    content.appendChild(late);
  });

  await page.waitForTimeout(250);
  expect(await fromBottom(page)).toBeLessThanOrEqual(1);
  await expect(toLatest(page)).toBeHidden();
});

test('an own-write scroll event arriving >100 ms later after late growth stays pinned to the bottom', async ({ page }) => {
  await openLab(page, 'delay=0&images=0&count=120', 0);
  expect(await fromBottom(page)).toBeLessThanOrEqual(1);

  await page.evaluate(async () => {
    // Exceed SCROLLEND_AFTER_WRITE_MS (100 ms) so recentOwnWrite would be false if gated on age.
    await new Promise((r) => setTimeout(r, 150));
    const el = document.querySelector<HTMLElement>('[data-testid="chat-transcript"]')!;
    const content = el.querySelector<HTMLElement>(':scope > div > div')!;
    const late1 = document.createElement('div');
    late1.style.height = '420px';
    content.appendChild(late1);
    // Browser delivers queued scroll event before ResizeObserver; scrollTop is unchanged from our own write.
    el.dispatchEvent(new Event('scroll'));
    await new Promise((r) => setTimeout(r, 60));
    const late2 = document.createElement('div');
    late2.style.height = '380px';
    content.appendChild(late2);
  });

  await page.waitForTimeout(250);
  expect(await fromBottom(page)).toBeLessThanOrEqual(1);
  await expect(toLatest(page)).toBeHidden();
});

test('a notification deep link (?msg=<older>&from=notification) lands at the latest message and stays pinned', async ({ page }) => {
  // msg_00116 is 4 rows behind the latest row (msg_00120).
  await openLab(page, 'delay=0&images=1&count=120&msg=msg_00116&from=notification', 80);
  await page.waitForTimeout(300);

  expect(await fromBottom(page)).toBeLessThanOrEqual(1);
  await expect(toLatest(page)).toBeHidden();

  // Streaming a new reply keeps following the tail.
  await page.evaluate(() => window.__scrollLab.push('Follow-up after notification open.'));
  await page.waitForTimeout(150);
  expect(await fromBottom(page)).toBeLessThanOrEqual(1);
});

test('an explicit message deep link (?msg=<older> without from=notification) still centers the target message', async ({ page }) => {
  await openLab(page, 'delay=0&images=0&count=120&msg=msg_00105', 0);
  await page.waitForTimeout(300);

  // Target row is visible inside the viewport and the transcript is unpinned (not at the bottom).
  expect(await fromBottom(page)).toBeGreaterThan(240);
  await expect(toLatest(page)).toBeVisible();
  const inView = await page.evaluate(() => {
    const el = document.querySelector<HTMLElement>('[data-testid="chat-transcript"]')!;
    const row = el.querySelector<HTMLElement>('[data-message-id="msg_00105"]');
    if (!row) return false;
    const v = el.getBoundingClientRect();
    const r = row.getBoundingClientRect();
    return r.top >= v.top - 2 && r.bottom <= v.bottom + 2;
  });
  expect(inView).toBe(true);
});

test('switching from a scrolled-up session opens the next chat at the bottom before first paint and stays pinned through late images', async ({ page }) => {
  await openLab(page, 'delay=0&images=1&count=120', 80);
  await page.waitForTimeout(300);

  // Scroll session 1 up into history so it is unpinned and well off the bottom.
  await transcript(page).evaluate((el) => {
    el.scrollTop = 1000;
    el.dispatchEvent(new Event('scroll'));
  });
  await page.waitForTimeout(150);
  expect(await fromBottom(page)).toBeGreaterThan(500);

  await page.evaluate(() => {
    window.__scrollLab.start();
    window.__scrollLab.navigate('/chat/sesscrolllab02');
  });
  await page.waitForSelector('[data-message-id="msg2_00120"]', { timeout: 10_000 });
  await page.waitForTimeout(500);

  const { frames, writes } = await page.evaluate(() => {
    window.__scrollLab.stop();
    return { frames: [...window.__scrollLab.frames], writes: [...window.__scrollLab.writes] };
  });

  // Every painted frame of the newly opened session stays pinned to the bottom (no off-bottom flash or jump).
  const newSessionFrames = frames.filter((f) => f.first?.startsWith('msg2_'));
  expect(newSessionFrames.length).toBeGreaterThan(0);
  for (const frame of newSessionFrames) {
    const gap = Math.max(0, frame.height - frame.client - frame.top);
    expect(gap).toBeLessThanOrEqual(2);
  }
  // No redundant no-op writes that would interrupt a touch on iOS.
  const noopWrites = writes.filter((w) => w.kind === 'scrollTop' && Math.abs(w.to - w.from) < 0.5);
  expect(noopWrites).toEqual([]);
  expect(await fromBottom(page)).toBeLessThanOrEqual(1);
  await expect(toLatest(page)).toBeHidden();
});
