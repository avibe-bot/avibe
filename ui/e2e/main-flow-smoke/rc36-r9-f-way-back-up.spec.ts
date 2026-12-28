/**
 * rc36 Row 9 — Point F: THE WAY BACK AND UP (rc36 -> rc33 7d612c4bf4 -> rc36 on the EXACT same AVIBE_HOME/SQLite DB, NO alembic downgrade).
 *
 * Driven in 3 sequential phases by RC36_F_PHASE + RC36_F_HOME:
 *   1. seed_rc36: creates open to-do, private 收藏, 1 decided EndTopicCard (还要聊), and 1 open EndTopicCard; saves manifest.
 *   2. check_rc33: runs exact rc33 (7d612c4bf4) on RC36_F_HOME -> verifies /inbox, /contacts, and both topic chats open with 0 errors
 *      and the decided card renders as an ordinary message with buttons.
 *   3. check_rc36_up: runs exact rc36 again on RC36_F_HOME -> verifies all to-dos, 收藏, decided card, and open card match manifest, nothing duplicated!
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

type WaybackManifest = {
  main_chat_id: string;
  top_decided_id: string;
  top_open_id: string;
  kept_msg_id: string;
  todo_open_count: number;
};

const SEND_SEL =
  '[data-composer-root] button[type="submit"], [data-composer-root] button[aria-label*="Send" i], [data-composer-root] button[aria-label*="发送"]';

test('Row 9 Point F: Way back and up (rc36 -> rc33 -> rc36)', async ({ browser }, testInfo) => {
  test.setTimeout(240_000);
  const phase = (process.env.RC36_F_PHASE || 'seed_rc36') as 'seed_rc36' | 'check_rc33' | 'check_rc36_up';
  const sharedHome = process.env.RC36_F_HOME || '/tmp/avibe-rc36-wayback-home';
  const manifestPath = path.join(sharedHome, 'r9-f-manifest.json');
  const engine = testInfo.project.name;
  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/rc36-row9-reports', engine, `r9-f-${phase}`);

  const harness = new Rc36Row9ManagedHarness<{
    main_chat_id?: string;
    topics?: Array<{ id: string; title: string; msg_id: string }>;
  }>();
  const info = await harness.start('r9_f_wayback', {
    existingAvibeHome: sharedHome,
    preserveState: phase !== 'seed_rc36',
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

    if (phase === 'seed_rc36') {
      const [topDecided, topOpen] = info.seed_meta.topics!;
      // Step 1: Seed 1 partner to-do from ses_main (same proven Turn as C1)
      await gotoWithRetry(page, `${origin}/chat/ses_main`, 25_000, issues);
      await harness.controlPost('/__control/standin-script', {
        steps: [{ cmd: `printf 'Wayback partner todo body' | vibe send main --todo 'WAYBACK_TODO_ITEM' --urgent`, hold_after: false }],
      });
      await page.locator('[contenteditable="true"]').first().click();
      await page.keyboard.type(`R9_F_SEED_TODO_${engine}`, { delay: 8 });
      await page.locator(SEND_SEL).last().click();
      await expect(page.locator('[contenteditable="true"]').first()).toHaveText(/^\s*$/, { timeout: 6_000 });
      await expect(page.locator('body')).toContainText('Wayback partner todo body', { timeout: 30_000 });
      await page.reload({ waitUntil: 'domcontentloaded' });
      await expect(page.locator('[contenteditable="true"]').first()).toBeVisible({ timeout: 15_000 });
      const composerAfterReloadF = (await page.locator('[contenteditable="true"]').first().innerText()).trim();
      observations['f-composer-after-reload'] = composerAfterReloadF;
      if (composerAfterReloadF !== '') {
        faults.push(`R9 F [draft after reload]: sent words came back into composer: ${JSON.stringify(composerAfterReloadF)}`);
      }

      // Step 2: Seed 2 EndTopicCards (1 decided 还要聊, 1 open) from topDecided (same proven Turn as D)
      await gotoWithRetry(page, `${origin}/chat/${topDecided.id}`, 25_000, issues);
      await harness.controlPost('/__control/standin-script', {
        steps: [
          {
            cmd: `printf 'Decided card sentence' | vibe topic end ${topDecided.id} && printf 'Open card sentence' | vibe topic end ${topOpen.id}`,
            hold_after: false,
          },
        ],
      });
      await page.locator('[contenteditable="true"]').first().click();
      await page.keyboard.type(`R9_F_SEED_CARDS_${engine}`, { delay: 8 });
      await page.locator(SEND_SEL).last().click();
      await expect(page.locator('[data-end-topic-card]').last()).toBeVisible({ timeout: 30_000 });
      // Decide topDecided -> 还要聊
      await page.locator('[data-end-topic-card] [data-end-topic="stay"]').last().click();
      await expect(page.locator('[data-end-topic-answer="stay"]').last()).toBeVisible({ timeout: 10_000 });

      // Step 3: Put private 收藏 on topDecided.msg_id via bubble click -> portal [data-bar-keep]
      const row = page.locator(`[data-message-id="${topDecided.msg_id}"]`).first();
      await row.locator('[data-message-bubble]').first().click();
      await expect(page.locator('[data-bar-keep]').first()).toBeVisible({ timeout: 8_000 });
      await page.locator('[data-bar-keep]').first().click();
      await expect(row.locator('[data-kept-mark]').first()).toBeVisible({ timeout: 8_000 });

      // Count open to-dos on /inbox 待办
      await gotoWithRetry(page, `${origin}/inbox`, 25_000, issues);
      await page.locator('[data-inbox-filter="todo"]').first().click();
      await expect(page.locator('[data-todo]').first()).toBeVisible({ timeout: 12_000 });
      const todoCount = await page.locator('[data-todo]').count();
      const manifest: WaybackManifest = {
        main_chat_id: 'ses_main',
        top_decided_id: topDecided.id,
        top_open_id: topOpen.id,
        kept_msg_id: topDecided.msg_id,
        todo_open_count: todoCount,
      };
      await writeFile(manifestPath, JSON.stringify(manifest, null, 2), 'utf8');
      observations['manifest'] = manifest;
      await waitAllVisibleImagesLoaded(page);
      shots.push(await saveShot(page, outDir, 'rc36-seeded-todos.png'));
    } else if (phase === 'check_rc33') {
      const manifest = JSON.parse(await readFile(manifestPath, 'utf8')) as WaybackManifest;
      observations['manifest'] = manifest;
      // On rc33: /inbox, /contacts, and both topic chats open with ZERO errors; decided card shows as ordinary message!
      for (const route of ['/inbox', '/contacts', `/chat/${manifest.top_decided_id}`, `/chat/${manifest.top_open_id}`]) {
        await gotoWithRetry(page, `${origin}${route}`, 25_000, issues);
        await page.waitForTimeout(700);
      }
      await gotoWithRetry(page, `${origin}/chat/${manifest.top_decided_id}`, 25_000, issues);
      await expect(page.locator('body')).toContainText('Decided card sentence', { timeout: 15_000 });
      await waitAllVisibleImagesLoaded(page);
      shots.push(await saveShot(page, outDir, 'rc33-decided-card-as-ordinary-msg.png'));
    } else {
      const manifest = JSON.parse(await readFile(manifestPath, 'utf8')) as WaybackManifest;
      observations['manifest'] = manifest;
      // Back on rc36: to-dos, keeps, decided card, and open card ALL identical, nothing twice!
      await gotoWithRetry(page, `${origin}/inbox`, 25_000, issues);
      await page.locator('[data-inbox-filter="todo"]').first().click();
      await expect(page.locator('[data-todo]').first()).toBeVisible({ timeout: 12_000 });
      const gotTodos = await page.locator('[data-todo]').count();
      observations['up-todo-count'] = gotTodos;
      if (gotTodos !== manifest.todo_open_count) {
        faults.push(`R9 F [rc36-up]: expected ${manifest.todo_open_count} to-dos after round-trip, got ${gotTodos}`);
      }
      shots.push(await saveShot(page, outDir, 'rc36-up-todos.png'));

      await gotoWithRetry(page, `${origin}/chat/${manifest.top_decided_id}`, 25_000, issues);
      await expect(page.locator('[data-end-topic-answer="stay"]')).toHaveCount(1, { timeout: 12_000 });
      await expect(page.locator(`[data-message-id="${manifest.kept_msg_id}"] [data-kept-mark]`)).toHaveCount(1, { timeout: 10_000 });

      await gotoWithRetry(page, `${origin}/chat/${manifest.top_open_id}`, 25_000, issues);
      await expect(page.locator('[data-end-topic-card] [data-end-topic="end"]')).toHaveCount(1, { timeout: 12_000 });
      shots.push(await saveShot(page, outDir, 'rc36-up-open-card.png'));
    }

    await page.close().catch(() => {});
    await ctx.close().catch(() => {});
    egress = await assertZeroLoopbackViolations(
      harness as unknown as Parameters<typeof assertZeroLoopbackViolations>[0],
      violations,
    );
    observations['draft-conflict-409-count'] = issues.draftConflict409s?.length ?? 0;
    expect(issues.consoleErrors, `R9 F (${phase}) console errors: ${JSON.stringify(issues.consoleErrors)}`).toEqual([]);
    expect(issues.pageErrors, `R9 F (${phase}) page errors: ${JSON.stringify(issues.pageErrors)}`).toEqual([]);
    expect(issues.httpErrors, `R9 F (${phase}) HTTP errors: ${JSON.stringify(issues.httpErrors)}`).toEqual([]);
    expect(faults, `R9 F (${phase}) faults:\n${faults.join('\n')}`).toEqual([]);
  } finally {
    await saveDiagnosticBundle(harness, outDir);
    await writePointReport(outDir, `r9-f-${phase}`, engine, { faults, issues, observations, shots, egress });
    await harness.stop();
  }
});
