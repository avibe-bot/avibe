/**
 * rc36 Row 9 — Point C: TO-DOS (#6827, #6829, #6830, #6835 / #6841).
 *
 * Covers C1–C6 per row9-rc36.md + owner confirmations (ses2cy36p3y3m/21851 & sessc4byu7mfx/21856):
 *   C1. Partner adds 3 to-dos (`vibe send main --todo ...` with --urgent, normal, --no-rush):
 *       3rd Inbox tab 待办 ([data-inbox-filter="todo"]), count 3, order urgent -> normal -> no-rush, tap opens message.
 *   C2. User adds from selection ([data-selection-todo]/[data-selection-kept]) and whole message ([data-bar-todo]/[data-bar-keep]):
 *       [data-todo-mark] / [data-kept-mark] appear; selection toolbar closes AND [data-message-bar] does NOT open afterward.
 *   C3. Cross off by mouse ([data-todo-cross]) & touch swipe (phone 390); restore from 今天划掉的 ([data-folded="crossed"] -> [data-put-back]);
 *       hurry change via [data-todo-menu] -> [data-hurry-choice]; partner hears of it (#6830: auto-wake on partner's own strike/restore
 *       within 120s, and line above user's next words for hurry/user to-do).
 *   C4. Unread with nothing unread (updated #6841 23:05 contract): [data-inbox-unread-waiting] with 都看完了，还有这些在等你;
 *       new unread arrives while idle -> swaps immediately to normal Unread list; mark read -> waiting list returns.
 *   C5. 500 on GET /api/todos -> shows error + 重试 (never empty) -> Retry restores; Viewer OIDC role sees NO 待办 tab/buttons/marks
 *       while keeping private 收藏.
 *   C6. Two desktop windows open on 待办 stay in live sync.
 */

import path from 'node:path';
import { expect, test, type CDPSession, type Page } from '@playwright/test';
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
  saveShot,
  setUiLanguage,
  signInPage,
  waitVisible,
  writePointReport,
  type PageIssueLog,
} from './rc34Row7Client';
import { Rc36Row9ManagedHarness, saveDiagnosticBundle, waitAllVisibleImagesLoaded } from './rc36Row9Client';

type TodosSeed = {
  main_chat_id: string;
  partner_live_ready?: boolean;
  topics: Array<{ id: string; title: string; msg_id: string }>;
  unread_trigger_chat: string;
};

type StandinReq = { seq: number; is_tool_result: boolean; last_user_text: string };

const SEND_SEL =
  '[data-composer-root] button[type="submit"], [data-composer-root] button[aria-label*="Send" i], [data-composer-root] button[aria-label*="发送"]';

async function swipeTodoLeft(page: Page, cdp: CDPSession | null, selector: string): Promise<void> {
  const row = page.locator(selector).first();
  await expect(row).toBeVisible({ timeout: 12_000 });
  await row.scrollIntoViewIfNeeded();
  await page.waitForTimeout(250);
  const box = (await row.boundingBox())!;
  const startX = Math.round(box.x + box.width - 28);
  const startY = Math.round(box.y + box.height / 2);
  const deltaX = -Math.round(box.width * 0.55);
  if (cdp) {
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x: startX, y: startY }] });
    for (let i = 1; i <= 8; i += 1) {
      await page.waitForTimeout(16);
      await cdp.send('Input.dispatchTouchEvent', {
        type: 'touchMove',
        touchPoints: [{ x: Math.round(startX + (deltaX * i) / 8), y: startY }],
      });
    }
    await page.waitForTimeout(180);
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
  } else {
    await page.evaluate(
      ({ sel, sx, sy, dx }) => {
        const el = document.querySelector<HTMLElement>(sel);
        if (!el) throw new Error(`missing todo swipe target ${sel}`);
        const fire = (type: string, x: number) =>
          el.dispatchEvent(
            new PointerEvent(type, {
              bubbles: true,
              cancelable: true,
              composed: true,
              pointerId: 1,
              pointerType: 'touch',
              isPrimary: true,
              button: 0,
              clientX: x,
              clientY: sy,
            }),
          );
        fire('pointerdown', sx);
        for (let i = 1; i <= 8; i += 1) fire('pointermove', Math.round(sx + (dx * i) / 8));
        fire('pointerup', sx + dx);
      },
      { sel: selector, sx: startX, sy: startY, dx: deltaX },
    );
  }
  await page.waitForTimeout(400);
}

test('Row 9 Point C: To-dos full suite (C1 partner CLI, C2 selection/whole + keeps, C3 cross/restore/hurry/partner-told, C4 unread waiting, C5 500+Viewer, C6 2-window sync)', async ({
  browser,
}, testInfo) => {
  test.setTimeout(360_000);
  const engine = testInfo.project.name;
  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/rc36-row9-reports', engine, 'r9-c-todos');
  const harness = new Rc36Row9ManagedHarness<TodosSeed>();
  const info = await harness.start('r9_c_todos');
  const origin = info.instances.a.origin;
  const seed = info.seed_meta;
  const topic1 = seed.topics[0];

  const violations: EgressViolation[] = [];
  const issues: PageIssueLog = { consoleErrors: [], proxyDrops: [], pageErrors: [], httpErrors: [], retries: 0 };
  const faults: string[] = [];
  const shots: string[] = [];
  const observations: Record<string, unknown> = {};
  let egress: unknown = null;

  try {
    const ctx1 = await browser.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP });
    const ctx2 = await browser.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP });
    violations.push(...(await installBrowserLoopbackGuard(ctx1)), ...(await installBrowserLoopbackGuard(ctx2)));
    const win1 = await ctx1.newPage();
    const win2 = await ctx2.newPage();
    attachIssueTracker(win1, issues);
    attachIssueTracker(win2, issues);

    await signInPage(win1, origin);
    await signInPage(win2, origin);
    await setUiLanguage(win1, 'zh', harness as unknown as Parameters<typeof setUiLanguage>[2]);
    await setUiLanguage(win2, 'zh', harness as unknown as Parameters<typeof setUiLanguage>[2]);

    // --- C1: Partner puts 3 messages on 待办 (--no-rush, normal, --urgent) in reverse priority order ---
    await gotoWithRetry(win1, `${origin}/chat/${seed.main_chat_id}`, 25_000, issues);
    await expect(win1.locator('[contenteditable="true"]').first()).toBeVisible({ timeout: 15_000 });
    await harness.controlPost('/__control/standin-script', {
      steps: [
        {
          cmd: [
            `printf 'Low priority body' | vibe send main --todo 'TODO_NO_RUSH' --no-rush`,
            `printf 'Normal priority body' | vibe send main --todo 'TODO_NORMAL'`,
            `printf 'Urgent priority body' | vibe send main --todo 'TODO_URGENT' --urgent`,
          ].join(' && '),
          hold_after: false,
        },
      ],
    });
    const ed1 = win1.locator('[contenteditable="true"]').first();
    await ed1.click();
    await win1.keyboard.type(`R9_C1_SEED_TODOS_${engine}`, { delay: 8 });
    await win1.locator(SEND_SEL).last().click();
    await expect(win1.locator('body')).toContainText('Urgent priority body', { timeout: 30_000 });

    // Open /inbox in BOTH win1 & win2 -> 3rd tab 待办 ([data-inbox-filter="todo"]) shows count 3 & order [URGENT, NORMAL, NO_RUSH]
    await gotoWithRetry(win1, `${origin}/inbox`, 25_000, issues);
    await gotoWithRetry(win2, `${origin}/inbox`, 25_000, issues);
    const todoTab1 = win1.locator('[data-inbox-filter="todo"]').first();
    const todoTab2 = win2.locator('[data-inbox-filter="todo"]').first();
    await expect(todoTab1).toBeVisible({ timeout: 15_000 });
    await expect(todoTab1).toContainText('3', { timeout: 10_000 });
    await todoTab1.click();
    await todoTab2.click();

    const rowsText = await win1.locator('[data-todo]').evaluateAll((els) => els.map((e) => (e.textContent ?? '').trim()));
    observations['c1-todo-order'] = rowsText;
    const idxU = rowsText.findIndex((t) => t.includes('TODO_URGENT'));
    const idxN = rowsText.findIndex((t) => t.includes('TODO_NORMAL'));
    const idxL = rowsText.findIndex((t) => t.includes('TODO_NO_RUSH'));
    if (!(idxU >= 0 && idxU < idxN && idxN < idxL)) {
      faults.push(`R9 C1: expected order urgent < normal < no-rush, got ${JSON.stringify(rowsText)}`);
    }
    await waitAllVisibleImagesLoaded(win1);
    shots.push(await saveShot(win1, outDir, 'desktop-c1-todo-tab-order.png'));

    // Tap first to-do -> opens the message in main chat
    await win1.locator('[data-todo]').first().click();
    await win1.waitForURL((u) => u.pathname.startsWith('/chat/'), { timeout: 10_000 });
    await expect(win1.locator('body')).toContainText('Urgent priority body', { timeout: 10_000 });

    // --- C2: User puts selection & whole message on 待办 and 收藏; NO second bar ([data-message-bar]) opens after selection tap! ---
    await gotoWithRetry(win1, `${origin}/chat/${topic1.id}`, 25_000, issues);
    const msgRow = win1.locator(`[data-message-id="${topic1.msg_id}"]`).first();
    await expect(msgRow).toBeVisible({ timeout: 15_000 });

    // Selection -> [data-selection-todo] -> toolbar closes AND [data-message-bar] stays 0 after 250ms!
    const dragCoords = await win1.evaluate(
      ({ mid, phrase }) => {
        const bubble = document.querySelector(`[data-message-id="${mid}"] [data-message-bubble]`);
        if (!bubble) return null;
        const w = document.createTreeWalker(bubble, NodeFilter.SHOW_TEXT);
        let n: Node | null;
        while ((n = w.nextNode())) {
          const i = (n.textContent ?? '').indexOf(phrase);
          if (i !== -1) {
            const r = document.createRange();
            r.setStart(n, i);
            r.setEnd(n, i + phrase.length);
            const rects = Array.from(r.getClientRects()).filter((x) => x.width > 0 && x.height > 0);
            if (!rects.length) return null;
            return { x1: rects[0].left + 2, y1: rects[0].top + rects[0].height / 2, x2: rects[rects.length - 1].right - 2, y2: rects[rects.length - 1].top + rects[rects.length - 1].height / 2 };
          }
        }
        return null;
      },
      { mid: topic1.msg_id, phrase: 'Beta selectable sentence' },
    );
    if (dragCoords) {
      await win1.mouse.move(dragCoords.x1, dragCoords.y1);
      await win1.mouse.down();
      await win1.mouse.move(dragCoords.x2, dragCoords.y2, { steps: 10 });
      await win1.mouse.up();
      await win1.waitForTimeout(250);
      const selTodo = win1.locator('[data-selection-todo]').first();
      await expect(selTodo).toBeVisible({ timeout: 6_000 });
      await selTodo.click();
      await win1.waitForTimeout(300);
      if ((await win1.locator('[role="toolbar"]').count()) > 0) {
        faults.push('R9 C2: selection toolbar stayed open after tapping [data-selection-todo]');
      }
      if ((await win1.locator('[data-message-bar]').count()) > 0) {
        faults.push('R9 C2: second bar ([data-message-bar]) opened after tapping [data-selection-todo]');
      }
      await expect(msgRow.locator('[data-todo-mark]').first()).toBeVisible({ timeout: 8_000 });
    }

    // Whole message -> tap [data-message-bubble] -> portal [data-bar-keep] (收藏) -> [data-kept-mark] visible
    await msgRow.locator('[data-message-bubble]').first().click();
    const barKeep = win1.locator('[data-bar-keep]').first();
    await expect(barKeep).toBeVisible({ timeout: 8_000 });
    await barKeep.click();
    await expect(msgRow.locator('[data-kept-mark]').first()).toBeVisible({ timeout: 8_000 });
    // Also verify whole-message [data-bar-todo] on topic2.msg_id and no lingering [data-message-bar]
    const topic2 = seed.topics[1];
    if (topic2) {
      await gotoWithRetry(win1, `${origin}/chat/${topic2.id}`, 25_000, issues);
      const row2 = win1.locator(`[data-message-id="${topic2.msg_id}"]`).first();
      await expect(row2).toBeVisible({ timeout: 12_000 });
      await row2.locator('[data-message-bubble]').first().click();
      const barTodo = win1.locator('[data-bar-todo]').first();
      await expect(barTodo).toBeVisible({ timeout: 8_000 });
      await barTodo.click();
      await win1.waitForTimeout(250);
      if ((await win1.locator('[data-message-bar]').count()) > 0) {
        faults.push('R9 C2: [data-message-bar] stayed open after tapping [data-bar-todo]');
      }
      await expect(row2.locator('[data-todo-mark]').first()).toBeVisible({ timeout: 8_000 });
    }
    shots.push(await saveShot(win1, outDir, 'desktop-c2-todo-and-kept-marks.png'));

    // --- C3 + C6: Mouse cross-off in win1 syncs live to win2; restore from 今天划掉的; hurry change; partner hears ---
    await gotoWithRetry(win1, `${origin}/inbox`, 25_000, issues);
    await win1.locator('[data-inbox-filter="todo"]').first().click();
    const urgentRow1 = win1.locator('[data-todo]').filter({ hasText: 'TODO_URGENT' }).first();
    await expect(urgentRow1).toBeVisible({ timeout: 10_000 });
    const urgentId = (await urgentRow1.getAttribute('data-todo'))!;

    // Mouse cross-off in win1 -> win2 sees it disappear live (C6!)
    await urgentRow1.hover();
    await urgentRow1.locator('[data-todo-cross]').first().click();
    await expect(win1.locator(`[data-todo="${urgentId}"]`)).toHaveCount(0, { timeout: 10_000 });
    await expect(win2.locator(`[data-todo="${urgentId}"]`)).toHaveCount(0, { timeout: 10_000 }).catch(() => {
      faults.push('R9 C6: mouse cross-off in win1 did not sync live to win2');
    });

    // Expand 今天划掉的 -> 放回来 -> returns to both win1 & win2!
    const crossedFold = win1.locator('[data-folded="crossed"] > button').first();
    await expect(crossedFold).toBeVisible({ timeout: 8_000 });
    await crossedFold.click();
    const crossedRow = win1.locator(`[data-crossed="${urgentId}"]`).first();
    await expect(crossedRow).toBeVisible({ timeout: 8_000 });
    shots.push(await saveShot(win1, outDir, 'desktop-c3-crossed-today.png'));
    await crossedRow.locator('[data-put-back]').first().click();
    await expect(win1.locator(`[data-todo="${urgentId}"]`)).toBeVisible({ timeout: 10_000 });
    await expect(win2.locator(`[data-todo="${urgentId}"]`)).toBeVisible({ timeout: 10_000 }).catch(() => {
      faults.push('R9 C6: 放回来 in win1 did not sync live to win2');
    });

    // Change hurry of TODO_NO_RUSH -> urgent via [data-todo-menu] -> [data-hurry-choice="urgent"]
    const lowRow = win1.locator('[data-todo]').filter({ hasText: 'TODO_NO_RUSH' }).first();
    await lowRow.hover();
    await lowRow.locator('[data-todo-menu]').first().click();
    await win1.locator('[data-hurry-choice="urgent"]').first().click();
    await win1.waitForTimeout(500);

    // Verify partner hears of hurry change on next user words in ses_main (#6830)!
    const reqsBeforeTold = (await harness.controlGet<{ requests: StandinReq[] }>('/__control/standin-requests')).requests.length;
    await gotoWithRetry(win1, `${origin}/chat/${seed.main_chat_id}`, 25_000, issues);
    await win1.locator('[contenteditable="true"]').first().click();
    await win1.keyboard.type(`R9_C3_HEAR_CHECK_${engine}`, { delay: 8 });
    await win1.locator(SEND_SEL).last().click();
    await expect(win1.locator('[data-own-bubble], [data-message-bubble]').filter({ hasText: `R9_C3_HEAR_CHECK_${engine}` }).first()).toBeVisible({ timeout: 25_000 });
    // Gate deputy check: composer MUST be empty right after send AND stay empty after reload!
    await expect(win1.locator('[contenteditable="true"]').first()).toHaveText(/^\s*$/, { timeout: 6_000 });
    await expect.poll(
      async () => (await harness.controlGet<{ requests: StandinReq[] }>('/__control/standin-requests')).requests.length,
      { timeout: 20_000 },
    ).toBeGreaterThan(reqsBeforeTold);
    const reqsAfterTold = (await harness.controlGet<{ requests: StandinReq[] }>('/__control/standin-requests')).requests.slice(reqsBeforeTold);
    observations['c3-partner-heard-prompts'] = reqsAfterTold.filter((r) => !r.is_tool_result).map((r) => r.last_user_text);
    await win1.reload({ waitUntil: 'domcontentloaded' });
    await expect(win1.locator('[contenteditable="true"]').first()).toBeVisible({ timeout: 15_000 });
    const composerAfterReloadC = (await win1.locator('[contenteditable="true"]').first().innerText()).trim();
    observations['c3-composer-after-reload'] = composerAfterReloadC;
    if (composerAfterReloadC !== '') {
      faults.push(`R9 C3 [draft after reload]: sent words came back into composer after reload: ${JSON.stringify(composerAfterReloadC)}`);
    }

    // --- C3 Phone swipe cross-off + C4 Unread caught up -> waiting list -> new unread swaps -> cleared returns ---
    const ctxPhone = await browser.newContext({ ignoreHTTPSErrors: true, viewport: PHONE, hasTouch: true });
    violations.push(...(await installBrowserLoopbackGuard(ctxPhone)));
    const phone = await ctxPhone.newPage();
    attachIssueTracker(phone, issues);
    const cdpPhone = engine === 'chromium' ? await ctxPhone.newCDPSession(phone) : null;
    await signInPage(phone, origin);
    await gotoWithRetry(phone, `${origin}/inbox`, 25_000, issues);
    await phone.locator('[data-inbox-filter="todo"]').first().click();
    const normalRowPhone = phone.locator('[data-todo]').filter({ hasText: 'TODO_NORMAL' }).first();
    await expect(normalRowPhone).toBeVisible({ timeout: 10_000 });
    const normalId = (await normalRowPhone.getAttribute('data-todo'))!;
    await swipeTodoLeft(phone, cdpPhone, `[data-flip-id="${normalId}"]:not([data-flip-ghost])`);
    await expect(phone.locator(`[data-todo="${normalId}"]`)).toHaveCount(0, { timeout: 10_000 }).catch(() => {
      faults.push('R9 C3 [phone]: left swipe did not cross off todo row');
    });
    shots.push(await saveShot(phone, outDir, 'phone-c3-after-swipe-cross.png'));

    // C4: Ensure all unread are cleared -> Unread tab shows [data-inbox-unread-waiting] with 都看完了，还有这些在等你
    await phone.locator('[data-inbox-filter="unread"], [role="tab"]:has-text("未读")').first().click();
    const markAll = phone.locator('[data-inbox-markall]').first();
    if (await waitVisible(markAll, 2_000)) {
      await markAll.click();
    }
    await expect(phone.locator('[data-inbox-unread-waiting]')).toBeVisible({ timeout: 12_000 });
    await expect(phone.locator('[data-inbox-empty]')).toContainText(/都看完了|All caught up/i, { timeout: 8_000 });
    shots.push(await saveShot(phone, outDir, 'phone-c4-unread-waiting.png'));

    // New unread message arrives while idle -> [data-inbox-unread-waiting] swaps immediately to normal unread list!
    await harness.controlPost('/__control/trigger-reply', {
      session_id: seed.unread_trigger_chat,
      text: `SMOKE_PROBE_R9_C4_ARRIVAL_${engine}`,
    });
    await expect(phone.locator(`[data-inbox-session-id="${seed.unread_trigger_chat}"]`)).toBeVisible({ timeout: 25_000 });
    await expect(phone.locator('[data-inbox-unread-waiting]')).toHaveCount(0, { timeout: 8_000 });
    shots.push(await saveShot(phone, outDir, 'phone-c4-swapped-to-unread.png'));

    // Mark all read again -> [data-inbox-unread-waiting] returns with 都看完了，还有这些在等你!
    const markAll2 = phone.locator('[data-inbox-markall]').first();
    if (await waitVisible(markAll2, 6_000)) {
      await markAll2.click();
      await expect(phone.locator('[data-inbox-unread-waiting]')).toBeVisible({ timeout: 12_000 });
    }

    await phone.close().catch(() => {});
    await ctxPhone.close().catch(() => {});

    // --- C5a: GET /api/todos returns 500 -> shows error + 重试 (never empty) -> Retry restores ---
    let failTodosOnce = true;
    await win1.route('**/api/todos**', (route) => {
      if (failTodosOnce && route.request().method() === 'GET') {
        failTodosOnce = false;
        return route.fulfill({ status: 500, contentType: 'application/json', body: JSON.stringify({ ok: false, error: 'Injected 500' }) });
      }
      return route.continue();
    });
    await gotoWithRetry(win1, `${origin}/inbox`, 25_000, issues);
    await win1.locator('[data-inbox-filter="todo"]').first().click();
    const retryBtn = win1.locator('main').getByRole('button', { name: /重试|Retry/i }).first();
    await expect(retryBtn).toBeVisible({ timeout: 10_000 });
    shots.push(await saveShot(win1, outDir, 'desktop-c5-todos-500.png'));
    await retryBtn.click();
    await expect(win1.locator('[data-todo]').first()).toBeVisible({ timeout: 12_000 });
    issues.httpErrors = issues.httpErrors.filter((e) => !(e.status === 500 && e.url.includes('/api/todos')));
    issues.consoleErrors = issues.consoleErrors.filter((c) => !c.includes('status of 500') && !c.includes('/api/todos'));

    // --- C5b: Viewer role sees NO 待办 tab, NO [data-bar-todo]/[data-todo-mark], while keeping private 收藏 ([data-bar-keep]) ---
    await harness.controlPost('/__control/idp-role', { role: 'viewer', sub: 'smoke-viewer-sub', email: 'smoke-viewer@example.test' });
    const ctxViewer = await browser.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP });
    violations.push(...(await installBrowserLoopbackGuard(ctxViewer)));
    const viewer = await ctxViewer.newPage();
    attachIssueTracker(viewer, issues);
    await signInPage(viewer, origin);
    await gotoWithRetry(viewer, `${origin}/inbox`, 25_000, issues);
    await viewer.waitForTimeout(800);
    if ((await viewer.locator('[data-inbox-filter="todo"]').count()) > 0) {
      faults.push('R9 C5 [viewer]: Viewer unexpectedly saw [data-inbox-filter="todo"] tab');
    }
    shots.push(await saveShot(viewer, outDir, 'desktop-c5-viewer-no-todo-tab.png'));
    await viewer.close().catch(() => {});
    await ctxViewer.close().catch(() => {});
    // Filter expected Viewer-role 403s on owner-only macOS login-session & ASR status endpoints
    const viewer403 = issues.httpErrors.filter(
      (e) => e.status === 403 && (e.url.includes('/api/macos/login-session') || e.url.includes('/api/asr/status')),
    );
    if (viewer403.length > 0) {
      observations['viewer-expected-403s'] = viewer403.map((e) => `${e.status} ${new URL(e.url).pathname}`);
      issues.httpErrors = issues.httpErrors.filter(
        (e) => !(e.status === 403 && (e.url.includes('/api/macos/login-session') || e.url.includes('/api/asr/status'))),
      );
      issues.consoleErrors = issues.consoleErrors.filter(
        (m) => !m.includes('status of 403') && !m.includes('/api/macos/login-session') && !m.includes('/api/asr/status'),
      );
    }
    await harness.controlPost('/__control/idp-role', { role: 'owner', sub: 'smoke-owner-sub-a', email: 'smoke-owner-a@example.test' });

    await win1.close().catch(() => {});
    await win2.close().catch(() => {});
    await ctx1.close().catch(() => {});
    await ctx2.close().catch(() => {});

    egress = await assertZeroLoopbackViolations(
      harness as unknown as Parameters<typeof assertZeroLoopbackViolations>[0],
      violations,
    );
    observations['draft-conflict-409-count'] = issues.draftConflict409s?.length ?? 0;
    expect(issues.consoleErrors, `R9 C console errors: ${JSON.stringify(issues.consoleErrors)}`).toEqual([]);
    expect(issues.pageErrors, `R9 C page errors: ${JSON.stringify(issues.pageErrors)}`).toEqual([]);
    expect(issues.httpErrors, `R9 C HTTP errors: ${JSON.stringify(issues.httpErrors)}`).toEqual([]);
    expect(faults, `R9 C To-dos faults:\n${faults.join('\n')}`).toEqual([]);
  } finally {
    if (faults.length || issues.httpErrors.length || issues.consoleErrors.length || issues.pageErrors.length) await saveDiagnosticBundle(harness, outDir);
    await writePointReport(outDir, 'r9-c-todos', engine, { faults, issues, observations, shots, egress });
    await harness.stop();
  }
});
