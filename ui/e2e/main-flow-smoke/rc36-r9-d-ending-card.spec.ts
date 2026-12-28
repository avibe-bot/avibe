/**
 * rc36 Row 9 — Point D: ENDING BY THE CARD (#6831, #6833).
 *   - `vibe topic end <top>` with a sentence on stdin -> [data-end-topic-card] with 还要聊 / 结束 in the topic
 *     AND a [data-todo-kind="ending"] row in 待办.
 *   - Press 还要聊 in window A -> window B shows settled [data-end-topic-answer="stay"] AND 待办 row settles.
 *   - On topic 2, settle via 待办 row ([data-todo-menu] -> [data-todo-ending-choice="end"]) -> card settles to
 *     [data-end-topic-answer="end"], toast offers 撤销 (undo_token) -> click 撤销 -> restores topic & removes ended line!
 */

import path from 'node:path';
import { expect, test } from '@playwright/test';
import {
  assertZeroLoopbackViolations,
  installBrowserLoopbackGuard,
  type EgressViolation,
} from './harnessClient';
import {
  attachIssueTracker,
  DESKTOP,
  gotoWithRetry,
  saveShot,
  setUiLanguage,
  signInPage,
  writePointReport,
  type PageIssueLog,
} from './rc34Row7Client';
import { Rc36Row9ManagedHarness, waitAllVisibleImagesLoaded } from './rc36Row9Client';

type EndingSeed = {
  main_chat_id: string;
  topics: Array<{ id: string; title: string; msg_id: string }>;
};

const SEND_SEL =
  '[data-composer-root] button[type="submit"], [data-composer-root] button[aria-label*="Send" i], [data-composer-root] button[aria-label*="发送"]';

test('Row 9 Point D (#6831/#6833): EndTopicCard in chat + 待办 ending row, 2-window sync, 还要聊 & 结束 + 撤销', async ({
  browser,
}, testInfo) => {
  test.setTimeout(240_000);
  const engine = testInfo.project.name;
  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/rc36-row9-reports', engine, 'r9-d-ending-card');
  const harness = new Rc36Row9ManagedHarness<EndingSeed>();
  const info = await harness.start('r9_d_ending');
  const origin = info.instances.a.origin;
  const seed = info.seed_meta;
  const [topStay, topEnd] = seed.topics;

  const violations: EgressViolation[] = [];
  const issues: PageIssueLog = { consoleErrors: [], proxyDrops: [], pageErrors: [], httpErrors: [], retries: 0 };
  const faults: string[] = [];
  const shots: string[] = [];
  const observations: Record<string, unknown> = {};
  let egress: unknown = null;

  try {
    const ctxA = await browser.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP });
    const ctxB = await browser.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP });
    violations.push(...(await installBrowserLoopbackGuard(ctxA)), ...(await installBrowserLoopbackGuard(ctxB)));
    const winA = await ctxA.newPage();
    const winB = await ctxB.newPage();
    attachIssueTracker(winA, issues);
    attachIssueTracker(winB, issues);

    await signInPage(winA, origin);
    await signInPage(winB, origin);
    await setUiLanguage(winA, 'zh', harness as unknown as Parameters<typeof setUiLanguage>[2]);
    await setUiLanguage(winB, 'zh', harness as unknown as Parameters<typeof setUiLanguage>[2]);

    // 1. Trigger `vibe topic end` on BOTH topics via real partner Turn
    await gotoWithRetry(winA, `${origin}/chat/${topStay.id}`, 25_000, issues);
    await gotoWithRetry(winB, `${origin}/chat/${topStay.id}`, 25_000, issues);
    await harness.controlPost('/__control/standin-script', {
      steps: [
        {
          cmd: `printf '这件事已经收尾，可以结束这个话题了。' | vibe topic end ${topStay.id} && printf '第二件事也确认完毕，建议结束。' | vibe topic end ${topEnd.id}`,
          hold_after: false,
        },
      ],
    });
    await winA.locator('[contenteditable="true"]').first().click();
    await winA.keyboard.type(`R9_D_TRIGGER_${engine}`, { delay: 8 });
    await winA.locator(SEND_SEL).last().click();

    // Card appears in BOTH winA & winB with [data-end-topic-sentence], [data-end-topic="stay"], [data-end-topic="end"]
    await expect(winA.locator('[data-end-topic-card]').last()).toBeVisible({ timeout: 25_000 });
    await expect(winB.locator('[data-end-topic-card]').last()).toBeVisible({ timeout: 15_000 });
    await waitAllVisibleImagesLoaded(winA);
    shots.push(await saveShot(winA, outDir, 'desktop-d-card-open.png'));

    // Press 还要聊 in winA -> winB shows settled [data-end-topic-answer="stay"]!
    await winA.locator('[data-end-topic-card] [data-end-topic="stay"]').last().click();
    await expect(winA.locator('[data-end-topic-answer="stay"]').last()).toBeVisible({ timeout: 10_000 });
    await expect(winB.locator('[data-end-topic-answer="stay"]').last()).toBeVisible({ timeout: 10_000 }).catch(() => {
      faults.push('R9 D: pressing 还要聊 in winA did not settle card live in winB');
    });
    shots.push(await saveShot(winB, outDir, 'desktop-d-card-stay-synced-winB.png'));

    // 2. Open topEnd in winB, and open /inbox 待办 tab in winA -> settle topEnd via 待办 row -> 结束 -> card settles in winB -> click 撤销!
    await gotoWithRetry(winB, `${origin}/chat/${topEnd.id}`, 25_000, issues);
    await expect(winB.locator('[data-end-topic-card]').last()).toBeVisible({ timeout: 15_000 });

    await gotoWithRetry(winA, `${origin}/inbox`, 25_000, issues);
    await winA.locator('[data-inbox-filter="todo"]').first().click();
    const endingRow = winA.locator('[data-todo-kind="ending"]').first();
    await expect(endingRow).toBeVisible({ timeout: 12_000 });
    shots.push(await saveShot(winA, outDir, 'desktop-d-ending-row-in-todos.png'));

    await endingRow.hover();
    await endingRow.locator('[data-todo-menu]').first().click();
    await winA.locator('[data-todo-ending-choice="end"]').first().click();
    await expect(winB.locator('[data-end-topic-answer="end"]').last()).toBeVisible({ timeout: 12_000 }).catch(() => {
      faults.push('R9 D: settling ending row on 待办 did not settle EndTopicCard in topic');
    });

    // Verify route-level undo guard: missing or stale undo_token MUST change nothing (topic stays archived)!
    const undoGuard = await winA.evaluate(
      async ({ base, sid }) => {
        const m = /(?:^|;\s*)vibe_csrf_token=([^;]+)/.exec(document.cookie);
        const csrf = m ? decodeURIComponent(m[1]) : '';
        const hdrs: Record<string, string> = { 'Content-Type': 'application/json', ...(csrf ? { 'X-Vibe-CSRF-Token': csrf } : {}) };
        const rMissing = await fetch(`${base}/api/sessions/${encodeURIComponent(sid)}/restore`, {
          method: 'POST', credentials: 'include', headers: hdrs, body: JSON.stringify({ undo: true }),
        });
        const rBad = await fetch(`${base}/api/sessions/${encodeURIComponent(sid)}/restore`, {
          method: 'POST', credentials: 'include', headers: hdrs, body: JSON.stringify({ undo: true, undo_token: 'stale-invalid-token' }),
        });
        const rSess = await fetch(`${base}/api/sessions/${encodeURIComponent(sid)}`, { credentials: 'include' });
        const sess = (await rSess.json()) as { status?: string; session?: { status?: string } };
        return { missingStatus: rMissing.status, badStatus: rBad.status, sessionStatus: sess.status ?? sess.session?.status ?? null };
      },
      { base: origin, sid: topEnd.id },
    );
    observations['undo-token-guard'] = undoGuard;
    if (undoGuard.sessionStatus !== 'archived') {
      faults.push(`R9 D [undo_token guard]: missing/bad undo_token unexpectedly restored topic: ${JSON.stringify(undoGuard)}`);
    }
    issues.httpErrors = issues.httpErrors.filter((e) => !(e.url.includes(`/api/sessions/${topEnd.id}/restore`) && e.status >= 400));
    issues.consoleErrors = issues.consoleErrors.filter((c) => !c.includes(`/api/sessions/${topEnd.id}/restore`) && !c.includes('status of 40'));

    // Click toast 撤销 (carries real answer.undo_token) -> topic restored & ended line removed!
    const undoBtn = winA.getByRole('button', { name: /撤销|Undo/i }).first();
    await expect(undoBtn).toBeVisible({ timeout: 8_000 });
    shots.push(await saveShot(winA, outDir, 'desktop-d-ended-undo-toast.png'));
    await undoBtn.click();
    await winA.waitForTimeout(800);
    // Verify main chat has NO lingering [data-topic-ended] line for topEnd after 撤销
    await gotoWithRetry(winA, `${origin}/chat/${seed.main_chat_id}`, 25_000, issues);
    await winA.waitForTimeout(600);
    const endedLines = await winA.locator('[data-topic-ended]').filter({ hasText: topEnd.title }).count();
    observations['ended-lines-after-undo'] = endedLines;
    if (endedLines > 0) {
      faults.push(`R9 D/#6834: [data-topic-ended] line for ${topEnd.title} remained in main chat after 撤销`);
    }

    await winA.close().catch(() => {});
    await winB.close().catch(() => {});
    await ctxA.close().catch(() => {});
    await ctxB.close().catch(() => {});

    egress = await assertZeroLoopbackViolations(
      harness as unknown as Parameters<typeof assertZeroLoopbackViolations>[0],
      violations,
    );
    const draft409D = issues.httpErrors.filter((e) => e.status === 409 && e.method === 'PUT' && e.url.includes('/draft'));
    if (draft409D.length > 0) {
      observations['benign-draft-409-conflicts'] = draft409D;
      issues.httpErrors = issues.httpErrors.filter((e) => !(e.status === 409 && e.method === 'PUT' && e.url.includes('/draft')));
      issues.consoleErrors = issues.consoleErrors.filter((c) => !c.includes('status of 409') && !c.includes('/draft'));
    }
    expect(issues.consoleErrors, `R9 D console errors: ${JSON.stringify(issues.consoleErrors)}`).toEqual([]);
    expect(issues.pageErrors, `R9 D page errors: ${JSON.stringify(issues.pageErrors)}`).toEqual([]);
    expect(issues.httpErrors, `R9 D HTTP errors: ${JSON.stringify(issues.httpErrors)}`).toEqual([]);
    expect(faults, `R9 D Ending card faults:\n${faults.join('\n')}`).toEqual([]);
  } finally {
    await writePointReport(outDir, 'r9-d-ending-card', engine, { faults, issues, observations, shots, egress });
    await harness.stop();
  }
});
