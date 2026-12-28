/**
 * rc37 Row 5 — Point F: THE WAY BACK AND UP
 *   rc37 (15dc83a57e) -> rc36 (ff34b87f42) -> rc37 (15dc83a57e)
 *   on the EXACT SAME AVIBE_HOME/SQLite DB, NEVER an alembic downgrade (0158 adds four empty tables).
 *
 * Seeded in Phase 1 (rc37, paired binding via real reconcile_instance_binding):
 *   - 2 partner to-dos (`WAYBACK37_TODO_1`, `WAYBACK37_TODO_2`)
 *   - 2 private 收藏 of DIFFERENT age (older first, sleep 1.5s, newer second) so `/search` [data-kept] order is strictly [newer, older]
 *   - 1 decided EndTopicCard (`还要聊`) and 1 open EndTopicCard
 *
 * Phase 2 (rc36 ff34b87f42, NO alembic downgrade):
 *   - `/inbox` 待办, `/search` 收藏, `/contacts`, both topic chats open with ZERO errors
 *   - Everything as rc36 knows it: all 3 open to-dos (2 explicit + 1 open card), both 收藏 in exact order, decided card & open card intact
 *
 * Phase 3 (back up to rc37 15dc83a57e):
 *   - Identical to-do count & items (nothing twice), identical 收藏 order [newer, older], decided card & open card intact, 0 errors.
 */

import { readFile, writeFile } from 'node:fs/promises';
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

type Wayback37Manifest = {
  main_chat_id: string;
  top_decided_id: string;
  top_open_id: string;
  kept_older_msg_id: string;
  kept_newer_msg_id: string;
  kept_order: string[];
  todo_open_count: number;
  todo_ids: string[];
};

const SEND_SEL =
  '[data-composer-root] button[type="submit"], [data-composer-root] button[aria-label*="Send" i], [data-composer-root] button[aria-label*="发送"]';

test('Row 5 Point F: Way back and up (rc37 -> rc36 -> rc37, NO alembic downgrade)', async ({ browser }, testInfo) => {
  test.setTimeout(240_000);
  const phase = (process.env.RC37_F_PHASE || 'seed_rc37') as 'seed_rc37' | 'check_rc36' | 'check_rc37_up';
  const sharedHome = process.env.RC37_F_HOME || '/tmp/avibe-rc37-wayback-home';
  const manifestPath = path.join(sharedHome, 'r5-f-manifest.json');
  const engine = testInfo.project.name;
  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/rc37-row5-reports', engine, `r5-f-${phase}`);

  const harness = new Rc36Row9ManagedHarness<{
    main_chat_id?: string;
    topics?: Array<{ id: string; title: string; msg_id: string }>;
  }>();
  const info = await harness.start('r9_f_wayback', {
    existingAvibeHome: sharedHome,
    preserveState: phase !== 'seed_rc37',
  });
  const origin = info.instances.a.origin;

  const violations: EgressViolation[] = [];
  const issues: PageIssueLog = { consoleErrors: [], proxyDrops: [], pageErrors: [], httpErrors: [], retries: 0 };
  const faults: string[] = [];
  const shots: string[] = [];
  const observations: Record<string, unknown> = { phase, sharedHome };
  let egress: unknown = null;

  try {
    const ctx = await browser.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP });
    violations.push(...(await installBrowserLoopbackGuard(ctx)));
    const page = await ctx.newPage();
    attachIssueTracker(page, issues);
    await signInPage(page, origin);
    await setUiLanguage(page, 'zh', harness as unknown as Parameters<typeof setUiLanguage>[2]);

    if (phase === 'seed_rc37') {
      const [topDecided, topOpen] = info.seed_meta.topics!;

      // 1. Seed TWO partner to-dos from ses_main
      await gotoWithRetry(page, `${origin}/chat/ses_main`, 25_000, issues);
      await expect(page.locator('[contenteditable="true"]').first()).toBeVisible({ timeout: 15_000 });
      await harness.controlPost('/__control/standin-script', {
        steps: [
          {
            cmd: [
              `printf 'Wayback37 first todo body' | vibe send main --todo 'WAYBACK37_TODO_1' --urgent`,
              `printf 'Wayback37 second todo body' | vibe send main --todo 'WAYBACK37_TODO_2'`,
            ].join(' && '),
            hold_after: false,
          },
        ],
      });
      await page.locator('[contenteditable="true"]').first().click();
      await page.keyboard.type(`R5_F_SEED_TODOS_${engine}`, { delay: 8 });
      await page.locator(SEND_SEL).last().click();
      await expect(page.locator('[contenteditable="true"]').first()).toHaveText(/^\s*$/, { timeout: 6_000 });
      await expect(page.locator('body')).toContainText('Wayback37 second todo body', { timeout: 30_000 });

      // 2. Seed TWO EndTopicCards (1 decided 还要聊, 1 open)
      await gotoWithRetry(page, `${origin}/chat/${topDecided.id}`, 25_000, issues);
      await harness.controlPost('/__control/standin-script', {
        steps: [
          {
            cmd: `printf 'RC37 decided card sentence' | vibe topic end ${topDecided.id} && printf 'RC37 open card sentence' | vibe topic end ${topOpen.id}`,
            hold_after: false,
          },
        ],
      });
      await page.locator('[contenteditable="true"]').first().click();
      await page.keyboard.type(`R5_F_SEED_CARDS_${engine}`, { delay: 8 });
      await page.locator(SEND_SEL).last().click();
      await expect(page.locator('[data-end-topic-card]').last()).toBeVisible({ timeout: 30_000 });
      await page.locator('[data-end-topic-card] [data-end-topic="stay"]').last().click();
      await expect(page.locator('[data-end-topic-answer="stay"]').last()).toBeVisible({ timeout: 10_000 });

      // 3. Seed TWO private 收藏 of DIFFERENT age: older on topDecided.msg_id, sleep 1.5s, newer on topOpen.msg_id
      const rowOlder = page.locator(`[data-message-id="${topDecided.msg_id}"]`).first();
      await rowOlder.locator('[data-message-bubble]').first().click();
      await expect(page.locator('[data-bar-keep]').first()).toBeVisible({ timeout: 8_000 });
      await page.locator('[data-bar-keep]').first().click();
      await expect(rowOlder.locator('[data-kept-mark]').first()).toBeVisible({ timeout: 8_000 });

      await page.waitForTimeout(1_500);

      await gotoWithRetry(page, `${origin}/chat/${topOpen.id}`, 25_000, issues);
      const rowNewer = page.locator(`[data-message-id="${topOpen.msg_id}"]`).first();
      await expect(rowNewer).toBeVisible({ timeout: 12_000 });
      await rowNewer.locator('[data-message-bubble]').first().click();
      await expect(page.locator('[data-bar-keep]').first()).toBeVisible({ timeout: 8_000 });
      await page.locator('[data-bar-keep]').first().click();
      await expect(rowNewer.locator('[data-kept-mark]').first()).toBeVisible({ timeout: 8_000 });

      // 4. Record exact to-dos on /inbox 待办 and exact 收藏 order on /search
      await gotoWithRetry(page, `${origin}/inbox`, 25_000, issues);
      await page.locator('[data-inbox-filter="todo"]').first().click();
      await expect(page.locator('[data-todo]').first()).toBeVisible({ timeout: 12_000 });
      const todoIds = await page.locator('[data-todo]').evaluateAll((els) => els.map((e) => e.getAttribute('data-todo') ?? ''));
      if (todoIds.length !== 3) {
        faults.push(`R5 F [seed_rc37]: expected 3 open to-dos (2 explicit + 1 open card), got ${todoIds.length}: ${JSON.stringify(todoIds)}`);
      }
      await waitAllVisibleImagesLoaded(page);
      shots.push(await saveShot(page, outDir, 'rc37-seeded-todos.png'));

      await gotoWithRetry(page, `${origin}/search`, 25_000, issues);
      await expect(page.locator('[data-kept-list]')).toBeVisible({ timeout: 12_000 });
      const keptOrder = await page.locator('[data-kept]').evaluateAll((els) => els.map((e) => e.getAttribute('data-kept') ?? ''));
      if (keptOrder.length !== 2 || keptOrder[0] !== topOpen.msg_id || keptOrder[1] !== topDecided.msg_id) {
        faults.push(`R5 F [seed_rc37]: expected kept order [${topOpen.msg_id}, ${topDecided.msg_id}], got ${JSON.stringify(keptOrder)}`);
      }
      await waitAllVisibleImagesLoaded(page);
      shots.push(await saveShot(page, outDir, 'rc37-seeded-keeps.png'));

      const manifest: Wayback37Manifest = {
        main_chat_id: 'ses_main',
        top_decided_id: topDecided.id,
        top_open_id: topOpen.id,
        kept_older_msg_id: topDecided.msg_id,
        kept_newer_msg_id: topOpen.msg_id,
        kept_order: keptOrder,
        todo_open_count: todoIds.length,
        todo_ids: todoIds,
      };
      await writeFile(manifestPath, JSON.stringify(manifest, null, 2), 'utf8');
      observations['manifest'] = manifest;
    } else if (phase === 'check_rc36') {
      const manifest = JSON.parse(await readFile(manifestPath, 'utf8')) as Wayback37Manifest;
      observations['manifest'] = manifest;

      // On rc36 (straight on rc37's 0158 DB, NO alembic downgrade!):
      // 1. /inbox 待办 shows all 3 open to-dos cleanly
      await gotoWithRetry(page, `${origin}/inbox`, 25_000, issues);
      await page.locator('[data-inbox-filter="todo"]').first().click();
      await expect(page.locator('[data-todo]').first()).toBeVisible({ timeout: 12_000 });
      const rc36TodoIds = await page.locator('[data-todo]').evaluateAll((els) => els.map((e) => e.getAttribute('data-todo') ?? ''));
      observations['rc36-todo-ids'] = rc36TodoIds;
      if (rc36TodoIds.length !== manifest.todo_open_count) {
        faults.push(`R5 F [check_rc36]: expected ${manifest.todo_open_count} to-dos on rc36, got ${rc36TodoIds.length}: ${JSON.stringify(rc36TodoIds)}`);
      }
      await waitAllVisibleImagesLoaded(page);
      shots.push(await saveShot(page, outDir, 'rc36-todos.png'));

      // 2. /search 收藏 shows both keeps in exact order
      await gotoWithRetry(page, `${origin}/search`, 25_000, issues);
      await expect(page.locator('[data-kept-list]')).toBeVisible({ timeout: 12_000 });
      const rc36KeptOrder = await page.locator('[data-kept]').evaluateAll((els) => els.map((e) => e.getAttribute('data-kept') ?? ''));
      observations['rc36-kept-order'] = rc36KeptOrder;
      if (JSON.stringify(rc36KeptOrder) !== JSON.stringify(manifest.kept_order)) {
        faults.push(`R5 F [check_rc36]: kept order mismatch on rc36: expected ${JSON.stringify(manifest.kept_order)}, got ${JSON.stringify(rc36KeptOrder)}`);
      }
      await waitAllVisibleImagesLoaded(page);
      shots.push(await saveShot(page, outDir, 'rc36-keeps.png'));

      // 3. /contacts, decided topic chat, and open topic chat all open with 0 errors
      await gotoWithRetry(page, `${origin}/contacts`, 25_000, issues);
      await page.waitForTimeout(500);

      await gotoWithRetry(page, `${origin}/chat/${manifest.top_decided_id}`, 25_000, issues);
      await expect(page.locator('[data-end-topic-answer="stay"]')).toHaveCount(1, { timeout: 12_000 });
      await expect(page.locator(`[data-message-id="${manifest.kept_older_msg_id}"] [data-kept-mark]`)).toHaveCount(1, { timeout: 10_000 });
      await waitAllVisibleImagesLoaded(page);
      shots.push(await saveShot(page, outDir, 'rc36-decided-card.png'));

      await gotoWithRetry(page, `${origin}/chat/${manifest.top_open_id}`, 25_000, issues);
      await expect(page.locator('[data-end-topic-card] [data-end-topic="end"]')).toHaveCount(1, { timeout: 12_000 });
      await expect(page.locator(`[data-message-id="${manifest.kept_newer_msg_id}"] [data-kept-mark]`)).toHaveCount(1, { timeout: 10_000 });
      await waitAllVisibleImagesLoaded(page);
      shots.push(await saveShot(page, outDir, 'rc36-open-card.png'));
    } else {
      const manifest = JSON.parse(await readFile(manifestPath, 'utf8')) as Wayback37Manifest;
      observations['manifest'] = manifest;

      // Back UP on rc37: everything identical, nothing twice, 收藏 order unchanged!
      await gotoWithRetry(page, `${origin}/inbox`, 25_000, issues);
      await page.locator('[data-inbox-filter="todo"]').first().click();
      await expect(page.locator('[data-todo]').first()).toBeVisible({ timeout: 12_000 });
      const upTodoIds = await page.locator('[data-todo]').evaluateAll((els) => els.map((e) => e.getAttribute('data-todo') ?? ''));
      observations['rc37-up-todo-ids'] = upTodoIds;
      if (JSON.stringify(upTodoIds) !== JSON.stringify(manifest.todo_ids)) {
        faults.push(`R5 F [check_rc37_up]: to-do list changed after round-trip: expected ${JSON.stringify(manifest.todo_ids)}, got ${JSON.stringify(upTodoIds)}`);
      }
      await waitAllVisibleImagesLoaded(page);
      shots.push(await saveShot(page, outDir, 'rc37-up-todos.png'));

      await gotoWithRetry(page, `${origin}/search`, 25_000, issues);
      await expect(page.locator('[data-kept-list]')).toBeVisible({ timeout: 12_000 });
      const upKeptOrder = await page.locator('[data-kept]').evaluateAll((els) => els.map((e) => e.getAttribute('data-kept') ?? ''));
      observations['rc37-up-kept-order'] = upKeptOrder;
      if (JSON.stringify(upKeptOrder) !== JSON.stringify(manifest.kept_order)) {
        faults.push(`R5 F [check_rc37_up]: 收藏 order changed after round-trip: expected ${JSON.stringify(manifest.kept_order)}, got ${JSON.stringify(upKeptOrder)}`);
      }
      await waitAllVisibleImagesLoaded(page);
      shots.push(await saveShot(page, outDir, 'rc37-up-keeps.png'));

      await gotoWithRetry(page, `${origin}/chat/${manifest.top_decided_id}`, 25_000, issues);
      await expect(page.locator('[data-end-topic-answer="stay"]')).toHaveCount(1, { timeout: 12_000 });
      await expect(page.locator(`[data-message-id="${manifest.kept_older_msg_id}"] [data-kept-mark]`)).toHaveCount(1, { timeout: 10_000 });

      await gotoWithRetry(page, `${origin}/chat/${manifest.top_open_id}`, 25_000, issues);
      await expect(page.locator('[data-end-topic-card] [data-end-topic="end"]')).toHaveCount(1, { timeout: 12_000 });
      await expect(page.locator(`[data-message-id="${manifest.kept_newer_msg_id}"] [data-kept-mark]`)).toHaveCount(1, { timeout: 10_000 });
      await waitAllVisibleImagesLoaded(page);
      shots.push(await saveShot(page, outDir, 'rc37-up-open-card.png'));
    }

    await page.close().catch(() => {});
    await ctx.close().catch(() => {});
    egress = await assertZeroLoopbackViolations(
      harness as unknown as Parameters<typeof assertZeroLoopbackViolations>[0],
      violations,
    );
    observations['draft-conflict-409-count'] = issues.draftConflict409s?.length ?? 0;
    expect(issues.consoleErrors, `R5 F (${phase}) console errors: ${JSON.stringify(issues.consoleErrors)}`).toEqual([]);
    expect(issues.pageErrors, `R5 F (${phase}) page errors: ${JSON.stringify(issues.pageErrors)}`).toEqual([]);
    expect(issues.httpErrors, `R5 F (${phase}) HTTP errors: ${JSON.stringify(issues.httpErrors)}`).toEqual([]);
    expect(faults, `R5 F (${phase}) faults:\n${faults.join('\n')}`).toEqual([]);
  } finally {
    if (faults.length || issues.httpErrors.length || issues.consoleErrors.length || issues.pageErrors.length) {
      await saveDiagnosticBundle(harness, outDir);
    }
    await writePointReport(outDir, `r5-f-${phase}`, engine, { faults, issues, observations, shots, egress });
    await harness.stop();
  }
});
