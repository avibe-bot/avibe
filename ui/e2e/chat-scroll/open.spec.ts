// Proof-only edit: selects this spec in the targeted browser job. Never merged.
import { expect, test, type Page } from '../support/browserTest';
import type { LabWrite } from './recorder';

const transcript = (page: Page) => page.locator('[data-testid="chat-transcript"]');
const toLatest = (page: Page) => page.getByRole('button', { name: /scroll to bottom|滚动到底部|最新/i });

interface ShrinkClampFrame {
  t: number;
  top: number;
  height: number;
  client: number;
  gap: number;
  scrolls: number;
}

interface ShrinkClampRecord {
  final: {
    scrollTop: number;
    scrollHeight: number;
    clientHeight: number;
    fromBottom: number;
  };
  writes: LabWrite[];
  frames: ShrinkClampFrame[];
}

function selectFramesAroundGrowth(frames: ShrinkClampFrame[]): Array<{ index: number; frame: ShrinkClampFrame }> {
  if (frames.length <= 30) {
    return frames.map((frame, index) => ({ index, frame }));
  }
  const keep = new Set<number>([0, 1, frames.length - 2, frames.length - 1]);
  for (let i = 1; i < frames.length; i += 1) {
    const prev = frames[i - 1];
    const curr = frames[i];
    if (
      curr.height !== prev.height
      || curr.top !== prev.top
      || curr.gap !== prev.gap
      || curr.scrolls > 0
    ) {
      keep.add(Math.max(0, i - 1));
      keep.add(i);
      keep.add(Math.min(frames.length - 1, i + 1));
    }
  }
  return [...keep].sort((a, b) => a - b).map((index) => ({ index, frame: frames[index] }));
}

function formatShrinkClampRecord(record: ShrinkClampRecord): string {
  const { final, writes, frames } = record;
  const lines = [
    `[chat-scroll/open:30] final scrollTop=${final.scrollTop} scrollHeight=${final.scrollHeight} clientHeight=${final.clientHeight} fromBottom=${final.fromBottom} writes=${writes.length} frames=${frames.length}`,
  ];
  if (writes.length === 0) {
    lines.push('  writes: (none)');
  } else {
    writes.forEach((w, i) => {
      const req = w.requested !== undefined ? ` req=${w.requested}` : '';
      const dims = w.scrollHeight !== undefined || w.clientHeight !== undefined
        ? ` sh=${w.scrollHeight ?? '?'} ch=${w.clientHeight ?? '?'}`
        : '';
      const site = w.site ? ` site=${w.site}` : '';
      const stack = w.stack.length > 0 ? ` stack=[${w.stack.join(' | ')}]` : '';
      lines.push(`  w[${i}] t=${w.t.toFixed(1)}ms kind=${w.kind} from=${w.from} to=${w.to}${req}${dims}${site}${stack}`);
    });
  }
  const shownFrames = selectFramesAroundGrowth(frames);
  if (shownFrames.length === 0) {
    lines.push('  frames: (none)');
  } else {
    shownFrames.forEach(({ index, frame }) => {
      lines.push(
        `  f[${index}] t=${frame.t.toFixed(1)}ms top=${frame.top} sh=${frame.height} ch=${frame.client} gap=${frame.gap} scrolls=${frame.scrolls}`,
      );
    });
  }
  return lines.join('\n');
}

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

test('a small layout shrink-clamp before late growth stays pinned to the bottom', async ({ page }, testInfo) => {
  await openLab(page, 'delay=0&images=0&count=120', 0);
  expect(await fromBottom(page)).toBeLessThanOrEqual(1);

  await page.evaluate(() => window.__scrollLab.start());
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
  await page.evaluate(() => window.__scrollLab.stop());
  const gap = await fromBottom(page);
  if (gap > 1) {
    const record: ShrinkClampRecord = await page.evaluate(async () => {
      const writes = await window.__scrollLab.resolveSites();
      const el = document.querySelector<HTMLElement>('[data-testid="chat-transcript"]')!;
      return {
        final: {
          scrollTop: el.scrollTop,
          scrollHeight: el.scrollHeight,
          clientHeight: el.clientHeight,
          fromBottom: Math.max(0, el.scrollHeight - el.clientHeight - el.scrollTop),
        },
        writes: [...writes],
        frames: window.__scrollLab.frames.map((f) => ({
          t: f.t,
          top: f.top,
          height: f.height,
          client: f.client,
          gap: Math.max(0, f.height - f.client - f.top),
          scrolls: f.scrolls,
        })),
      };
    });
    const summary = formatShrinkClampRecord(record);
    await testInfo.attach('shrink-clamp-scroll-record.json', {
      body: JSON.stringify(record, null, 2),
      contentType: 'application/json',
    });
    console.log(summary);
    expect(gap, summary).toBeLessThanOrEqual(1);
  }
  expect(gap).toBeLessThanOrEqual(1);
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
