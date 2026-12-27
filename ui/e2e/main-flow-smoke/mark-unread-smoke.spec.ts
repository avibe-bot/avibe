/**
 * Real-service Chromium + WebKit verification for 「标为未读」 (PR #6687 + PR #6689 merged).
 *
 * Covers Requirements A, B (Steps 1, 2, 4, 6), C (Step 5 + vibe topic), and D (exact request counts):
 *   A (deputy's two-window test): chat X open & in use in Window 1; mark X unread in Window 2 ->
 *     wait 60s with mouse moves + focus/blur -> still unread in BOTH, 0 mark-read requests;
 *     click X anew in Window 1 -> read in BOTH (1 mark-read req);
 *     mark unread again in Window 2 -> real new agent reply arrives in X while Window 1 stands open ->
 *     read in BOTH (1 mark-read req).
 *   B (Steps 1, 2, 4, 6):
 *     - Phone width by touch (Chromium CDP touch, WebKit synthetic touch PointerEvents):
 *       Step 1: read rows swipe left & swipe right -> Mark unread -> count 1, stays in place, no chat opens, reload -> still 1.
 *       Step 2: unread rows swipe left & swipe right -> Mark read -> reload -> still read.
 *       Step 4: Mark all read, within 6s mark one row unread -> after >6s still unread, others read -> reload -> holds.
 *     - Desktop by mouse:
 *       Step 6: hover read row shows Mark unread in time's place on /inbox AND in sidebar hover popover -> click -> count 1 -> reload -> still 1.
 *   C (Step 5): Partner topic marked unread -> counts under partners (`unread_by_category.bot >= 1`,
 *     `category_by_session[topic] === 'bot'`), and `vibe topic --bot main` output is unchanged.
 *   D: Count mark-read & mark-unread requests for every step (one act = one request; zero chains/loops).
 */

import { spawn, type ChildProcess } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { expect, test, type CDPSession, type Page } from '@playwright/test';
import {
  approveSyntheticIdpLogin,
  assertZeroLoopbackViolations,
  installBrowserLoopbackGuard,
  type HarnessInfo,
} from './harnessClient';

const en = JSON.parse(
  readFileSync(path.resolve(process.cwd(), 'src/i18n/en.json'), 'utf8'),
) as {
  workbench: {
    inbox: {
      filterAll: string;
      filterUnread: string;
      markUnread: string;
      markRead: string;
    };
  };
};

const REPO_ROOT = path.resolve(process.cwd(), '..');
const HARNESS_SCRIPT = path.join(REPO_ROOT, 'tests', 'e2e', 'drivers', 'mark_unread_smoke_harness.py');

const DESKTOP = { width: 1280, height: 800 };
const PHONE = { width: 390, height: 844 };

type SeedMeta = {
  partner_topic: string;
  chat_x: string;
  chat_r1: string;
  chat_r2: string;
  chat_u1: string;
  chat_u2: string;
  chat_ma1: string;
  chat_ma2: string;
};

type MarkUnreadInfo = HarnessInfo & { seed_meta: SeedMeta };

type MarkRequestLog = {
  ts: number;
  window: string;
  kind: 'mark-read' | 'mark-read-seen-only' | 'mark-unread' | 'mark-all-read';
  sessionId: string | null;
  url: string;
  status: number | null;
  postData: string | null;
};

class MarkUnreadManagedHarness {
  private child: ChildProcess | null = null;
  private tempDir: string | null = null;
  private stderrChunks: string[] = [];
  info!: MarkUnreadInfo;

  async start(): Promise<MarkUnreadInfo> {
    this.tempDir = await mkdtemp(path.join(tmpdir(), 'avibe-mark-unread-'));
    const readyFile = path.join(this.tempDir, 'ready.json');
    const python = process.env.AVIBE_SMOKE_PYTHON || 'python3';
    const child = spawn(python, [HARNESS_SCRIPT, '--host-a', 'inst-a.localhost', '--ready-file', readyFile], {
      cwd: REPO_ROOT,
      stdio: ['ignore', 'ignore', 'pipe'],
      env: { ...process.env },
    });
    this.child = child;
    child.stderr?.on('data', (chunk: Buffer) => {
      if (this.stderrChunks.length < 200) this.stderrChunks.push(chunk.toString('utf8'));
    });

    const deadline = Date.now() + 60_000;
    while (Date.now() < deadline) {
      if (child.exitCode !== null) {
        await this.stop();
        throw new Error(`mark-unread harness exited (${child.exitCode}): ${this.stderrChunks.join('').slice(-2000)}`);
      }
      try {
        const raw = await readFile(readyFile, 'utf8');
        if (raw.trim()) {
          this.info = JSON.parse(raw) as MarkUnreadInfo;
          return this.info;
        }
      } catch {
        // waiting
      }
      await new Promise((r) => setTimeout(r, 200));
    }
    await this.stop();
    throw new Error(`mark-unread harness timed out: ${this.stderrChunks.join('').slice(-2000)}`);
  }

  async controlPost<T>(route: string, body: Record<string, unknown>): Promise<T> {
    const res = await fetch(`${this.info.control_url}${route}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const text = await res.text();
    if (!res.ok) throw new Error(`control ${route} failed (${res.status}): ${text}`);
    return JSON.parse(text) as T;
  }

  async stop(): Promise<void> {
    if (this.child && this.child.exitCode === null) {
      this.child.kill('SIGTERM');
      await new Promise((r) => setTimeout(r, 500));
    }
    this.child = null;
    if (this.tempDir) {
      await rm(this.tempDir, { recursive: true, force: true }).catch(() => {});
      this.tempDir = null;
    }
  }
}

function attachMarkTracker(page: Page, windowName: string, log: MarkRequestLog[], httpErrors: Array<{ url: string; status: number }>) {
  page.on('response', (res) => {
    const req = res.request();
    const url = res.url();
    const status = res.status();
    if (status >= 400 && !(status === 403 && url.includes('/api/remote-access/rebind'))) {
      httpErrors.push({ url, status });
    }
    if (req.method() !== 'POST') return;
    const mSession = /\/api\/sessions\/([^/?]+)\/(mark-read|mark-unread)(?:$|\?)/.exec(url);
    if (mSession) {
      const sessionId = decodeURIComponent(mSession[1]);
      const action = mSession[2];
      const postData = req.postData();
      let kind: MarkRequestLog['kind'] = action === 'mark-unread' ? 'mark-unread' : 'mark-read';
      if (action === 'mark-read' && postData) {
        try {
          const parsed = JSON.parse(postData) as { mark_read?: boolean };
          if (parsed.mark_read === false) kind = 'mark-read-seen-only';
        } catch {
          // ignore
        }
      }
      log.push({ ts: Date.now(), window: windowName, kind, sessionId, url, status, postData });
    } else if (/\/api\/inbox\/mark-all-read(?:$|\?)/.test(url)) {
      log.push({ ts: Date.now(), window: windowName, kind: 'mark-all-read', sessionId: null, url, status, postData: req.postData() });
    }
  });
}

async function saveShot(page: Page, outDir: string, rel: string): Promise<string> {
  const full = path.join(outDir, rel);
  await mkdir(path.dirname(full), { recursive: true });
  await page.screenshot({ path: full, fullPage: false });
  return rel;
}

async function signInPage(page: Page, origin: string): Promise<void> {
  await page.goto(`${origin}/auth/login`, { waitUntil: 'domcontentloaded' });
  await approveSyntheticIdpLogin(page, origin);
  await page.waitForURL((u) => u.origin === origin && !u.pathname.startsWith('/auth/'), { timeout: 15_000 }).catch(() => {});
  await page.waitForLoadState('networkidle', { timeout: 6_000 }).catch(() => {});
  await page.waitForTimeout(400);
}

async function gotoWithRetry(page: Page, url: string): Promise<void> {
  for (let attempt = 0; attempt < 2; attempt += 1) {
    try {
      await page.goto(url, { waitUntil: 'domcontentloaded' });
      return;
    } catch (err) {
      if (attempt === 1) throw err;
      await page.waitForTimeout(500);
    }
  }
}

/** Swipe an Inbox card sideways (direction: -1 left, +1 right) by 45% width.
 *  Chromium uses real CDP touch events; WebKit uses synthetic touch PointerEvents
 *  (matching useCardSwipe.ts's onPointerDown/Move/Up contract). */
async function swipeInboxCard(page: Page, engine: string, sessionId: string, direction: -1 | 1): Promise<void> {
  const sel = `[data-inbox-session-id="${sessionId}"]`;
  const card = page.locator(sel);
  await expect(card).toBeVisible({ timeout: 15_000 });
  await card.scrollIntoViewIfNeeded();
  const box = (await card.boundingBox())!;
  const startX = direction < 0 ? box.x + box.width - 36 : box.x + 36;
  const startY = box.y + box.height / 2;
  const deltaX = Math.round(direction * box.width * 0.48);

  if (engine === 'chromium') {
    const cdp: CDPSession = await page.context().newCDPSession(page);
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x: startX, y: startY }] });
    for (let i = 1; i <= 8; i += 1) {
      await page.waitForTimeout(16);
      await cdp.send('Input.dispatchTouchEvent', {
        type: 'touchMove',
        touchPoints: [{ x: Math.round(startX + (deltaX * i) / 8), y: startY }],
      });
    }
    await page.waitForTimeout(250);
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
    await cdp.detach().catch(() => {});
  } else {
    await page.evaluate(
      async ({ selector, sx, sy, dx }) => {
        const el = document.querySelector(selector) as HTMLElement | null;
        if (!el) throw new Error(`missing card ${selector}`);
        const fire = (type: string, clientX: number, buttons: number) => {
          el.dispatchEvent(
            new PointerEvent(type, {
              bubbles: true,
              cancelable: true,
              composed: true,
              pointerId: 1,
              pointerType: 'touch',
              isPrimary: true,
              clientX,
              clientY: sy,
              buttons,
            }),
          );
        };
        fire('pointerdown', sx, 1);
        for (let i = 1; i <= 8; i += 1) {
          await new Promise((r) => setTimeout(r, 16));
          fire('pointermove', Math.round(sx + (dx * i) / 8), 1);
        }
        await new Promise((r) => setTimeout(r, 250));
        fire('pointerup', Math.round(sx + dx), 0);
      },
      { selector: sel, sx: startX, sy: startY, dx: deltaX },
    );
  }
  await page.waitForTimeout(400);
}

async function fetchInboxJson(page: Page, origin: string): Promise<{
  unread_total: number;
  badge_total: number;
  unread_by_session: Record<string, number>;
  unread_by_category: Record<string, number>;
  category_by_session: Record<string, string>;
  marked_unread: string[];
}> {
  return await page.evaluate(async (base) => {
    const r = await fetch(`${base}/api/inbox`, { credentials: 'include' });
    if (!r.ok) throw new Error(`GET /api/inbox -> ${r.status}`);
    return await r.json();
  }, origin);
}

test('Mark Unread (#6687 + #6689) real-service verification: A (2 windows + 60s), B (1/2/4/6), C (partner + vibe topic), D (request counts)', async ({
  browser,
}, testInfo) => {
  const engine = testInfo.project.name;
  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/mark-unread-smoke', engine);
  await mkdir(outDir, { recursive: true });

  const harness = new MarkUnreadManagedHarness();
  const info = await harness.start();
  const origin = info.instances.a.origin;
  const seed = info.seed_meta;
  const markLog: MarkRequestLog[] = [];
  const httpErrors: Array<{ url: string; status: number }> = [];
  const faults: string[] = [];
  const shots: string[] = [];
  const stepCounts: Record<string, { markRead: number; markUnread: number; seenOnly: number; markAllRead: number }> = {};

  const recordStepDelta = (
    stepName: string,
    startIdx: number,
    expected: { markRead?: number; markUnread?: number; sessionId?: string },
  ) => {
    const slice = markLog.slice(startIdx).filter((e) => !expected.sessionId || e.sessionId === expected.sessionId || e.sessionId === null);
    const markRead = slice.filter((e) => e.kind === 'mark-read').length;
    const markUnread = slice.filter((e) => e.kind === 'mark-unread').length;
    const seenOnly = slice.filter((e) => e.kind === 'mark-read-seen-only').length;
    const markAllRead = slice.filter((e) => e.kind === 'mark-all-read').length;
    stepCounts[stepName] = { markRead, markUnread, seenOnly, markAllRead };
    if (expected.markRead !== undefined && markRead !== expected.markRead) {
      faults.push(`Req D [${stepName}]: expected mark-read=${expected.markRead}, got ${markRead} (events=${JSON.stringify(slice)})`);
    }
    if (expected.markUnread !== undefined && markUnread !== expected.markUnread) {
      faults.push(`Req D [${stepName}]: expected mark-unread=${expected.markUnread}, got ${markUnread} (events=${JSON.stringify(slice)})`);
    }
  };

  try {
    await harness.controlPost('/__control/idp-mode', { mode: 'normal', consent_ui: true });

    // =========================================================================
    // REQUIREMENT A: TWO WINDOWS (deputy's test — above all)
    // =========================================================================
    const ctx1 = await browser.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP });
    const ctx2 = await browser.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP });
    const viol1 = await installBrowserLoopbackGuard(ctx1);
    const viol2 = await installBrowserLoopbackGuard(ctx2);

    const win1 = await ctx1.newPage();
    const win2 = await ctx2.newPage();
    attachMarkTracker(win1, 'win1', markLog, httpErrors);
    attachMarkTracker(win2, 'win2', markLog, httpErrors);

    await signInPage(win1, origin);
    await signInPage(win2, origin);

    // Window 1 opens chat X and puts it in active use
    await gotoWithRetry(win1, `${origin}/chat/${seed.chat_x}`);
    await expect(win1.locator('body')).toContainText('Initial read reply in Chat X', { timeout: 15_000 });
    await win1.waitForTimeout(800);

    // Window 2 opens /inbox -> tab All
    await gotoWithRetry(win2, `${origin}/inbox`);
    await win2.getByRole('tab', { name: en.workbench.inbox.filterAll }).click();
    const w2RowX = win2.locator(`[data-inbox-session-id="${seed.chat_x}"]`);
    await expect(w2RowX).toBeVisible({ timeout: 15_000 });
    await expect(w2RowX.locator('[data-unread-count]')).toHaveCount(0);

    // Mark X unread in Window 2
    const idxMark1 = markLog.length;
    await w2RowX.hover();
    const w2MarkUnreadBtn = win2.locator(`[data-flip-id="${seed.chat_x}"]`).getByRole('button', { name: en.workbench.inbox.markUnread });
    await expect(w2MarkUnreadBtn).toBeVisible({ timeout: 5_000 });
    await w2MarkUnreadBtn.click();
    await expect(w2RowX.locator('[data-unread-count]')).toHaveText('1', { timeout: 10_000 });
    await win1.waitForTimeout(1000);
    recordStepDelta('A1-mark-unread-in-win2', idxMark1, { markUnread: 1, markRead: 0, sessionId: seed.chat_x });
    shots.push(await saveShot(win1, outDir, 'req-a/marked-while-open-w1.png'));
    shots.push(await saveShot(win2, outDir, 'req-a/marked-while-open-w2.png'));

    // Hold for 60 full seconds while moving mouse in Window 1 and switching focus away & back
    const idxHold60 = markLog.length;
    const holdStart = Date.now();
    // 1) Move mouse around inside Window 1
    await win1.mouse.move(640, 350, { steps: 6 });
    await win1.mouse.move(760, 480, { steps: 6 });
    await win1.waitForTimeout(10_000);
    // 2) Take focus away (open another tab + dispatch blur/visibilitychange) and bring Window 1 back
    const otherTab = await ctx1.newPage();
    await otherTab.goto('about:blank');
    await otherTab.bringToFront();
    await win1.evaluate(() => {
      window.dispatchEvent(new Event('blur'));
      document.dispatchEvent(new Event('visibilitychange'));
    });
    await otherTab.waitForTimeout(5_000);
    await win1.bringToFront();
    await win1.evaluate(() => {
      window.dispatchEvent(new Event('focus'));
      document.dispatchEvent(new Event('visibilitychange'));
    });
    await otherTab.close();
    // 3) Move mouse again & wait out the full 60 seconds
    await win1.mouse.move(520, 420, { steps: 6 });
    const remainingMs = Math.max(0, 60_500 - (Date.now() - holdStart));
    if (remainingMs > 0) await win1.waitForTimeout(remainingMs);
    await win1.mouse.move(700, 300, { steps: 5 });
    await win1.waitForTimeout(1_000);

    // Must STILL be unread in BOTH Window 1 and Window 2, with ZERO mark-read requests!
    recordStepDelta('A2-hold-60s-mouse-focus', idxHold60, { markRead: 0, markUnread: 0, sessionId: seed.chat_x });
    await expect(w2RowX.locator('[data-unread-count]')).toHaveText('1', { timeout: 5_000 });
    const inboxAfter60W1 = await fetchInboxJson(win1, origin);
    const inboxAfter60W2 = await fetchInboxJson(win2, origin);
    if (!inboxAfter60W1.marked_unread.includes(seed.chat_x) || inboxAfter60W1.unread_by_session[seed.chat_x] !== 1) {
      faults.push(`Req A2: chat X did not stay unread in Window 1 after 60s: ${JSON.stringify(inboxAfter60W1)}`);
    }
    if (!inboxAfter60W2.marked_unread.includes(seed.chat_x) || inboxAfter60W2.unread_by_session[seed.chat_x] !== 1) {
      faults.push(`Req A2: chat X did not stay unread in Window 2 after 60s: ${JSON.stringify(inboxAfter60W2)}`);
    }
    // Check sidebar Inbox badge on Window 1 visibly reflects unread
    const w1InboxLink = win1.locator('a[href="/inbox"]').first();
    await expect(w1InboxLink).toBeVisible();
    shots.push(await saveShot(win1, outDir, 'req-a/after-60s-w1.png'));
    shots.push(await saveShot(win2, outDir, 'req-a/after-60s-w2.png'));

    // Click X anew in Window 1 (via sidebar Inbox hover popover -> click chat X row)
    const idxReclick = markLog.length;
    await w1InboxLink.hover();
    const w1PeekRowX = win1.locator(`[data-inbox-session-id="${seed.chat_x}"]`).first();
    await expect(w1PeekRowX).toBeVisible({ timeout: 8_000 });
    await w1PeekRowX.click();
    await expect(w2RowX.locator('[data-unread-count]')).toHaveCount(0, { timeout: 10_000 });
    await win1.waitForTimeout(1_000);
    recordStepDelta('A3-reclick-X-in-win1', idxReclick, { markRead: 1, markUnread: 0, sessionId: seed.chat_x });
    const inboxAfterReclick = await fetchInboxJson(win1, origin);
    if (inboxAfterReclick.marked_unread.includes(seed.chat_x) || (inboxAfterReclick.unread_by_session[seed.chat_x] ?? 0) !== 0) {
      faults.push(`Req A3: chat X still unread after re-clicking in Window 1: ${JSON.stringify(inboxAfterReclick)}`);
    }
    shots.push(await saveShot(win2, outDir, 'req-a/after-reclick-w2.png'));

    // Again: mark X unread in Window 2 while X stands open in Window 1, then a NEW REPLY arrives in X -> READ!
    const idxMark2 = markLog.length;
    await w2RowX.hover();
    await win2.locator(`[data-flip-id="${seed.chat_x}"]`).getByRole('button', { name: en.workbench.inbox.markUnread }).click();
    await expect(w2RowX.locator('[data-unread-count]')).toHaveText('1', { timeout: 10_000 });
    await win1.waitForTimeout(1_000);
    recordStepDelta('A4-mark-unread-again-in-win2', idxMark2, { markUnread: 1, markRead: 0, sessionId: seed.chat_x });

    const idxNewReply = markLog.length;
    const replyMarker = `LIVE_REPLY_MARKER_${engine}_${Date.now()}`;
    await harness.controlPost('/__control/trigger-reply', {
      session_id: seed.chat_x,
      text: `Please echo ${replyMarker}`,
    });
    // Wait for the real synthetic agent reply to arrive in Window 1 while X stands open
    await expect(win1.locator('body')).toContainText(replyMarker, { timeout: 25_000 });
    await expect(w2RowX.locator('[data-unread-count]')).toHaveCount(0, { timeout: 15_000 });
    await win1.waitForTimeout(1_500);
    recordStepDelta('A5-new-reply-clears-mark', idxNewReply, { markRead: 1, markUnread: 0, sessionId: seed.chat_x });
    const inboxAfterReply = await fetchInboxJson(win1, origin);
    if (inboxAfterReply.marked_unread.includes(seed.chat_x) || (inboxAfterReply.unread_by_session[seed.chat_x] ?? 0) !== 0) {
      faults.push(`Req A5: chat X still unread after new reply while open in Window 1: ${JSON.stringify(inboxAfterReply)}`);
    }
    shots.push(await saveShot(win1, outDir, 'req-a/after-new-reply-w1.png'));
    shots.push(await saveShot(win2, outDir, 'req-a/after-new-reply-w2.png'));

    // =========================================================================
    // REQUIREMENT C (Step 5): PARTNER TOPIC COUNTS UNDER PARTNERS & `vibe topic` UNCHANGED
    // =========================================================================
    const topicBefore = await harness.controlPost<{ ok: boolean; stdout: string; stderr: string }>('/__control/vibe-topic', { bot: 'main' });
    if (!topicBefore.ok) {
      faults.push(`Req C: vibe topic before failed: ${JSON.stringify(topicBefore)}`);
    }
    const idxPartnerMark = markLog.length;
    const w2RowPartner = win2.locator(`[data-inbox-session-id="${seed.partner_topic}"]`);
    await expect(w2RowPartner).toBeVisible({ timeout: 15_000 });
    await w2RowPartner.hover();
    await win2.locator(`[data-flip-id="${seed.partner_topic}"]`).getByRole('button', { name: en.workbench.inbox.markUnread }).click();
    await expect(w2RowPartner.locator('[data-unread-count]')).toHaveText('1', { timeout: 10_000 });
    await win2.waitForTimeout(800);
    recordStepDelta('C-mark-partner-topic-unread', idxPartnerMark, { markUnread: 1, markRead: 0, sessionId: seed.partner_topic });

    const inboxPartner = await fetchInboxJson(win2, origin);
    if ((inboxPartner.unread_by_category.bot ?? 0) < 1 || inboxPartner.category_by_session[seed.partner_topic] !== 'bot') {
      faults.push(`Req C: partner topic not counted under partners (bot): ${JSON.stringify(inboxPartner)}`);
    }
    // Reload Window 2 and confirm partner topic still unread = 1
    await win2.reload({ waitUntil: 'domcontentloaded' });
    await win2.getByRole('tab', { name: en.workbench.inbox.filterAll }).click();
    await expect(win2.locator(`[data-inbox-session-id="${seed.partner_topic}"] [data-unread-count]`)).toHaveText('1', { timeout: 15_000 });
    shots.push(await saveShot(win2, outDir, 'req-c/partner-topic-marked.png'));

    const topicAfter = await harness.controlPost<{ ok: boolean; stdout: string; stderr: string }>('/__control/vibe-topic', { bot: 'main' });
    if (!topicAfter.ok || topicAfter.stdout !== topicBefore.stdout) {
      faults.push(`Req C: vibe topic output changed! before=${JSON.stringify(topicBefore.stdout)} after=${JSON.stringify(topicAfter.stdout)}`);
    }

    // =========================================================================
    // REQUIREMENT B (Step 6 — Desktop mouse hover on /inbox AND sidebar peek)
    // =========================================================================
    // Clear partner topic back to read? No need, let's test Step 6 on chat_r1 (read) on /inbox AND chat_r2 (read) on sidebar peek!
    // Actually we need chat_r1 & chat_r2 READ for Step 1 phone swipes first, OR mark them read after Step 6!
    // Better: run Phone Steps 1, 2, 4 FIRST on dedicated phone page, then Desktop Step 6 on now-read chat_u1 & chat_u2!
    await win1.close().catch(() => {});
    await ctx1.close();

    // =========================================================================
    // REQUIREMENT B (Steps 1, 2, 4 — Phone width 390x844 by touch)
    // =========================================================================
    const phonePage = await ctx2.newPage();
    await phonePage.setViewportSize(PHONE);
    attachMarkTracker(phonePage, 'phone', markLog, httpErrors);
    await win2.close().catch(() => {});
    await new Promise((r) => setTimeout(r, 300));

    // Step 1: Inbox tab All, read rows chat_r1 (swipe LEFT) & chat_r2 (swipe RIGHT) -> Mark unread, count 1, stays in place, no chat opens, reload -> still 1
    await gotoWithRetry(phonePage, `${origin}/inbox`);
    await phonePage.getByRole('tab', { name: en.workbench.inbox.filterAll }).click();
    await expect(phonePage.locator(`[data-inbox-session-id="${seed.chat_r1}"]`)).toBeVisible({ timeout: 15_000 });

    const idxS1Left = markLog.length;
    await swipeInboxCard(phonePage, engine, seed.chat_r1, -1);
    await expect(phonePage.locator(`[data-inbox-session-id="${seed.chat_r1}"] [data-unread-count]`)).toHaveText('1', { timeout: 10_000 });
    expect(new URL(phonePage.url()).pathname).toBe('/inbox');
    recordStepDelta('B-step1-phone-swipe-left', idxS1Left, { markUnread: 1, markRead: 0, sessionId: seed.chat_r1 });

    const idxS1Right = markLog.length;
    await swipeInboxCard(phonePage, engine, seed.chat_r2, 1);
    await expect(phonePage.locator(`[data-inbox-session-id="${seed.chat_r2}"] [data-unread-count]`)).toHaveText('1', { timeout: 10_000 });
    expect(new URL(phonePage.url()).pathname).toBe('/inbox');
    recordStepDelta('B-step1-phone-swipe-right', idxS1Right, { markUnread: 1, markRead: 0, sessionId: seed.chat_r2 });
    shots.push(await saveShot(phonePage, outDir, 'req-b/step1-phone-after-swipes.png'));

    await phonePage.reload({ waitUntil: 'domcontentloaded' });
    await phonePage.getByRole('tab', { name: en.workbench.inbox.filterAll }).click();
    await expect(phonePage.locator(`[data-inbox-session-id="${seed.chat_r1}"] [data-unread-count]`)).toHaveText('1', { timeout: 15_000 });
    await expect(phonePage.locator(`[data-inbox-session-id="${seed.chat_r2}"] [data-unread-count]`)).toHaveText('1', { timeout: 15_000 });
    shots.push(await saveShot(phonePage, outDir, 'req-b/step1-phone-after-reload.png'));

    // Step 2: Unread rows chat_u1 (swipe LEFT) & chat_u2 (swipe RIGHT) -> Mark read -> reload -> still read
    await phonePage.getByRole('tab', { name: en.workbench.inbox.filterUnread }).click();
    await expect(phonePage.locator(`[data-inbox-session-id="${seed.chat_u1}"]`)).toBeVisible({ timeout: 15_000 });
    await expect(phonePage.locator(`[data-inbox-session-id="${seed.chat_u2}"]`)).toBeVisible({ timeout: 15_000 });

    const idxS2Left = markLog.length;
    await swipeInboxCard(phonePage, engine, seed.chat_u1, -1);
    await expect(phonePage.locator(`[data-inbox-session-id="${seed.chat_u1}"]`)).toHaveCount(0, { timeout: 10_000 });
    recordStepDelta('B-step2-phone-swipe-left-read', idxS2Left, { markRead: 1, markUnread: 0, sessionId: seed.chat_u1 });

    const idxS2Right = markLog.length;
    await swipeInboxCard(phonePage, engine, seed.chat_u2, 1);
    await expect(phonePage.locator(`[data-inbox-session-id="${seed.chat_u2}"]`)).toHaveCount(0, { timeout: 10_000 });
    recordStepDelta('B-step2-phone-swipe-right-read', idxS2Right, { markRead: 1, markUnread: 0, sessionId: seed.chat_u2 });

    await phonePage.reload({ waitUntil: 'domcontentloaded' });
    await phonePage.getByRole('tab', { name: en.workbench.inbox.filterAll }).click();
    await expect(phonePage.locator(`[data-inbox-session-id="${seed.chat_u1}"]`)).toBeVisible({ timeout: 15_000 });
    await expect(phonePage.locator(`[data-inbox-session-id="${seed.chat_u1}"] [data-unread-count]`)).toHaveCount(0);
    await expect(phonePage.locator(`[data-inbox-session-id="${seed.chat_u2}"] [data-unread-count]`)).toHaveCount(0);

    // Step 4: Mark all read (clears chat_ma1, chat_ma2, etc.), within 6s mark chat_ma1 unread -> after 7s still unread, chat_ma2 read -> reload -> holds
    await phonePage.getByRole('tab', { name: en.workbench.inbox.filterUnread }).click();
    await expect(phonePage.locator(`[data-inbox-session-id="${seed.chat_ma1}"]`)).toBeVisible({ timeout: 10_000 });
    await expect(phonePage.locator(`[data-inbox-session-id="${seed.chat_ma2}"]`)).toBeVisible({ timeout: 10_000 });

    const idxS4 = markLog.length;
    await phonePage.locator('[data-inbox-markall]').click();
    await phonePage.getByRole('tab', { name: en.workbench.inbox.filterAll }).click();
    await expect(phonePage.locator(`[data-inbox-session-id="${seed.chat_ma1}"]`)).toBeVisible({ timeout: 10_000 });
    await swipeInboxCard(phonePage, engine, seed.chat_ma1, -1);
    await expect(phonePage.locator(`[data-inbox-session-id="${seed.chat_ma1}"] [data-unread-count]`)).toHaveText('1', { timeout: 10_000 });
    // Wait past the 6-second mark-all hold window
    await phonePage.waitForTimeout(7_000);
    await expect(phonePage.locator(`[data-inbox-session-id="${seed.chat_ma1}"] [data-unread-count]`)).toHaveText('1', { timeout: 5_000 });
    await expect(phonePage.locator(`[data-inbox-session-id="${seed.chat_ma2}"] [data-unread-count]`)).toHaveCount(0);
    recordStepDelta('B-step4-mark-all-then-mark-one-unread', idxS4, { markUnread: 1, sessionId: seed.chat_ma1 });

    await phonePage.reload({ waitUntil: 'domcontentloaded' });
    await phonePage.getByRole('tab', { name: en.workbench.inbox.filterAll }).click();
    await expect(phonePage.locator(`[data-inbox-session-id="${seed.chat_ma1}"] [data-unread-count]`)).toHaveText('1', { timeout: 15_000 });
    await expect(phonePage.locator(`[data-inbox-session-id="${seed.chat_ma2}"] [data-unread-count]`)).toHaveCount(0);
    shots.push(await saveShot(phonePage, outDir, 'req-b/step4-after-6s-reload.png'));
    await phonePage.close().catch(() => {});
    await new Promise((r) => setTimeout(r, 300));

    // =========================================================================
    // REQUIREMENT B (Step 6 — Desktop mouse hover on /inbox AND sidebar hover popover)
    // =========================================================================
    const deskPage = await ctx2.newPage();
    await deskPage.setViewportSize(DESKTOP);
    attachMarkTracker(deskPage, 'desktop', markLog, httpErrors);

    // 6a: /inbox tab All -> hover read row chat_u1 -> Mark unread in time's place -> click -> count 1 -> reload -> still 1
    await gotoWithRetry(deskPage, `${origin}/inbox`);
    await deskPage.getByRole('tab', { name: en.workbench.inbox.filterAll }).click();
    const dRowU1 = deskPage.locator(`[data-inbox-session-id="${seed.chat_u1}"]`);
    await expect(dRowU1).toBeVisible({ timeout: 15_000 });
    await expect(dRowU1.locator('[data-unread-count]')).toHaveCount(0);

    const idxS6Inbox = markLog.length;
    await dRowU1.hover();
    const dBtnU1 = deskPage.locator(`[data-flip-id="${seed.chat_u1}"]`).getByRole('button', { name: en.workbench.inbox.markUnread });
    await expect(dBtnU1).toBeVisible({ timeout: 5_000 });
    shots.push(await saveShot(deskPage, outDir, 'req-b/step6-inbox-hover.png'));
    await dBtnU1.click();
    await expect(dRowU1.locator('[data-unread-count]')).toHaveText('1', { timeout: 10_000 });
    await deskPage.waitForTimeout(800);
    recordStepDelta('B-step6-desktop-inbox-hover', idxS6Inbox, { markUnread: 1, markRead: 0, sessionId: seed.chat_u1 });

    await deskPage.reload({ waitUntil: 'domcontentloaded' });
    await deskPage.getByRole('tab', { name: en.workbench.inbox.filterAll }).click();
    await expect(deskPage.locator(`[data-inbox-session-id="${seed.chat_u1}"] [data-unread-count]`)).toHaveText('1', { timeout: 15_000 });

    // 6b: Sidebar hover popover (InboxHoverPopover) -> hover read row chat_u2 (or chat_ma2) -> Mark unread -> click -> count 1 -> reload -> still 1
    await gotoWithRetry(deskPage, `${origin}/projects`);
    await expect(deskPage.locator('a[href="/inbox"]').first()).toBeVisible({ timeout: 15_000 });
    await deskPage.locator('a[href="/inbox"]').first().hover();
    // Pick whichever read row is visible in the top-5 sidebar peek (chat_u2 or chat_ma2 or chat_r1)
    const peekCandidates = [seed.chat_u2, seed.chat_ma2, seed.chat_r2, seed.chat_r1, seed.chat_x];
    let peekTarget: string | null = null;
    await deskPage.waitForTimeout(500);
    for (const sid of peekCandidates) {
      const loc = deskPage.locator(`[data-inbox-session-id="${sid}"]`).first();
      if (await loc.isVisible().catch(() => false)) {
        const hasUnread = (await loc.locator('[data-unread-count]').count()) > 0;
        if (!hasUnread) {
          peekTarget = sid;
          break;
        }
      }
    }
    if (!peekTarget) {
      faults.push(`Req B step 6b: no read row found in top-5 sidebar peek among ${JSON.stringify(peekCandidates)}`);
    } else {
      const idxS6Peek = markLog.length;
      const peekRow = deskPage.locator(`[data-inbox-session-id="${peekTarget}"]`).first();
      await peekRow.hover();
      const peekBtn = deskPage.locator(`[data-flip-id="${peekTarget}"]`).getByRole('button', { name: en.workbench.inbox.markUnread }).first();
      await expect(peekBtn).toBeVisible({ timeout: 5_000 });
      shots.push(await saveShot(deskPage, outDir, 'req-b/step6-sidebar-peek.png'));
      await peekBtn.click();
      await expect(peekRow.locator('[data-unread-count]')).toHaveText('1', { timeout: 10_000 });
      await deskPage.waitForTimeout(800);
      recordStepDelta('B-step6-desktop-sidebar-peek', idxS6Peek, { markUnread: 1, markRead: 0, sessionId: peekTarget });

      await deskPage.reload({ waitUntil: 'domcontentloaded' });
      await gotoWithRetry(deskPage, `${origin}/inbox`);
      await deskPage.getByRole('tab', { name: en.workbench.inbox.filterAll }).click();
      await expect(deskPage.locator(`[data-inbox-session-id="${peekTarget}"] [data-unread-count]`)).toHaveText('1', { timeout: 15_000 });
    }

    await deskPage.close().catch(() => {});
    await ctx2.close();

    const egress = await assertZeroLoopbackViolations(
      harness as unknown as Parameters<typeof assertZeroLoopbackViolations>[0],
      [...viol1, ...viol2],
    );

    const report = {
      engine,
      commits: {
        server_pr_6687: '190b6372ca6ccf228dc3a3ca51968051c29d7bb7',
        ui_pr_6689: '5ef137a3295069d4ea2dfb7ba96750228895f21c',
      },
      seed,
      vibe_topic_before: topicBefore.stdout,
      vibe_topic_after: topicAfter.stdout,
      vibe_topic_unchanged: topicBefore.stdout === topicAfter.stdout,
      step_request_counts: stepCounts,
      total_mark_requests: markLog.length,
      mark_request_log: markLog,
      http_errors: httpErrors,
      egress,
      screenshots: shots,
      faults,
    };
    await writeFile(path.join(outDir, 'report.json'), JSON.stringify(report, null, 2), 'utf8');
    console.log(`MARK_UNREAD_SUMMARY engine=${engine} faults=${faults.length} httpErrors=${httpErrors.length} totalMarkReqs=${markLog.length}`);
    console.log(`  stepCounts=${JSON.stringify(stepCounts)}`);
    console.log(`  vibeTopicUnchanged=${report.vibe_topic_unchanged}`);
    for (const f of faults) console.log(`  FAULT: ${f}`);

    expect(httpErrors, `unexpected HTTP errors on ${engine}: ${JSON.stringify(httpErrors)}`).toEqual([]);
    expect(faults, `Mark Unread faults on ${engine}:\n${faults.join('\n')}`).toEqual([]);
  } finally {
    await harness.stop();
  }
});
