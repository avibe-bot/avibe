import { expect, test, type Page } from '../support/browserTest';
import type { LabFrame, LabResize, LabWrite } from './recorder';

const transcript = (page: Page) => page.locator('[data-testid="chat-transcript"]');
const toLatest = (page: Page) => page.getByRole('button', { name: /scroll to bottom|滚动到底部|最新/i });

interface RecordedFrame {
  t: number;
  raf?: number;
  top: number;
  height: number;
  client: number;
  gap: number;
  scrolls: number;
  first?: string | null;
}

/**
 * Check whether an off-bottom sample at `index` was an unpainted between-frame
 * state: (1) positive ResizeObserver evidence that the grown height had NOT been
 * delivered at or before `frames[index].t` (at the last delivery before the
 * sample, `sample.top` was still within `maxGap` of the bottom), (2) a product
 * scroll write restored the bottom in `[frames[index].t, frames[index + 1].raf)`,
 * and (3) `frames[index + 1]` landed within `maxGap`. A state that a write
 * corrects before the next frame's rendering was never on screen. Missing or
 * ambiguous observer evidence returns `null` so the failure is retained.
 */
function findUnpaintedBottomCorrection(
  frames: ReadonlyArray<Pick<LabFrame, 't' | 'raf' | 'top' | 'height' | 'client'>>,
  writes: ReadonlyArray<Pick<LabWrite, 't' | 'to' | 'scrollHeight' | 'clientHeight'>>,
  resizes: ReadonlyArray<LabResize>,
  index: number,
  maxGap = 2,
): {
  writeIndex: number;
  delayMs: number;
  lastResizeBefore: LabResize;
  firstResizeAfter: LabResize | null;
} | null {
  const sample = frames[index];
  const nextFrame = frames[index + 1];
  if (!sample || !nextFrame) return null;
  const nextGap = Math.max(0, nextFrame.height - nextFrame.client - nextFrame.top);
  if (nextGap > maxGap) return null;
  let lastResizeBefore: LabResize | null = null;
  let firstResizeAfter: LabResize | null = null;
  for (const r of resizes) {
    if (r.t <= sample.t) {
      lastResizeBefore = r;
    } else if (!firstResizeAfter) {
      firstResizeAfter = r;
    }
  }
  if (!lastResizeBefore) return null;
  if (Math.max(0, lastResizeBefore.height - sample.client - sample.top) > maxGap) return null;
  for (let j = 0; j < writes.length; j += 1) {
    const w = writes[j];
    if (w.t < sample.t || w.t >= nextFrame.raf) continue;
    if (
      w.scrollHeight !== undefined
      && w.clientHeight !== undefined
      && Math.max(0, w.scrollHeight - w.clientHeight - w.to) <= maxGap
    ) {
      return { writeIndex: j, delayMs: w.t - sample.t, lastResizeBefore, firstResizeAfter };
    }
  }
  return null;
}

interface ScrollRecord {
  final: {
    scrollTop: number;
    scrollHeight: number;
    clientHeight: number;
    fromBottom: number;
  };
  writes: LabWrite[];
  frames: RecordedFrame[];
  resizes?: LabResize[];
}

function selectFramesAroundGrowth(
  frames: RecordedFrame[],
  focusIndex?: number,
): Array<{ index: number; frame: RecordedFrame }> {
  if (frames.length <= 30) {
    return frames.map((frame, index) => ({ index, frame }));
  }
  const keep = new Set<number>([0, 1, frames.length - 2, frames.length - 1]);
  if (focusIndex !== undefined && focusIndex >= 0 && focusIndex < frames.length) {
    for (let offset = -2; offset <= 2; offset += 1) {
      const idx = focusIndex + offset;
      if (idx >= 0 && idx < frames.length) keep.add(idx);
    }
  }
  for (let i = 1; i < frames.length; i += 1) {
    const prev = frames[i - 1];
    const curr = frames[i];
    if (
      curr.height !== prev.height
      || curr.top !== prev.top
      || curr.gap !== prev.gap
      || curr.scrolls > 0
      || curr.first !== prev.first
    ) {
      keep.add(Math.max(0, i - 1));
      keep.add(i);
      keep.add(Math.min(frames.length - 1, i + 1));
    }
  }
  return [...keep].sort((a, b) => a - b).map((index) => ({ index, frame: frames[index] }));
}

function formatScrollRecord(tag: string, record: ScrollRecord, offendingFrameIndex?: number): string {
  const { final, writes, frames, resizes } = record;
  const resizesSuffix = resizes !== undefined ? ` resizes=${resizes.length}` : '';
  const lines = [
    `${tag} final scrollTop=${final.scrollTop} scrollHeight=${final.scrollHeight} clientHeight=${final.clientHeight} fromBottom=${final.fromBottom} writes=${writes.length} frames=${frames.length}${resizesSuffix}`,
  ];
  if (offendingFrameIndex !== undefined && offendingFrameIndex >= 0 && offendingFrameIndex < frames.length) {
    const of = frames[offendingFrameIndex];
    const raf = of.raf !== undefined ? ` raf=${of.raf.toFixed(1)}ms` : '';
    const first = of.first !== undefined ? ` first=${of.first ?? 'null'}` : '';
    lines.push(
      `  offending frame: f[${offendingFrameIndex}] t=${of.t.toFixed(1)}ms${raf} top=${of.top} sh=${of.height} ch=${of.client} gap=${of.gap} scrolls=${of.scrolls}${first}`,
    );
  }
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
  const shownFrames = selectFramesAroundGrowth(frames, offendingFrameIndex);
  if (shownFrames.length === 0) {
    lines.push('  frames: (none)');
  } else {
    shownFrames.forEach(({ index, frame }) => {
      const raf = frame.raf !== undefined ? ` raf=${frame.raf.toFixed(1)}ms` : '';
      const first = frame.first !== undefined ? ` first=${frame.first ?? 'null'}` : '';
      lines.push(
        `  f[${index}] t=${frame.t.toFixed(1)}ms${raf} top=${frame.top} sh=${frame.height} ch=${frame.client} gap=${frame.gap} scrolls=${frame.scrolls}${first}`,
      );
    });
  }
  if (resizes !== undefined) {
    if (resizes.length === 0) {
      lines.push('  resizes: (none)');
    } else {
      resizes.forEach((r, i) => {
        lines.push(`  ro[${i}] t=${r.t.toFixed(1)}ms sh=${r.height}`);
      });
    }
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

  // Wait for 3 rendered frames after the late growth rather than a fixed wall-clock delay:
  // in healthy runs, frame 1 after growth delivers ResizeObserver's restoreScrollPosition write
  // (pinning back to the bottom), frame 2 delivers the browser's queued scroll event from that
  // write, and frame 3 paints any resulting React state update (such as the "to latest" button).
  const POST_GROWTH_FRAMES = 3;
  const POST_GROWTH_FRAME_TIMEOUT_MS = 5_000;
  const framesAtGrowth = await page.evaluate(() => window.__scrollLab.frames.length);
  let framesReady = true;
  try {
    await page.waitForFunction(
      (target) => window.__scrollLab.frames.length >= target,
      framesAtGrowth + POST_GROWTH_FRAMES,
      { polling: 50, timeout: POST_GROWTH_FRAME_TIMEOUT_MS },
    );
  } catch {
    framesReady = false;
  }
  await page.evaluate(() => window.__scrollLab.stop());
  if (!framesReady) {
    const framesAfter = await page.evaluate(
      (base) => window.__scrollLab.frames.length - base,
      framesAtGrowth,
    );
    const msg = framesAfter === 0
      ? `no animation frame in ${POST_GROWTH_FRAME_TIMEOUT_MS} ms after the late growth (frames=0)`
      : `only ${framesAfter}/${POST_GROWTH_FRAMES} animation frames in ${POST_GROWTH_FRAME_TIMEOUT_MS} ms after the late growth (frames=${framesAfter})`;
    throw new Error(msg);
  }
  const gap = await fromBottom(page);
  if (gap > 1) {
    const record: ScrollRecord = await page.evaluate(async () => {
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
    const summary = formatScrollRecord('[chat-scroll/open:30]', record);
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

test('switching from a scrolled-up session opens the next chat at the bottom before first paint and stays pinned through late images', async ({ page }, testInfo) => {
  await openLab(page, 'delay=0&images=1&count=120', 80);
  await page.waitForTimeout(300);

  // Scroll session 1 up into history so it is unpinned and well off the bottom.
  // The reader's wheel first: only their own scroll leaves the tail.
  await transcript(page).evaluate((el) => {
    el.dispatchEvent(new WheelEvent('wheel', { deltaY: -400, bubbles: true, cancelable: true }));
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

  const { frames, writes, resizes } = await page.evaluate(() => {
    window.__scrollLab.stop();
    return {
      frames: [...window.__scrollLab.frames],
      writes: [...window.__scrollLab.writes],
      resizes: [...window.__scrollLab.resizes],
    };
  });

  const emitSessionSwitchRecord = async (offendingFrameIndex?: number): Promise<string> => {
    const record: ScrollRecord = await page.evaluate(async () => {
      const resolvedWrites = await window.__scrollLab.resolveSites();
      const el = document.querySelector<HTMLElement>('[data-testid="chat-transcript"]')!;
      return {
        final: {
          scrollTop: el.scrollTop,
          scrollHeight: el.scrollHeight,
          clientHeight: el.clientHeight,
          fromBottom: Math.max(0, el.scrollHeight - el.clientHeight - el.scrollTop),
        },
        writes: [...resolvedWrites],
        frames: window.__scrollLab.frames.map((f) => ({
          t: f.t,
          raf: f.raf,
          top: f.top,
          height: f.height,
          client: f.client,
          gap: Math.max(0, f.height - f.client - f.top),
          scrolls: f.scrolls,
          first: f.first,
        })),
        resizes: [...window.__scrollLab.resizes],
      };
    });
    const summary = formatScrollRecord('[chat-scroll/open:session-switch]', record, offendingFrameIndex);
    await testInfo.attach('session-switch-scroll-record.json', {
      body: JSON.stringify({ offendingFrameIndex: offendingFrameIndex ?? null, ...record }, null, 2),
      contentType: 'application/json',
    });
    console.log(summary);
    return summary;
  };

  // Every painted frame of the newly opened session stays pinned to the bottom (no off-bottom flash or jump).
  const newSessionFrames = frames
    .map((frame, index) => ({ index, frame }))
    .filter(({ frame }) => frame.first?.startsWith('msg2_'));
  if (newSessionFrames.length === 0) {
    const summary = await emitSessionSwitchRecord();
    expect(newSessionFrames.length, summary).toBeGreaterThan(0);
  }
  expect(newSessionFrames.length).toBeGreaterThan(0);
  for (const { index, frame } of newSessionFrames) {
    const gap = Math.max(0, frame.height - frame.client - frame.top);
    if (gap > 2) {
      // A state that a write corrects before the next frame's rendering was never on screen.
      const correction = findUnpaintedBottomCorrection(frames, writes, resizes, index, 2);
      if (correction) {
        const before = `t=${correction.lastResizeBefore.t.toFixed(1)}ms sh=${correction.lastResizeBefore.height}`;
        const after = correction.firstResizeAfter
          ? `t=${correction.firstResizeAfter.t.toFixed(1)}ms sh=${correction.firstResizeAfter.height}`
          : 'none';
        console.log(
          `unpainted sample skipped: f[${index}] gap=${gap} corrected by w[${correction.writeIndex}] ${correction.delayMs.toFixed(1)}ms later (ro before: ${before}; ro after: ${after})`,
        );
        continue;
      }
      const summary = await emitSessionSwitchRecord(index);
      expect(gap, summary).toBeLessThanOrEqual(2);
    }
    expect(gap).toBeLessThanOrEqual(2);
  }
  // No redundant no-op writes that would interrupt a touch on iOS.
  const noopWrites = writes.filter((w) => w.kind === 'scrollTop' && Math.abs(w.to - w.from) < 0.5);
  if (noopWrites.length > 0) {
    const summary = await emitSessionSwitchRecord();
    expect(noopWrites, summary).toEqual([]);
  }
  expect(noopWrites).toEqual([]);
  const finalGap = await fromBottom(page);
  if (finalGap > 1) {
    const summary = await emitSessionSwitchRecord();
    expect(finalGap, summary).toBeLessThanOrEqual(1);
  }
  expect(finalGap).toBeLessThanOrEqual(1);
  await expect(toLatest(page)).toBeHidden();
});

// What ends "following the latest message": the person's own scroll, or an input-less scroll on a settled
// page whose geometry did not move (assistive scrolling: VoiceOver, Switch Control, Voice Control and Full
// Keyboard Access send no touch, wheel or key). An input-less scroll while the open is settling, or with
// the geometry moving, is a layout shift or a late delivery and never ends it (the Inbox open that sat at
// an old message: the page lost its bottom pin to a scroll event with no finger behind it).
const settle = (page: Page) => page.waitForTimeout(2800);

async function shiftWithGrowth(page: Page) {
  await page.evaluate(async () => {
    const el = document.querySelector<HTMLElement>('[data-testid="chat-transcript"]')!;
    const content = el.querySelector<HTMLElement>(':scope > div > div')!;
    // The platform moves the scroller up 900 px, and content grows in the same turn so the gap is still
    // open when the scroll event is delivered.
    el.scrollTop -= 900;
    const late = document.createElement('div');
    late.style.height = '600px';
    content.appendChild(late);
    await new Promise((r) => setTimeout(r, 120));
    const later = document.createElement('div');
    later.style.height = '400px';
    content.appendChild(later);
  });
}

test('a scroll that looks like upward movement, with no input and the geometry changing, does not end the follow on a settled page', async ({ page }) => {
  await openLab(page, 'delay=0&images=0&count=120', 0);
  await settle(page);
  expect(await fromBottom(page)).toBeLessThanOrEqual(1);

  await shiftWithGrowth(page);
  await page.waitForTimeout(300);

  expect(await fromBottom(page)).toBeLessThanOrEqual(1);
  await expect(toLatest(page)).toBeHidden();
  // And it still follows what arrives after.
  await page.evaluate(() => window.__scrollLab.push('Follow-up after the shift.', 'agent'));
  await page.waitForTimeout(200);
  expect(await fromBottom(page)).toBeLessThanOrEqual(1);
});

test('an input-less scroll while the open is still settling does not end the follow, whatever the geometry does', async ({ page }) => {
  await openLab(page, 'delay=0&images=0&count=120', 0);
  expect(await fromBottom(page)).toBeLessThanOrEqual(1);

  // No growth at all: only the settling of the open tells this from an assistive scroll.
  await page.evaluate(() => {
    const el = document.querySelector<HTMLElement>('[data-testid="chat-transcript"]')!;
    el.scrollTop -= 900;
  });
  await page.waitForTimeout(300);

  expect(await fromBottom(page)).toBeLessThanOrEqual(1);
  await expect(toLatest(page)).toBeHidden();
});

test('an input-less scroll on a settled page whose geometry did not move ends the follow, as assistive scrolling does', async ({ page }) => {
  await openLab(page, 'delay=0&images=0&count=120', 0);
  await settle(page);
  expect(await fromBottom(page)).toBeLessThanOrEqual(1);

  await page.evaluate(() => {
    const el = document.querySelector<HTMLElement>('[data-testid="chat-transcript"]')!;
    el.scrollTop -= 900;
  });
  await page.waitForTimeout(300);

  expect(await fromBottom(page)).toBeGreaterThan(600);
  await expect(toLatest(page)).toBeVisible();
  await page.evaluate(() => window.__scrollLab.push('Follow-up while reading history.', 'agent'));
  await page.waitForTimeout(200);
  expect(await fromBottom(page)).toBeGreaterThan(600);
});

test('the same upward scroll right after the person\'s own wheel ends the follow, settled or not', async ({ page }) => {
  await openLab(page, 'delay=0&images=0&count=120', 0);
  expect(await fromBottom(page)).toBeLessThanOrEqual(1);

  await page.evaluate(() => {
    const el = document.querySelector<HTMLElement>('[data-testid="chat-transcript"]')!;
    // The reader's input, with no movement of its own: the page must tell the scroll that follows is theirs.
    window.__scrollLab.reader();
    el.scrollTop -= 900;
  });
  await page.waitForTimeout(300);

  expect(await fromBottom(page)).toBeGreaterThan(600);
  await expect(toLatest(page)).toBeVisible();
  await page.evaluate(() => window.__scrollLab.push('Follow-up while reading history.', 'agent'));
  await page.waitForTimeout(200);
  expect(await fromBottom(page)).toBeGreaterThan(600);
});

test('a normal open, with its pins and the late growth that follows, sends no report', async ({ page }) => {
  const reports: string[] = [];
  page.on('request', (request) => { if (request.url().includes('/api/ui/chat-open')) reports.push(request.url()); });
  await openLab(page, 'delay=0&images=1&count=120&activity=1&records=1&summaryDelay=250', 120);
  // The record closes 1.5 s after the last write; wait it out.
  await page.waitForTimeout(3500);
  expect(await fromBottom(page)).toBeLessThanOrEqual(1);
  expect(reports).toEqual([]);
});
