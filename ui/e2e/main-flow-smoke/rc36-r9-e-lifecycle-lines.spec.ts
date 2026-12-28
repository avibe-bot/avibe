/**
 * rc36 Row 9 — Point E: WHO OPENED, WHO ENDED (#6834).
 *   - One quiet line in partner's main chat for `+` (on first words), for partner `vibe topic new`, for 结束.
 *   - NONE for an empty topic thrown away.
 *   - 撤销 takes the ended line back live.
 *   - Zero unread & zero ring on main chat for lifecycle lines.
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
import { Rc36Row9ManagedHarness, saveDiagnosticBundle, waitAllVisibleImagesLoaded } from './rc36Row9Client';

const SEND_SEL =
  '[data-composer-root] button[type="submit"], [data-composer-root] button[aria-label*="Send" i], [data-composer-root] button[aria-label*="发送"]';

test('Row 9 Point E (#6834): Quiet opened/ended lines in main chat (+, empty discarded, partner CLI, end, undo, no unread)', async ({
  browser,
}, testInfo) => {
  test.setTimeout(240_000);
  const engine = testInfo.project.name;
  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/rc36-row9-reports', engine, 'r9-e-lifecycle-lines');
  const harness = new Rc36Row9ManagedHarness<{ main_chat_id: string }>();
  const info = await harness.start('r9_e_lifecycle');
  const origin = info.instances.a.origin;

  const violations: EgressViolation[] = [];
  const issues: PageIssueLog = { consoleErrors: [], proxyDrops: [], pageErrors: [], httpErrors: [], retries: 0 };
  const faults: string[] = [];
  const shots: string[] = [];
  const observations: Record<string, unknown> = {};
  let egress: unknown = null;

  try {
    const ctx = await browser.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP });
    violations.push(...(await installBrowserLoopbackGuard(ctx)));
    const page = await ctx.newPage();
    attachIssueTracker(page, issues);
    await signInPage(page, origin);
    await setUiLanguage(page, 'zh', harness as unknown as Parameters<typeof setUiLanguage>[2]);

    // 1. Open new topic with Vibey via /contacts/main -> 新话题, leave EMPTY and go back -> NO opened line in ses_main!
    await gotoWithRetry(page, `${origin}/contacts/main`, 25_000, issues);
    await page.locator('main').getByRole('link', { name: '新话题' }).first().click();
    await page.waitForURL((u) => u.pathname.startsWith('/chat/'), { timeout: 10_000 });
    await gotoWithRetry(page, `${origin}/chat/ses_main`, 25_000, issues);
    await page.waitForTimeout(600);
    const openedAfterEmpty = await page.locator('[data-topic-opened]').count();
    observations['opened-after-empty-discard'] = openedAfterEmpty;
    if (openedAfterEmpty !== 0) {
      faults.push(`R9 E: empty discarded topic left ${openedAfterEmpty} [data-topic-opened] line(s) in ses_main`);
    }

    // 2. Open new topic with Vibey & send FIRST words -> one quiet opened line in ses_main (`你开了话题`), 0 unread!
    await gotoWithRetry(page, `${origin}/contacts/main`, 25_000, issues);
    await page.locator('main').getByRole('link', { name: '新话题' }).first().click();
    await page.waitForURL((u) => u.pathname.startsWith('/chat/top'), { timeout: 10_000 });
    const userTopicId = new URL(page.url()).pathname.replace('/chat/', '');
    const reqsBeforeE1 = (await harness.controlGet<{ requests: unknown[] }>('/__control/standin-requests')).requests.length;
    await page.locator('[contenteditable="true"]').first().click();
    await page.keyboard.type(`R9_E_FIRST_WORDS_${engine}`, { delay: 10 });
    await page.locator(SEND_SEL).last().click();
    await expect(page.locator('[data-own-bubble], [data-message-bubble]').filter({ hasText: `R9_E_FIRST_WORDS_${engine}` }).first()).toBeVisible({ timeout: 25_000 });
    await expect(page.locator('[contenteditable="true"]').first()).toHaveText(/^\s*$/, { timeout: 6_000 });
    await expect.poll(
      async () => (await harness.controlGet<{ requests: unknown[] }>('/__control/standin-requests')).requests.length,
      { timeout: 25_000 },
    ).toBeGreaterThan(reqsBeforeE1);
    await page.waitForTimeout(600);
    // Gate deputy check: composer MUST stay empty after reload!
    await page.reload({ waitUntil: 'domcontentloaded' });
    await expect(page.locator('[contenteditable="true"]').first()).toBeVisible({ timeout: 15_000 });
    const composerAfterReloadE = (await page.locator('[contenteditable="true"]').first().innerText()).trim();
    observations['e-composer-after-reload'] = composerAfterReloadE;
    if (composerAfterReloadE !== '') {
      faults.push(`R9 E [draft after reload]: sent words came back into composer: ${JSON.stringify(composerAfterReloadE)}`);
    }

    await gotoWithRetry(page, `${origin}/chat/ses_main`, 25_000, issues);
    await expect(page.locator('[data-topic-opened]').first()).toBeVisible({ timeout: 12_000 });
    const userOpenedText = await page.locator('[data-topic-opened]').last().innerText();
    observations['user-opened-line'] = userOpenedText;

    // 3. Partner opens a topic via `vibe topic new` -> one quiet opened line (`歪比开了话题`)
    await harness.controlPost('/__control/standin-script', {
      steps: [{ cmd: `printf 'Partner opened topic body' | vibe topic new --title 'Partner Opened Topic'`, hold_after: false }],
    });
    await page.locator('[contenteditable="true"]').first().click();
    await page.keyboard.type(`R9_E_PARTNER_NEW_${engine}`, { delay: 8 });
    await page.locator(SEND_SEL).last().click();
    await expect(page.locator('[data-topic-opened]').filter({ hasText: 'Partner Opened Topic' }).first()).toBeVisible({ timeout: 25_000 });
    await waitAllVisibleImagesLoaded(page);
    shots.push(await saveShot(page, outDir, 'desktop-e-opened-lines.png'));

    // 4. Wait for Partner Opened Topic row to settle in sidebar so FLIP layout doesn't shift mid-click,
    //    then end userTopicId from sidebar ⋯ menu -> [data-topic-ended] line appears in ses_main -> click 撤销!
    await expect(page.locator('aside').filter({ hasText: 'Partner Opened Topic' })).toBeVisible({ timeout: 15_000 });
    await page.waitForTimeout(400);
    const sideRow = page.locator(`aside [data-flip-id="${userTopicId}"]`).first();
    await expect(sideRow).toBeVisible({ timeout: 12_000 });
    await sideRow.hover();
    const ellipsisBtn = sideRow.locator('[data-topic-ellipsis-slot] button, button[aria-haspopup]').first();
    await expect(ellipsisBtn).toBeVisible({ timeout: 8_000 });
    await ellipsisBtn.click();
    await expect(page.locator('[data-topic-action="archive"]').first()).toBeVisible({ timeout: 8_000 });
    await page.locator('[data-topic-action="archive"]').first().click();
    await expect(page.locator('[data-topic-ended]').first()).toBeVisible({ timeout: 10_000 });
    shots.push(await saveShot(page, outDir, 'desktop-e-ended-line.png'));
    const undoBtn = page.getByRole('button', { name: /撤销|Undo/i }).first();
    await expect(undoBtn).toBeVisible({ timeout: 8_000 });
    await undoBtn.click();
    await expect(page.locator('[data-topic-ended]')).toHaveCount(0, { timeout: 10_000 }).catch(() => {
      faults.push('R9 E: 撤销 did not remove [data-topic-ended] line live from ses_main');
    });

    // Check ses_main has 0 unread count in /api/inbox
    const inbox = await page.evaluate(async (base) => (await fetch(`${base}/api/inbox?platform=avibe&limit=30`, { credentials: 'include' })).json(), origin);
    observations['ses-main-unread-after-lifecycle'] = (inbox as { unread_by_session?: Record<string, number> }).unread_by_session?.ses_main ?? 0;
    if (((inbox as { unread_by_session?: Record<string, number> }).unread_by_session?.ses_main ?? 0) !== 0) {
      faults.push(`R9 E: lifecycle lines caused unread count on ses_main: ${JSON.stringify(observations['ses-main-unread-after-lifecycle'])}`);
    }

    await page.close().catch(() => {});
    await ctx.close().catch(() => {});
    egress = await assertZeroLoopbackViolations(
      harness as unknown as Parameters<typeof assertZeroLoopbackViolations>[0],
      violations,
    );
    observations['draft-conflict-409-count'] = issues.draftConflict409s?.length ?? 0;
    expect(issues.consoleErrors, `R9 E console errors: ${JSON.stringify(issues.consoleErrors)}`).toEqual([]);
    expect(issues.pageErrors, `R9 E page errors: ${JSON.stringify(issues.pageErrors)}`).toEqual([]);
    expect(issues.httpErrors, `R9 E HTTP errors: ${JSON.stringify(issues.httpErrors)}`).toEqual([]);
    expect(faults, `R9 E Lifecycle lines faults:\n${faults.join('\n')}`).toEqual([]);
  } finally {
    await saveDiagnosticBundle(harness, outDir);
    await writePointReport(outDir, 'r9-e-lifecycle-lines', engine, { faults, issues, observations, shots, egress });
    await harness.stop();
  }
});
