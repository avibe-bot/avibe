/**
 * rc34 Row 7 — Point 3: Waits /harness with 6 pages (174 rows in run_definitions).
 *
 * Verifies on Chromium & WebKit:
 *   - At 1280x800 and 390x844: on opening /harness, EXACTLY ONE GET /api/harness/waits?...page=1
 *     (NEW on rc34 at 1280 in Chromium; WebKit reads 1 page on rc33 too).
 *   - Order & counts match the service's own GET /api/harness/waits?page=1&limit=30 response.
 *   - Scrolling the scroll shell to the bottom triggers page=2.
 *   - Over 30s with an ordinary chat answering twice (real fake_claude turns without a definition_id):
 *     ZERO GET /api/harness/waits refreshes (NEW on rc34).
 *   - Triggering a real Task Run (POST /api/harness/tasks/task_001/run, WITH definition_id):
 *     GET /api/harness/waits IS read again!
 */

import path from 'node:path';
import { expect, test, type Page } from '@playwright/test';
import {
  assertZeroLoopbackViolations,
  installBrowserLoopbackGuard,
  type EgressViolation,
} from './harnessClient';
import {
  attachIssueTracker,
  DESKTOP,
  gotoWithRetry,
  PHONE,
  Rc34Row7ManagedHarness,
  saveShot,
  signInPage,
  writePointReport,
  type PageIssueLog,
} from './rc34Row7Client';

type WaitsSeed = {
  ordinary_chat: string;
  task_count: number;
  trigger_task_id: string;
};

type WaitsReq = { ts: number; url: string; page: number; status: number };

function trackWaitsGets(page: Page, log: WaitsReq[]): void {
  page.on('response', (res) => {
    const req = res.request();
    if (req.method() !== 'GET') return;
    const u = new URL(res.url());
    if (u.pathname !== '/api/harness/waits') return;
    const pageNum = Number(u.searchParams.get('page') ?? '1');
    log.push({ ts: Date.now(), url: res.url(), page: pageNum, status: res.status() });
  });
}

async function scrollWaitsShellToBottom(page: Page): Promise<void> {
  await page.evaluate(() => {
    const candidates = [
      document.querySelector('[data-app-scroll-shell]'),
      document.querySelector('main'),
      document.scrollingElement,
    ].filter((el): el is HTMLElement => Boolean(el));
    // Also find any scrollable ancestor of the first wait row
    const firstRow = document.querySelector('[data-wait-row]') as HTMLElement | null;
    let cur = firstRow?.parentElement ?? null;
    while (cur) {
      const style = window.getComputedStyle(cur);
      if ((style.overflowY === 'auto' || style.overflowY === 'scroll') && cur.scrollHeight > cur.clientHeight + 20) {
        candidates.unshift(cur);
      }
      cur = cur.parentElement;
    }
    for (const el of candidates) {
      if (el.scrollHeight > el.clientHeight + 20) {
        el.scrollTop = el.scrollHeight;
      }
    }
  });
}

test('Row 7 Point 3: Waits 6-page pagination (1280 & 390), silence on ordinary runs, refresh on task run', async ({
  browser,
}, testInfo) => {
  const engine = testInfo.project.name;
  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/rc34-row7-reports', engine, 'p3-waits');
  const harness = new Rc34Row7ManagedHarness<WaitsSeed>();
  const info = await harness.start('waits');
  const origin = info.instances.a.origin;
  const seed = info.seed_meta;

  const violations: EgressViolation[] = [];
  const issues: PageIssueLog = { consoleErrors: [], proxyDrops: [], pageErrors: [], httpErrors: [] };
  const faults: string[] = [];
  const shots: string[] = [];
  const telemetry: Record<string, unknown> = {};

  let egress: unknown = null;
  try {
    // --- A: Phone 390x844 FIRST (clean idle service; navigate via SPA after shell+SSE are connected so onConnected doesn't double-fetch page 1) ---
    const ctxPhone = await browser.newContext({ ignoreHTTPSErrors: true, viewport: PHONE, hasTouch: true });
    violations.push(...(await installBrowserLoopbackGuard(ctxPhone)));
    const phone = await ctxPhone.newPage();
    attachIssueTracker(phone, issues);
    await signInPage(phone, origin);
    await gotoWithRetry(phone, `${origin}/contacts`);
    await phone.waitForLoadState('networkidle', { timeout: 6_000 }).catch(() => {});
    await phone.waitForTimeout(1_000);

    const phoneGets: WaitsReq[] = [];
    trackWaitsGets(phone, phoneGets);
    await phone.evaluate(() => {
      window.history.pushState({}, '', '/harness');
      window.dispatchEvent(new PopStateEvent('popstate'));
    });
    await expect(phone.locator('[data-wait-row]').first()).toBeVisible({ timeout: 15_000 });
    await phone.waitForTimeout(2_000);
    shots.push(await saveShot(phone, outDir, 'phone-waits-open.png'));

    const phoneInitialPages = phoneGets.map((g) => g.page);
    telemetry.phoneInitialPages = phoneInitialPages;
    if (phoneInitialPages.length !== 1 || phoneInitialPages[0] !== 1) {
      faults.push(`P3 [phone/390]: expected exactly ONE GET /api/harness/waits?page=1 on open, got pages=${JSON.stringify(phoneInitialPages)}`);
    }

    const beforePhoneScroll = phoneGets.length;
    await scrollWaitsShellToBottom(phone);
    await expect
      .poll(() => phoneGets.slice(beforePhoneScroll).some((g) => g.page === 2), { timeout: 10_000 })
      .toBe(true)
      .catch(() => {
        faults.push(`P3 [phone/390]: scrolling to bottom did not request page=2 (gets=${JSON.stringify(phoneGets.slice(beforePhoneScroll))})`);
      });
    telemetry.phoneAfterScrollPages = phoneGets.slice(beforePhoneScroll).map((g) => g.page);

    await phone.close().catch(() => {});
    await ctxPhone.close().catch(() => {});

    // --- B: Desktop 1280x800 (open via SPA after shell+SSE connected -> scroll page 2 -> 30s silence on 2 ordinary runs -> refresh on task run) ---
    const ctxDesk = await browser.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP });
    violations.push(...(await installBrowserLoopbackGuard(ctxDesk)));
    const desk = await ctxDesk.newPage();
    attachIssueTracker(desk, issues);
    await signInPage(desk, origin);
    await gotoWithRetry(desk, `${origin}/contacts`);
    await desk.waitForLoadState('networkidle', { timeout: 6_000 }).catch(() => {});
    await desk.waitForTimeout(1_000);

    const deskGets: WaitsReq[] = [];
    trackWaitsGets(desk, deskGets);

    await desk.evaluate(() => {
      window.history.pushState({}, '', '/harness');
      window.dispatchEvent(new PopStateEvent('popstate'));
    });
    await expect(desk.locator('[data-wait-row]').first()).toBeVisible({ timeout: 15_000 });
    await desk.waitForTimeout(2_000);
    shots.push(await saveShot(desk, outDir, 'desktop-waits-open.png'));

    const deskInitialPages = deskGets.map((g) => g.page);
    telemetry.desktopInitialPages = deskInitialPages;
    if (deskInitialPages.length !== 1 || deskInitialPages[0] !== 1) {
      faults.push(`P3 [desktop/1280] [NEW on rc34 Chromium]: expected exactly ONE GET /api/harness/waits?page=1 on open, got pages=${JSON.stringify(deskInitialPages)}`);
    }

    // Verify order & counts match direct service response (excluding this direct fetch from deskGets)
    const apiPage1 = await desk.evaluate(async (base) => {
      const r = await fetch(`${base}/api/harness/waits?group=waiting&page=1&limit=30`, { credentials: 'include' });
      return (await r.json()) as { total: number; counts: { waiting: number }; waits: Array<{ id: string; kind: string }> };
    }, origin);
    const domRowKeys = await desk.locator('[data-wait-row]').evaluateAll((els) =>
      els.map((el) => el.getAttribute('data-wait-row') ?? ''),
    );
    const expectedFirst5 = apiPage1.waits.slice(0, 5).map((w) => `${w.kind}:${w.id}`);
    telemetry.serviceCounts = apiPage1.counts;
    telemetry.serviceTotal = apiPage1.total;
    telemetry.first5Match = JSON.stringify(domRowKeys.slice(0, 5)) === JSON.stringify(expectedFirst5);
    if (apiPage1.total < 174 || domRowKeys.length < 30 || !telemetry.first5Match) {
      faults.push(`P3 [desktop]: counts/order mismatch (total=${apiPage1.total}, domRows=${domRowKeys.length}, expectedFirst5=${JSON.stringify(expectedFirst5)}, got=${JSON.stringify(domRowKeys.slice(0, 5))})`);
    }

    // Scroll to bottom -> page 2 loads
    const beforeScrollLen = deskGets.length;
    await scrollWaitsShellToBottom(desk);
    await expect
      .poll(() => deskGets.slice(beforeScrollLen).some((g) => g.page === 2), { timeout: 10_000 })
      .toBe(true)
      .catch(() => {
        faults.push(`P3 [desktop]: scrolling to bottom did not request page=2 (gets=${JSON.stringify(deskGets.slice(beforeScrollLen))})`);
      });
    telemetry.desktopAfterScrollPages = deskGets.slice(beforeScrollLen).map((g) => g.page);
    await desk.waitForTimeout(500);

    // 30s silence check while ordinary chat answers TWICE (no definition_id -> 0 waits refreshes!)
    const beforeSilenceLen = deskGets.length;
    const silenceStart = Date.now();
    await harness.controlPost('/__control/trigger-reply', { session_id: seed.ordinary_chat, text: 'SMOKE_PROBE_SILENCE_1' });
    await desk.waitForTimeout(12_000);
    await harness.controlPost('/__control/trigger-reply', { session_id: seed.ordinary_chat, text: 'SMOKE_PROBE_SILENCE_2' });
    const remaining = Math.max(0, 30_500 - (Date.now() - silenceStart));
    if (remaining > 0) await desk.waitForTimeout(remaining);

    const ordMsgs = await desk.evaluate(async ({ base, sid }) => {
      const r = await fetch(`${base}/api/sessions/${sid}/messages`, { credentials: 'include' });
      const d = (await r.json()) as { messages: Array<{ author: string; text: string }> };
      return d.messages.filter((m) => m.author === 'agent').map((m) => m.text);
    }, { base: origin, sid: seed.ordinary_chat });
    telemetry.ordinaryAgentReplies = ordMsgs;
    if (ordMsgs.filter((t) => t.includes('SMOKE_AGENT_REPLY')).length < 2) {
      faults.push(`P3 [silence]: ordinary chat did not produce 2 real agent replies (got ${JSON.stringify(ordMsgs)})`);
    }

    const silenceGets = deskGets.slice(beforeSilenceLen);
    telemetry.silenceWaitsGets = silenceGets;
    if (silenceGets.length > 0) {
      faults.push(`P3 [silence] [NEW on rc34]: expected 0 GET /api/harness/waits during 30s with 2 ordinary chat runs, got ${silenceGets.length} (${JSON.stringify(silenceGets)})`);
    }

    // Trigger 1 real Task Run (WITH definition_id) -> GET /api/harness/waits IS read again!
    const beforeTaskRunLen = deskGets.length;
    const taskTriggerStatus = await desk.evaluate(async ({ base, tid }) => {
      const m = /(?:^|;\s*)vibe_csrf_token=([^;]+)/.exec(document.cookie);
      const csrf = m ? decodeURIComponent(m[1]) : '';
      const r = await fetch(`${base}/api/harness/tasks/${encodeURIComponent(tid)}/run`, {
        method: 'POST',
        credentials: 'include',
        headers: {
          'Content-Type': 'application/json',
          ...(csrf ? { 'X-Vibe-CSRF-Token': csrf } : {}),
        },
        body: '{}',
      });
      return r.status;
    }, { base: origin, tid: seed.trigger_task_id });
    telemetry.taskTriggerStatus = taskTriggerStatus;
    if (taskTriggerStatus >= 400) {
      faults.push(`P3 [task-run]: POST /api/harness/tasks/${seed.trigger_task_id}/run returned HTTP ${taskTriggerStatus}`);
    } else {
      await expect
        .poll(() => deskGets.slice(beforeTaskRunLen).length, { timeout: 15_000 })
        .toBeGreaterThan(0)
        .catch(() => {
          faults.push('P3 [task-run]: triggering a real Task Run did not refresh GET /api/harness/waits');
        });
    }
    telemetry.afterTaskRunWaitsGets = deskGets.slice(beforeTaskRunLen).map((g) => g.page);

    await desk.close().catch(() => {});
    await ctxDesk.close().catch(() => {});

    egress = await assertZeroLoopbackViolations(
      harness as unknown as Parameters<typeof assertZeroLoopbackViolations>[0],
      violations,
    );
    expect(issues.consoleErrors, `P3 console errors: ${JSON.stringify(issues.consoleErrors)}`).toEqual([]);
    expect(issues.pageErrors, `P3 page errors: ${JSON.stringify(issues.pageErrors)}`).toEqual([]);
    expect(issues.httpErrors, `P3 HTTP errors: ${JSON.stringify(issues.httpErrors)}`).toEqual([]);
    expect(faults, `P3 Waits faults:\n${faults.join('\n')}`).toEqual([]);
  } finally {
    await writePointReport(outDir, 'p3-waits', engine, { faults, issues, telemetry, shots, egress });
    await harness.stop();
  }
});
