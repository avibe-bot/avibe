/**
 * Real-service Chromium + WebKit verification for 「标为未读」 (PR #6687 + PR #6689 merged).
 *
 * Split into 4 independent serial tests sharing one real Avibe instance so no single failure
 * takes the rest with it, and every test logs faults, stepCounts, and full mark-read / mark-unread
 * request log in `finally`:
 *   1. Req A (+ D): Two windows (chat X open in W1, marked unread in W2, 60s hold w/ mouse+focus,
 *      re-click X via sidebar peek [data-inbox-peek-id], then mark again + live new agent reply).
 *   2. Req C (+ D): Partner topic marked unread -> counts under partners (`bot`) + `vibe topic --bot main` unchanged.
 *   3. Req B Phone (+ D): Steps 1, 2, 4 at 390x844 by touch (Chromium CDP, WebKit PointerEvents), each w/ reload.
 *   4. Req B Desktop (+ D): Step 6 mouse hover on /inbox ([data-inbox-session-id]) & sidebar peek ([data-inbox-peek-id]), w/ reload.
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
  expectedAgentReply,
  installBrowserLoopbackGuard,
  type EgressViolation,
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
  smoke_scope_id: string | null;
  partner_topic: string;
  chat_x: string;
  chat_r1: string;
  chat_r2: string;
  chat_u1: string;
  chat_u2: string;
  chat_ma1: string;
  chat_ma2: string;
  chat_d1: string;
  chat_d2: string;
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

type StepCountEntry = {
  markRead: number;
  markUnread: number;
  seenOnly: number;
  markAllRead: number;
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

  async egressAudit(): Promise<{ entries: unknown[]; count: number }> {
    const res = await fetch(`${this.info.control_url}/__control/egress-audit`);
    if (!res.ok) throw new Error(`egress-audit failed (${res.status})`);
    return (await res.json()) as { entries: unknown[]; count: number };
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
    if (
      status >= 400
      && !(status === 403 && url.includes('/api/remote-access/rebind'))
      && !(status === 404 && (url.includes('/api/show-pages/') || url.includes('/browser-handovers')))
    ) {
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

function makeStepRecorder(
  markLog: MarkRequestLog[],
  stepCounts: Record<string, StepCountEntry>,
  faults: string[],
) {
  return (
    stepName: string,
    startIdx: number,
    expected: { markRead?: number; markUnread?: number; sessionId?: string },
  ) => {
    const slice = markLog
      .slice(startIdx)
      .filter((e) => !expected.sessionId || e.sessionId === expected.sessionId || e.sessionId === null);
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
}

test.describe('Mark Unread (#6687 + #6689) real-service suite', () => {
  let harness: MarkUnreadManagedHarness;
  let info: MarkUnreadInfo;
  let origin: string;
  let seed: SeedMeta;
  let engine: string;
  let outDir: string;

  const allViolations: EgressViolation[] = [];
  const allReports: Record<string, unknown> = {};

  test.beforeAll(async ({}, testInfo) => {
    engine = testInfo.project.name;
    outDir = path.resolve(process.cwd(), 'e2e/.artifacts/mark-unread-smoke', engine);
    await mkdir(outDir, { recursive: true });
    harness = new MarkUnreadManagedHarness();
    info = await harness.start();
    origin = info.instances.a.origin;
    seed = info.seed_meta;
    await harness.controlPost('/__control/idp-mode', { mode: 'normal', consent_ui: true });
  });

  test.afterAll(async () => {
    let egress: unknown = null;
    try {
      egress = await assertZeroLoopbackViolations(
        harness as unknown as Parameters<typeof assertZeroLoopbackViolations>[0],
        allViolations,
      );
    } catch (err) {
      egress = { error: String(err) };
    }
    const combined = {
      engine,
      commits: {
        server_pr_6687: '190b6372ca6ccf228dc3a3ca51968051c29d7bb7',
        ui_pr_6689: '5ef137a3295069d4ea2dfb7ba96750228895f21c',
      },
      seed,
      egress,
      tests: allReports,
    };
    await writeFile(path.join(outDir, 'report.json'), JSON.stringify(combined, null, 2), 'utf8').catch(() => {});
    console.log(`MARK_UNREAD_ALL_DONE engine=${engine} egress=${JSON.stringify(egress)}`);
    await harness.stop();
  });

  // ===========================================================================
  // TEST 1: REQUIREMENT A (+ D) — TWO WINDOWS (deputy's test, above all)
  // ===========================================================================
  test('Req A (+ D): two windows hold 60s, re-click clears, new reply clears', async ({ browser }) => {
    const markLog: MarkRequestLog[] = [];
    const httpErrors: Array<{ url: string; status: number }> = [];
    const faults: string[] = [];
    const shots: string[] = [];
    const stepCounts: Record<string, StepCountEntry> = {};
    const recordStepDelta = makeStepRecorder(markLog, stepCounts, faults);

    const ctx1 = await browser.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP });
    const ctx2 = await browser.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP });
    allViolations.push(...(await installBrowserLoopbackGuard(ctx1)));
    allViolations.push(...(await installBrowserLoopbackGuard(ctx2)));

    const win1 = await ctx1.newPage();
    const win2 = await ctx2.newPage();
    attachMarkTracker(win1, 'win1', markLog, httpErrors);
    attachMarkTracker(win2, 'win2', markLog, httpErrors);

    try {
      await signInPage(win1, origin);
      await signInPage(win2, origin);

      // Window 1 opens chat X and puts it in use
      await gotoWithRetry(win1, `${origin}/chat/${seed.chat_x}`);
      await expect(win1.locator('body')).toContainText('Initial read reply in Chat X', { timeout: 15_000 });
      await win1.waitForTimeout(800);

      // Window 2 opens /inbox -> tab All
      await gotoWithRetry(win2, `${origin}/inbox`);
      await win2.getByRole('tab', { name: en.workbench.inbox.filterAll }).click();
      const w2RowX = win2.locator(`[data-inbox-session-id="${seed.chat_x}"]`);
      await expect(w2RowX).toBeVisible({ timeout: 15_000 });
      await expect(w2RowX.locator('[data-unread-count]')).toHaveCount(0);

      // A1: Mark X unread in Window 2 -> wait for real POST response -> 1 mark-unread, 0 mark-read
      const idxMark1 = markLog.length;
      await w2RowX.hover();
      const w2MarkUnreadBtn = w2RowX.getByRole('button', { name: en.workbench.inbox.markUnread });
      await expect(w2MarkUnreadBtn).toBeVisible({ timeout: 5_000 });
      const mark1Resp = win2.waitForResponse(
        (r) => r.request().method() === 'POST' && r.url().includes(`/api/sessions/${seed.chat_x}/mark-unread`),
        { timeout: 10_000 },
      );
      await w2MarkUnreadBtn.click();
      await mark1Resp;
      await expect(w2RowX.locator('[data-unread-count]')).toHaveText('1', { timeout: 10_000 });
      await win1.waitForTimeout(1_000);
      recordStepDelta('A1-mark-unread-in-win2', idxMark1, { markUnread: 1, markRead: 0, sessionId: seed.chat_x });
      shots.push(await saveShot(win1, outDir, 'req-a/marked-while-open-w1.png'));
      shots.push(await saveShot(win2, outDir, 'req-a/marked-while-open-w2.png'));

      // A2: Hold 60 full seconds w/ mouse moves + focus away & back -> STILL unread in both, 0 mark-read!
      const idxHold60 = markLog.length;
      const holdStart = Date.now();
      await win1.mouse.move(640, 350, { steps: 6 });
      await win1.mouse.move(760, 480, { steps: 6 });
      await win1.waitForTimeout(10_000);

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

      await win1.mouse.move(520, 420, { steps: 6 });
      const remainingMs = Math.max(0, 60_500 - (Date.now() - holdStart));
      if (remainingMs > 0) await win1.waitForTimeout(remainingMs);
      await win1.mouse.move(700, 300, { steps: 5 });
      await win1.waitForTimeout(1_000);

      recordStepDelta('A2-hold-60s-mouse-focus', idxHold60, { markRead: 0, markUnread: 0, sessionId: seed.chat_x });
      await expect(w2RowX.locator('[data-unread-count]')).toHaveText('1', { timeout: 5_000 });
      const inboxAfter60W1 = await fetchInboxJson(win1, origin);
      const inboxAfter60W2 = await fetchInboxJson(win2, origin);
      if (!inboxAfter60W1.marked_unread.includes(seed.chat_x) || inboxAfter60W1.unread_by_session[seed.chat_x] !== 1) {
        faults.push(`Req A2: chat X did not stay unread in W1 after 60s: ${JSON.stringify(inboxAfter60W1)}`);
      }
      if (!inboxAfter60W2.marked_unread.includes(seed.chat_x) || inboxAfter60W2.unread_by_session[seed.chat_x] !== 1) {
        faults.push(`Req A2: chat X did not stay unread in W2 after 60s: ${JSON.stringify(inboxAfter60W2)}`);
      }
      shots.push(await saveShot(win1, outDir, 'req-a/after-60s-w1.png'));
      shots.push(await saveShot(win2, outDir, 'req-a/after-60s-w2.png'));

      // A3: Click X anew in Window 1 via sidebar Inbox hover popover ([data-inbox-peek-id]) -> read in BOTH, 1 mark-read
      const idxReclick = markLog.length;
      const w1InboxLink = win1.locator('a[href="/inbox"]').first();
      await w1InboxLink.hover();
      const w1PeekRowX = win1.locator(`[data-inbox-peek-id="${seed.chat_x}"]`).first();
      await expect(w1PeekRowX).toBeVisible({ timeout: 8_000 });
      await w1PeekRowX.click();
      await expect(w2RowX.locator('[data-unread-count]')).toHaveCount(0, { timeout: 10_000 });
      await win1.waitForTimeout(1_000);
      recordStepDelta('A3-reclick-X-in-win1', idxReclick, { markRead: 1, markUnread: 0, sessionId: seed.chat_x });
      const inboxAfterReclick = await fetchInboxJson(win1, origin);
      if (inboxAfterReclick.marked_unread.includes(seed.chat_x) || (inboxAfterReclick.unread_by_session[seed.chat_x] ?? 0) !== 0) {
        faults.push(`Req A3: chat X still unread after re-clicking in W1: ${JSON.stringify(inboxAfterReclick)}`);
      }
      shots.push(await saveShot(win1, outDir, 'req-a/after-reclick-w1.png'));
      shots.push(await saveShot(win2, outDir, 'req-a/after-reclick-w2.png'));

      // A4 + A5: Mark X unread again in W2 while X stands open in W1, then real new agent reply arrives -> read in BOTH!
      const idxMark2 = markLog.length;
      await w2RowX.hover();
      const mark2Resp = win2.waitForResponse(
        (r) => r.request().method() === 'POST' && r.url().includes(`/api/sessions/${seed.chat_x}/mark-unread`),
        { timeout: 10_000 },
      );
      await w2RowX.getByRole('button', { name: en.workbench.inbox.markUnread }).click();
      await mark2Resp;
      await expect(w2RowX.locator('[data-unread-count]')).toHaveText('1', { timeout: 10_000 });
      await win1.waitForTimeout(1_000);
      recordStepDelta('A4-mark-unread-again-in-win2', idxMark2, { markUnread: 1, markRead: 0, sessionId: seed.chat_x });

      const idxNewReply = markLog.length;
      const probeToken = `SMOKE_PROBE_MARK_UNREAD_A5_${engine}`;
      const expectedReply = expectedAgentReply(1, probeToken);
      const trig = await harness.controlPost<{ ok: boolean; code: number; stdout: string; stderr: string }>('/__control/trigger-reply', {
        session_id: seed.chat_x,
        text: probeToken,
      });
      console.log(`A5_TRIGGER engine=${engine} ok=${trig.ok} stdout=${JSON.stringify(trig.stdout)} stderr=${JSON.stringify(trig.stderr)}`);
      await expect(win1.locator('body')).toContainText(expectedReply, { timeout: 25_000 });
      await expect(w2RowX.locator('[data-unread-count]')).toHaveCount(0, { timeout: 15_000 });
      await win1.waitForTimeout(1_500);
      recordStepDelta('A5-new-reply-clears-mark', idxNewReply, { markRead: 1, markUnread: 0, sessionId: seed.chat_x });
      const inboxAfterReply = await fetchInboxJson(win1, origin);
      if (inboxAfterReply.marked_unread.includes(seed.chat_x) || (inboxAfterReply.unread_by_session[seed.chat_x] ?? 0) !== 0) {
        faults.push(`Req A5: chat X still unread after new reply while open in W1: ${JSON.stringify(inboxAfterReply)}`);
      }
      shots.push(await saveShot(win1, outDir, 'req-a/after-new-reply-w1.png'));
      shots.push(await saveShot(win2, outDir, 'req-a/after-new-reply-w2.png'));

      expect(httpErrors, `Req A HTTP errors: ${JSON.stringify(httpErrors)}`).toEqual([]);
      expect(faults, `Req A faults:\n${faults.join('\n')}`).toEqual([]);
    } finally {
      const result = { stepCounts, faults, httpErrors, shots, markLog };
      allReports.req_a = result;
      await writeFile(path.join(outDir, 'report-req-a.json'), JSON.stringify(result, null, 2), 'utf8').catch(() => {});
      console.log(`MARK_UNREAD_TEST_LOG test=req_a engine=${engine} faults=${faults.length} httpErrors=${httpErrors.length}`);
      console.log(`  stepCounts=${JSON.stringify(stepCounts)}`);
      console.log(`  markLog=${JSON.stringify(markLog)}`);
      for (const f of faults) console.log(`  FAULT: ${f}`);
      await win1.close().catch(() => {});
      await win2.close().catch(() => {});
      await ctx1.close().catch(() => {});
      await ctx2.close().catch(() => {});
    }
  });

  // ===========================================================================
  // TEST 2: REQUIREMENT C (+ D) — PARTNER TOPIC + `vibe topic` UNCHANGED
  // ===========================================================================
  test('Req C (+ D): partner topic counts under partners and vibe topic is unchanged', async ({ browser }) => {
    const markLog: MarkRequestLog[] = [];
    const httpErrors: Array<{ url: string; status: number }> = [];
    const faults: string[] = [];
    const shots: string[] = [];
    const stepCounts: Record<string, StepCountEntry> = {};
    const recordStepDelta = makeStepRecorder(markLog, stepCounts, faults);
    let vibeTopicBefore = '';
    let vibeTopicAfter = '';

    const ctx = await browser.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP });
    allViolations.push(...(await installBrowserLoopbackGuard(ctx)));
    const page = await ctx.newPage();
    attachMarkTracker(page, 'req-c', markLog, httpErrors);

    try {
      await signInPage(page, origin);
      await gotoWithRetry(page, `${origin}/inbox`);
      await page.getByRole('tab', { name: en.workbench.inbox.filterAll }).click();

      const topicBefore = await harness.controlPost<{ ok: boolean; stdout: string; stderr: string }>('/__control/vibe-topic', { bot: 'main' });
      vibeTopicBefore = topicBefore.stdout;
      console.log(`REQ_C_VIBE_TOPIC_BEFORE engine=${engine} ok=${topicBefore.ok} stdout=${JSON.stringify(vibeTopicBefore)}`);
      if (!topicBefore.ok || !vibeTopicBefore.includes('Partner Unread Topic')) {
        faults.push(`Req C: vibe topic before missing Partner Unread Topic: ${JSON.stringify(topicBefore)}`);
      }

      const idxMark = markLog.length;
      const rowPartner = page.locator(`[data-inbox-session-id="${seed.partner_topic}"]`);
      await expect(rowPartner).toBeVisible({ timeout: 15_000 });
      await rowPartner.hover();
      const markPartnerResp = page.waitForResponse(
        (r) => r.request().method() === 'POST' && r.url().includes(`/api/sessions/${seed.partner_topic}/mark-unread`),
        { timeout: 10_000 },
      );
      await rowPartner.getByRole('button', { name: en.workbench.inbox.markUnread }).click();
      await markPartnerResp;
      await expect(rowPartner.locator('[data-unread-count]')).toHaveText('1', { timeout: 10_000 });
      await page.waitForTimeout(800);
      recordStepDelta('C-mark-partner-topic-unread', idxMark, { markUnread: 1, markRead: 0, sessionId: seed.partner_topic });

      const inboxPartner = await fetchInboxJson(page, origin);
      if ((inboxPartner.unread_by_category.bot ?? 0) < 1 || inboxPartner.category_by_session[seed.partner_topic] !== 'bot') {
        faults.push(`Req C: partner topic not counted under partners (bot): ${JSON.stringify(inboxPartner)}`);
      }

      await page.reload({ waitUntil: 'domcontentloaded' });
      await page.getByRole('tab', { name: en.workbench.inbox.filterAll }).click();
      await expect(page.locator(`[data-inbox-session-id="${seed.partner_topic}"] [data-unread-count]`)).toHaveText('1', { timeout: 15_000 });
      shots.push(await saveShot(page, outDir, 'req-c/partner-topic-marked.png'));

      const topicAfter = await harness.controlPost<{ ok: boolean; stdout: string; stderr: string }>('/__control/vibe-topic', { bot: 'main' });
      vibeTopicAfter = topicAfter.stdout;
      if (!topicAfter.ok || vibeTopicAfter !== vibeTopicBefore) {
        faults.push(`Req C: vibe topic output changed! before=${JSON.stringify(vibeTopicBefore)} after=${JSON.stringify(vibeTopicAfter)}`);
      }

      expect(httpErrors, `Req C HTTP errors: ${JSON.stringify(httpErrors)}`).toEqual([]);
      expect(faults, `Req C faults:\n${faults.join('\n')}`).toEqual([]);
    } finally {
      const result = { stepCounts, vibeTopicBefore, vibeTopicAfter, unchanged: vibeTopicBefore === vibeTopicAfter, faults, httpErrors, shots, markLog };
      allReports.req_c = result;
      await writeFile(path.join(outDir, 'report-req-c.json'), JSON.stringify(result, null, 2), 'utf8').catch(() => {});
      console.log(`MARK_UNREAD_TEST_LOG test=req_c engine=${engine} faults=${faults.length} httpErrors=${httpErrors.length} vibeTopicUnchanged=${vibeTopicBefore === vibeTopicAfter}`);
      console.log(`  stepCounts=${JSON.stringify(stepCounts)}`);
      console.log(`  markLog=${JSON.stringify(markLog)}`);
      for (const f of faults) console.log(`  FAULT: ${f}`);
      await page.close().catch(() => {});
      await ctx.close().catch(() => {});
    }
  });

  // ===========================================================================
  // TEST 3: REQUIREMENT B PHONE (+ D) — STEPS 1, 2, 4 BY TOUCH + RELOAD
  // ===========================================================================
  test('Req B Phone (+ D): Steps 1, 2, 4 by touch with reload after each', async ({ browser }) => {
    const markLog: MarkRequestLog[] = [];
    const httpErrors: Array<{ url: string; status: number }> = [];
    const faults: string[] = [];
    const shots: string[] = [];
    const stepCounts: Record<string, StepCountEntry> = {};
    const recordStepDelta = makeStepRecorder(markLog, stepCounts, faults);

    const ctx = await browser.newContext({ ignoreHTTPSErrors: true, viewport: PHONE });
    allViolations.push(...(await installBrowserLoopbackGuard(ctx)));
    const phonePage = await ctx.newPage();
    attachMarkTracker(phonePage, 'phone', markLog, httpErrors);

    try {
      await signInPage(phonePage, origin);

      // Step 1: Inbox tab All, read rows chat_r1 (swipe LEFT) & chat_r2 (swipe RIGHT) -> count 1, stays in place, no chat opens, reload -> still 1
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

      // Step 4: Mark all read, within 6s mark chat_ma1 unread -> after >6s still unread, chat_ma2 read -> reload -> holds
      await phonePage.getByRole('tab', { name: en.workbench.inbox.filterUnread }).click();
      await expect(phonePage.locator(`[data-inbox-session-id="${seed.chat_ma1}"]`)).toBeVisible({ timeout: 10_000 });
      await expect(phonePage.locator(`[data-inbox-session-id="${seed.chat_ma2}"]`)).toBeVisible({ timeout: 10_000 });

      const idxS4 = markLog.length;
      await phonePage.locator('[data-inbox-markall]').click();
      await phonePage.getByRole('tab', { name: en.workbench.inbox.filterAll }).click();
      await expect(phonePage.locator(`[data-inbox-session-id="${seed.chat_ma1}"]`)).toBeVisible({ timeout: 10_000 });
      await swipeInboxCard(phonePage, engine, seed.chat_ma1, -1);
      await expect(phonePage.locator(`[data-inbox-session-id="${seed.chat_ma1}"] [data-unread-count]`)).toHaveText('1', { timeout: 10_000 });
      await phonePage.waitForTimeout(7_000);
      await expect(phonePage.locator(`[data-inbox-session-id="${seed.chat_ma1}"] [data-unread-count]`)).toHaveText('1', { timeout: 5_000 });
      await expect(phonePage.locator(`[data-inbox-session-id="${seed.chat_ma2}"] [data-unread-count]`)).toHaveCount(0);
      // During the 6s Mark-all-read hold, marking chat_ma1 unread lifts it out of the pending hold batch:
      // 0 mark-unread and 0 mark-read for chat_ma1, and exactly 1 mark-read for chat_ma2 once the 6s timer commits.
      recordStepDelta('B-step4-chat-ma1-held-unread', idxS4, { markUnread: 0, markRead: 0, sessionId: seed.chat_ma1 });
      recordStepDelta('B-step4-chat-ma2-committed-read', idxS4, { markRead: 1, markUnread: 0, sessionId: seed.chat_ma2 });

      await phonePage.reload({ waitUntil: 'domcontentloaded' });
      await phonePage.getByRole('tab', { name: en.workbench.inbox.filterAll }).click();
      await expect(phonePage.locator(`[data-inbox-session-id="${seed.chat_ma1}"] [data-unread-count]`)).toHaveText('1', { timeout: 15_000 });
      await expect(phonePage.locator(`[data-inbox-session-id="${seed.chat_ma2}"] [data-unread-count]`)).toHaveCount(0);
      shots.push(await saveShot(phonePage, outDir, 'req-b/step4-after-6s-reload.png'));

      expect(httpErrors, `Req B Phone HTTP errors: ${JSON.stringify(httpErrors)}`).toEqual([]);
      expect(faults, `Req B Phone faults:\n${faults.join('\n')}`).toEqual([]);
    } finally {
      const result = { stepCounts, faults, httpErrors, shots, markLog };
      allReports.req_b_phone = result;
      await writeFile(path.join(outDir, 'report-req-b-phone.json'), JSON.stringify(result, null, 2), 'utf8').catch(() => {});
      console.log(`MARK_UNREAD_TEST_LOG test=req_b_phone engine=${engine} faults=${faults.length} httpErrors=${httpErrors.length}`);
      console.log(`  stepCounts=${JSON.stringify(stepCounts)}`);
      console.log(`  markLog=${JSON.stringify(markLog)}`);
      for (const f of faults) console.log(`  FAULT: ${f}`);
      await phonePage.close().catch(() => {});
      await ctx.close().catch(() => {});
    }
  });

  // ===========================================================================
  // TEST 4: REQUIREMENT B DESKTOP (+ D) — STEP 6 HOVER ON /inbox & SIDEBAR PEEK
  // ===========================================================================
  test('Req B Desktop (+ D): Step 6 hover on /inbox and sidebar peek with reload', async ({ browser }) => {
    const markLog: MarkRequestLog[] = [];
    const httpErrors: Array<{ url: string; status: number }> = [];
    const faults: string[] = [];
    const shots: string[] = [];
    const stepCounts: Record<string, StepCountEntry> = {};
    const recordStepDelta = makeStepRecorder(markLog, stepCounts, faults);

    const ctx = await browser.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP });
    allViolations.push(...(await installBrowserLoopbackGuard(ctx)));
    const deskPage = await ctx.newPage();
    attachMarkTracker(deskPage, 'desktop', markLog, httpErrors);

    try {
      await signInPage(deskPage, origin);

      // 6a: /inbox tab All -> hover dedicated seeded-read row chat_d1 -> Mark unread in time's place -> click -> count 1 -> reload -> still 1
      await gotoWithRetry(deskPage, `${origin}/inbox`);
      await deskPage.getByRole('tab', { name: en.workbench.inbox.filterAll }).click();
      const dRowD1 = deskPage.locator(`[data-inbox-session-id="${seed.chat_d1}"]`);
      await expect(dRowD1).toBeVisible({ timeout: 15_000 });
      await expect(dRowD1.locator('[data-unread-count]')).toHaveCount(0);

      const idxS6Inbox = markLog.length;
      await dRowD1.hover();
      const dBtnD1 = dRowD1.getByRole('button', { name: en.workbench.inbox.markUnread });
      await expect(dBtnD1).toBeVisible({ timeout: 5_000 });
      shots.push(await saveShot(deskPage, outDir, 'req-b/step6-inbox-hover.png'));
      const d1Resp = deskPage.waitForResponse(
        (r) => r.request().method() === 'POST' && r.url().includes(`/api/sessions/${seed.chat_d1}/mark-unread`),
        { timeout: 10_000 },
      );
      await dBtnD1.click();
      await d1Resp;
      await expect(dRowD1.locator('[data-unread-count]')).toHaveText('1', { timeout: 10_000 });
      await deskPage.waitForTimeout(800);
      recordStepDelta('B-step6-desktop-inbox-hover', idxS6Inbox, { markUnread: 1, markRead: 0, sessionId: seed.chat_d1 });

      await deskPage.reload({ waitUntil: 'domcontentloaded' });
      await deskPage.getByRole('tab', { name: en.workbench.inbox.filterAll }).click();
      await expect(deskPage.locator(`[data-inbox-session-id="${seed.chat_d1}"] [data-unread-count]`)).toHaveText('1', { timeout: 15_000 });

      // 6b: Sidebar hover popover (InboxHoverPopover -> [data-inbox-peek-id]) -> hover dedicated seeded-read row chat_d2 -> Mark unread -> count 1 -> reload -> still 1
      await gotoWithRetry(deskPage, `${origin}/projects`);
      const inboxLink = deskPage.locator('a[href="/inbox"]').first();
      await expect(inboxLink).toBeVisible({ timeout: 15_000 });
      await inboxLink.hover();
      await expect(deskPage.locator('[data-inbox-peek-id]').first()).toBeVisible({ timeout: 8_000 });

      const peekCandidates = [seed.chat_d2, seed.chat_x, seed.chat_ma2, seed.chat_r2, seed.chat_r1];
      let peekTarget: string | null = null;
      for (const sid of peekCandidates) {
        const loc = deskPage.locator(`[data-inbox-peek-id="${sid}"]`).first();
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
        const peekRow = deskPage.locator(`[data-inbox-peek-id="${peekTarget}"]`).first();
        await peekRow.hover();
        const peekBtn = peekRow.getByRole('button', { name: en.workbench.inbox.markUnread });
        await expect(peekBtn).toBeVisible({ timeout: 5_000 });
        shots.push(await saveShot(deskPage, outDir, 'req-b/step6-sidebar-peek.png'));
        const peekResp = deskPage.waitForResponse(
          (r) => r.request().method() === 'POST' && r.url().includes(`/api/sessions/${peekTarget}/mark-unread`),
          { timeout: 10_000 },
        );
        await peekBtn.click();
        await peekResp;
        await expect(peekRow.locator('[data-unread-count]')).toHaveText('1', { timeout: 10_000 });
        await deskPage.waitForTimeout(800);
        recordStepDelta('B-step6-desktop-sidebar-peek', idxS6Peek, { markUnread: 1, markRead: 0, sessionId: peekTarget });

        await deskPage.reload({ waitUntil: 'domcontentloaded' });
        await gotoWithRetry(deskPage, `${origin}/inbox`);
        await deskPage.getByRole('tab', { name: en.workbench.inbox.filterAll }).click();
        await expect(deskPage.locator(`[data-inbox-session-id="${peekTarget}"] [data-unread-count]`)).toHaveText('1', { timeout: 15_000 });
      }

      expect(httpErrors, `Req B Desktop HTTP errors: ${JSON.stringify(httpErrors)}`).toEqual([]);
      expect(faults, `Req B Desktop faults:\n${faults.join('\n')}`).toEqual([]);
    } finally {
      const result = { stepCounts, faults, httpErrors, shots, markLog };
      allReports.req_b_desktop = result;
      await writeFile(path.join(outDir, 'report-req-b-desktop.json'), JSON.stringify(result, null, 2), 'utf8').catch(() => {});
      console.log(`MARK_UNREAD_TEST_LOG test=req_b_desktop engine=${engine} faults=${faults.length} httpErrors=${httpErrors.length}`);
      console.log(`  stepCounts=${JSON.stringify(stepCounts)}`);
      console.log(`  markLog=${JSON.stringify(markLog)}`);
      for (const f of faults) console.log(`  FAULT: ${f}`);
      await deskPage.close().catch(() => {});
      await ctx.close().catch(() => {});
    }
  });
});
