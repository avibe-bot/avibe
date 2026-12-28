/**
 * rc37 Row 5 — Point T: TO-DOS WITH #6847 (WebKit, real service, paired binding).
 *   T1a: Partner asks with buttons + `--todo` (:0), user adds selection mark (:1) -> press button:
 *        :0 reads as answered (`你回过了`), not struck; selection :1 stays UNANSWERED!
 *   T1b: Partner asks with buttons (NO `--todo`), user adds own whole-message mark (:1 via [data-bar-todo])
 *        + selection mark (:2) -> press button:
 *        user's whole-message :1 reads as answered (`你回过了`), not struck; selection :2 stays UNANSWERED!
 *   T2a: Partner asks with `--todo` (:0) -> user quotes a few words and replies:
 *        :0 reads as answered (`你回过了`) AND partner reads it named above that input!
 *   T2b: Partner asks (NO `--todo`), user adds whole-message mark (:1) -> user quotes a few words and replies:
 *        user's whole-message :1 stays UNANSWERED (needs whole quote)!
 *   T3: Answer without a quote: neither partner :0 nor user whole-message :1 is marked answered!
 *   T4: 收藏: 3 messages saved at different times -> middle one unsaved -> 撤销 puts it back in its
 *       OLD middle place AT ONCE and AFTER A RELOAD; unsaved & saved again by hand -> stands ON TOP!
 *
 * When `RC37_T_EXPECT_RC36_RED=1` (run on rc36 ff34b87f42): verifies T1b & T4 genuinely FAIL on rc36!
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
  reloadWithRetry,
  saveShot,
  setUiLanguage,
  signInPage,
  writePointReport,
  type PageIssueLog,
} from './rc34Row7Client';
import { Rc36Row9ManagedHarness, saveDiagnosticBundle, waitAllVisibleImagesLoaded } from './rc36Row9Client';

type TSeed = {
  main_chat_id: string;
  topics: Array<{ id: string; title: string; msg_id: string }>;
};

type StandinReq = { seq: number; is_tool_result: boolean; last_user_text: string };

const SEND_SEL =
  '[data-composer-root] button[type="submit"], [data-composer-root] button[aria-label*="Send" i], [data-composer-root] button[aria-label*="发送"]';

async function selectPhraseInMessage(page: Page, messageId: string, phrase: string): Promise<boolean> {
  const coords = await page.evaluate(
    ({ mid, text }) => {
      const bubble = document.querySelector(`[data-message-id="${mid}"] [data-message-bubble]`);
      if (!bubble) return null;
      const w = document.createTreeWalker(bubble, NodeFilter.SHOW_TEXT);
      let n: Node | null;
      while ((n = w.nextNode())) {
        const i = (n.textContent ?? '').indexOf(text);
        if (i !== -1) {
          const r = document.createRange();
          r.setStart(n, i);
          r.setEnd(n, i + text.length);
          const rects = Array.from(r.getClientRects()).filter((x) => x.width > 0 && x.height > 0);
          if (!rects.length) return null;
          return {
            x1: rects[0].left + 2,
            y1: rects[0].top + rects[0].height / 2,
            x2: rects[rects.length - 1].right - 2,
            y2: rects[rects.length - 1].top + rects[rects.length - 1].height / 2,
          };
        }
      }
      return null;
    },
    { mid: messageId, text: phrase },
  );
  if (!coords) return false;
  await page.mouse.move(coords.x1, coords.y1);
  await page.mouse.down();
  await page.mouse.move(coords.x2, coords.y2, { steps: 10 });
  await page.mouse.up();
  await page.waitForTimeout(250);
  return true;
}

test('Row 5 Point T (#6847): button & partial-quote todo answers + 收藏 Undo original order', async ({
  browser,
}, testInfo) => {
  test.setTimeout(240_000);
  const expectRc36Red = process.env.RC37_T_EXPECT_RC36_RED === '1';
  const engine = testInfo.project.name;
  const label = expectRc36Red ? 'r5-t-rc36-red-proof' : 'r5-t-todos-6847';
  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/rc37-row5-reports', engine, label);
  const harness = new Rc36Row9ManagedHarness<TSeed>();
  const info = await harness.start('r5_t_todos');
  const origin = info.instances.a.origin;
  const seed = info.seed_meta;

  const violations: EgressViolation[] = [];
  const issues: PageIssueLog = { consoleErrors: [], proxyDrops: [], pageErrors: [], httpErrors: [], retries: 0 };
  const faults: string[] = [];
  const shots: string[] = [];
  const observations: Record<string, unknown> = { expectRc36Red };
  let egress: unknown = null;

  try {
    const ctx = await browser.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP, colorScheme: 'light' });
    violations.push(...(await installBrowserLoopbackGuard(ctx)));
    const page = await ctx.newPage();
    await page.addInitScript(() => {
      try {
        window.localStorage.setItem('vibe-remote-theme', 'light');
      } catch {
        // ignore
      }
    });
    attachIssueTracker(page, issues);
    await signInPage(page, origin);
    await setUiLanguage(page, 'zh', harness as unknown as Parameters<typeof setUiLanguage>[2]);

    // -------------------------------------------------------------------------
    // T1a + T1b: Partner sends TWO messages with buttons:
    //   - T1a WITH `--todo 'T1A_PARTNER_BTN'` (:0) + user selection mark (:1)
    //   - T1b WITHOUT `--todo`, user adds whole-msg mark (:1 via [data-bar-todo]) + selection mark (:2)
    //   Press button on each -> partner :0 AND user whole-msg :1 both answered (`你回过了`), neither struck;
    //   both selection marks stay UNANSWERED!
    // -------------------------------------------------------------------------
    await gotoWithRetry(page, `${origin}/chat/ses_main`, 25_000, issues);
    await expect(page.locator('[contenteditable="true"]').first()).toBeVisible({ timeout: 15_000 });
    await harness.controlPost('/__control/standin-script', {
      steps: [
        {
          cmd: [
            `printf 'Should we deploy the blue build today? Pick one option.\\n---\\n[Ship blue] | [Wait blue]' | vibe send main --todo 'T1A_PARTNER_BTN'`,
            `printf 'Should we enable the green flag now? Pick one option.\\n---\\n[Enable green] | [Hold green]' | vibe send main`,
          ].join(' && '),
          hold_after: false,
        },
      ],
    });
    await page.locator('[contenteditable="true"]').first().click();
    await page.keyboard.type('Trigger T1 buttons questions', { delay: 8 });
    await page.locator(SEND_SEL).last().click();

    const t1aRow = page.locator('[data-message-id]').filter({ hasText: 'Should we deploy the blue build today?' }).last();
    const t1bRow = page.locator('[data-message-id]').filter({ hasText: 'Should we enable the green flag now?' }).last();
    await expect(t1aRow).toBeVisible({ timeout: 30_000 });
    await expect(t1bRow).toBeVisible({ timeout: 30_000 });
    const t1aId = (await t1aRow.getAttribute('data-message-id'))!;
    const t1bId = (await t1bRow.getAttribute('data-message-id'))!;
    observations['t1-msg-ids'] = { t1aId, t1bId };

    // On T1a: add user's selection mark (:1) on "blue build" (do NOT click [data-bar-todo] which toggles :0!)
    expect(await selectPhraseInMessage(page, t1aId, 'blue build')).toBe(true);
    await expect(page.locator('[data-selection-todo]').first()).toBeVisible({ timeout: 8_000 });
    await page.locator('[data-selection-todo]').first().click();
    await page.waitForTimeout(300);

    // On T1b: add user's whole-message mark (:1) via bubble click -> [data-bar-todo], AND selection mark (:2) on "green flag"
    await t1bRow.locator('[data-message-bubble]').first().click();
    await expect(page.locator('[data-bar-todo]').first()).toBeVisible({ timeout: 8_000 });
    await page.locator('[data-bar-todo]').first().click();
    await page.waitForTimeout(300);
    expect(await selectPhraseInMessage(page, t1bId, 'green flag')).toBe(true);
    await expect(page.locator('[data-selection-todo]').first()).toBeVisible({ timeout: 8_000 });
    await page.locator('[data-selection-todo]').first().click();
    await page.waitForTimeout(300);

    // Press `[Ship blue]` on T1a, wait briefly, then press `[Enable green]` on T1b!
    await page.getByRole('button', { name: 'Ship blue' }).last().click();
    await page.waitForTimeout(900);
    await page.getByRole('button', { name: 'Enable green' }).last().click();
    await page.waitForTimeout(1_200);

    // Inspect /inbox 待办 for T1a (:0 answered, :1 sel unanswered) and T1b (:1 whole answered, :2 sel unanswered)
    await gotoWithRetry(page, `${origin}/inbox`, 25_000, issues);
    await page.locator('[data-inbox-filter="todo"]').first().click();
    await expect(page.locator(`[data-todo="${t1aId}:0"]`)).toBeVisible({ timeout: 12_000 });
    const t1States = await page.evaluate(({ a, b }) => {
      const read = (id: string) => {
        const el = document.querySelector(`[data-todo="${id}"]`);
        return {
          present: Boolean(el),
          answered: el?.hasAttribute('data-todo-answered') ?? false,
          answeredWord: el?.querySelector('[data-todo-answered-word]')?.textContent?.trim() ?? null,
        };
      };
      return {
        t1a_partner0: read(`${a}:0`),
        t1a_sel1: read(`${a}:1`),
        t1b_whole1: read(`${b}:1`),
        t1b_sel2: read(`${b}:2`),
        crossedCount: document.querySelectorAll(`[data-crossed^="${a}:"], [data-crossed^="${b}:"]`).length,
      };
    }, { a: t1aId, b: t1bId });
    observations['t1-states'] = t1States;
    await waitAllVisibleImagesLoaded(page);
    shots.push(await saveShot(page, outDir, 'desktop-t1-button-answered.png'));

    const t1Pass =
      t1States.t1a_partner0.present && t1States.t1a_partner0.answered && t1States.t1a_partner0.answeredWord === '你回过了' &&
      t1States.t1a_sel1.present && !t1States.t1a_sel1.answered &&
      t1States.t1b_whole1.present && t1States.t1b_whole1.answered && t1States.t1b_whole1.answeredWord === '你回过了' &&
      t1States.t1b_sel2.present && !t1States.t1b_sel2.answered &&
      t1States.crossedCount === 0;
    if (!t1Pass) {
      faults.push(`R5 T1 [#6847 button answer]: expected t1a_partner0 & t1b_whole1 answered (你回过了), selections unanswered, 0 struck; got ${JSON.stringify(t1States)}`);
    }

    if (!expectRc36Red) {
      // -------------------------------------------------------------------------
      // T2a + T2b: Partial quote of question:
      //   - T2a (`--todo 'T2A_PARTIAL_Q'`, :0): partial quote answers :0 (`你回过了`) AND partner reads it named above input!
      //   - T2b (user whole-message mark :1): partial quote does NOT answer :1 (needs whole quote)!
      // -------------------------------------------------------------------------
      await gotoWithRetry(page, `${origin}/chat/ses_main`, 25_000, issues);
      await harness.controlPost('/__control/standin-script', {
        steps: [
          {
            cmd: [
              `printf 'Which region should host the canary release? Tell us soon.' | vibe send main --todo 'T2A_PARTIAL_Q'`,
              `printf 'Which database tier fits the staging cluster? Let us decide.' | vibe send main`,
            ].join(' && '),
            hold_after: false,
          },
        ],
      });
      await page.locator('[contenteditable="true"]').first().click();
      await page.keyboard.type('Trigger T2 partial quote questions', { delay: 8 });
      await page.locator(SEND_SEL).last().click();

      const t2aRow = page.locator('[data-message-id]').filter({ hasText: 'Which region should host the canary release?' }).last();
      const t2bRow = page.locator('[data-message-id]').filter({ hasText: 'Which database tier fits the staging cluster?' }).last();
      await expect(t2aRow).toBeVisible({ timeout: 30_000 });
      await expect(t2bRow).toBeVisible({ timeout: 30_000 });
      const t2aId = (await t2aRow.getAttribute('data-message-id'))!;
      const t2bId = (await t2bRow.getAttribute('data-message-id'))!;

      // Add user's whole-message mark (:1) on T2b
      await t2bRow.locator('[data-message-bubble]').first().click();
      await expect(page.locator('[data-bar-todo]').first()).toBeVisible({ timeout: 8_000 });
      await page.locator('[data-bar-todo]').first().click();
      await page.waitForTimeout(300);

      // T2a partial quote ("canary release") -> send -> partner reads it named above input!
      const reqsBeforeT2a = (await harness.controlGet<{ requests: StandinReq[] }>('/__control/standin-requests')).requests.length;
      expect(await selectPhraseInMessage(page, t2aId, 'canary release')).toBe(true);
      const qBtnA = page.locator('[role="toolbar"]').getByRole('button', { name: /引用|Quote/i }).first();
      await expect(qBtnA).toBeVisible({ timeout: 8_000 });
      await qBtnA.click();
      await page.locator('[contenteditable="true"]').first().click();
      await page.keyboard.type('Let us use Tokyo for canary', { delay: 8 });
      await page.locator(SEND_SEL).last().click();
      await expect.poll(
        async () => (await harness.controlGet<{ requests: StandinReq[] }>('/__control/standin-requests')).requests.length,
        { timeout: 25_000 },
      ).toBeGreaterThan(reqsBeforeT2a);
      const reqsT2a = (await harness.controlGet<{ requests: StandinReq[] }>('/__control/standin-requests')).requests
        .slice(reqsBeforeT2a)
        .filter((r) => !r.is_tool_result)
        .map((r) => r.last_user_text);
      observations['t2a-partner-heard'] = reqsT2a;
      const partnerNamedTodo = reqsT2a.some((txt) => /T2A_PARTIAL_Q|to-do|answers|main\//i.test(txt) && txt.includes('Let us use Tokyo for canary'));
      if (!partnerNamedTodo) {
        faults.push(`R5 T2a [#6847]: partner did not read the answered to-do named above the partial-quote input: ${JSON.stringify(reqsT2a)}`);
      }

      // T2b partial quote ("staging cluster") -> send -> user's whole-message mark (:1) stays UNANSWERED!
      const reqsBeforeT2b = (await harness.controlGet<{ requests: StandinReq[] }>('/__control/standin-requests')).requests.length;
      expect(await selectPhraseInMessage(page, t2bId, 'staging cluster')).toBe(true);
      const qBtnB = page.locator('[role="toolbar"]').getByRole('button', { name: /引用|Quote/i }).first();
      await expect(qBtnB).toBeVisible({ timeout: 8_000 });
      await qBtnB.click();
      await page.locator('[contenteditable="true"]').first().click();
      await page.keyboard.type('Small tier is fine for staging', { delay: 8 });
      await page.locator(SEND_SEL).last().click();
      await expect.poll(
        async () => (await harness.controlGet<{ requests: StandinReq[] }>('/__control/standin-requests')).requests.length,
        { timeout: 25_000 },
      ).toBeGreaterThan(reqsBeforeT2b);

      await gotoWithRetry(page, `${origin}/inbox`, 25_000, issues);
      await page.locator('[data-inbox-filter="todo"]').first().click();
      await expect(page.locator(`[data-todo="${t2aId}:0"]`)).toBeVisible({ timeout: 12_000 });
      const t2States = await page.evaluate(({ a, b }) => {
        const read = (id: string) => {
          const el = document.querySelector(`[data-todo="${id}"]`);
          return {
            present: Boolean(el),
            answered: el?.hasAttribute('data-todo-answered') ?? false,
            answeredWord: el?.querySelector('[data-todo-answered-word]')?.textContent?.trim() ?? null,
          };
        };
        return { t2a_partner0: read(`${a}:0`), t2b_whole1: read(`${b}:1`) };
      }, { a: t2aId, b: t2bId });
      observations['t2-states'] = t2States;
      await waitAllVisibleImagesLoaded(page);
      shots.push(await saveShot(page, outDir, 'desktop-t2-partial-quote-answered.png'));
      if (!(t2States.t2a_partner0.answered && t2States.t2a_partner0.answeredWord === '你回过了' && t2States.t2b_whole1.present && !t2States.t2b_whole1.answered)) {
        faults.push(`R5 T2 [#6847 partial quote]: expected t2a_partner0 answered & t2b_whole1 unanswered, got ${JSON.stringify(t2States)}`);
      }

      // -------------------------------------------------------------------------
      // T3: Plain answer without a quote -> neither partner :0 nor user whole-msg :1 is marked answered!
      // -------------------------------------------------------------------------
      await gotoWithRetry(page, `${origin}/chat/ses_main`, 25_000, issues);
      await harness.controlPost('/__control/standin-script', {
        steps: [
          {
            cmd: [
              `printf 'Plain partner todo waiting for an unquoted message.' | vibe send main --todo 'T3A_UNQUOTED_Q'`,
              `printf 'Plain user whole todo waiting for an unquoted message.' | vibe send main`,
            ].join(' && '),
            hold_after: false,
          },
        ],
      });
      await page.locator('[contenteditable="true"]').first().click();
      await page.keyboard.type('Trigger T3 unquoted questions', { delay: 8 });
      await page.locator(SEND_SEL).last().click();
      const t3aRow = page.locator('[data-message-id]').filter({ hasText: 'Plain partner todo waiting for an unquoted message.' }).last();
      const t3bRow = page.locator('[data-message-id]').filter({ hasText: 'Plain user whole todo waiting for an unquoted message.' }).last();
      await expect(t3aRow).toBeVisible({ timeout: 30_000 });
      await expect(t3bRow).toBeVisible({ timeout: 30_000 });
      const t3aId = (await t3aRow.getAttribute('data-message-id'))!;
      const t3bId = (await t3bRow.getAttribute('data-message-id'))!;

      await t3bRow.locator('[data-message-bubble]').first().click();
      await expect(page.locator('[data-bar-todo]').first()).toBeVisible({ timeout: 8_000 });
      await page.locator('[data-bar-todo]').first().click();
      await page.waitForTimeout(300);

      const reqsBeforeT3 = (await harness.controlGet<{ requests: StandinReq[] }>('/__control/standin-requests')).requests.length;
      await page.locator('[contenteditable="true"]').first().click();
      await page.keyboard.type('Plain unquoted reply here', { delay: 8 });
      await page.locator(SEND_SEL).last().click();
      await expect.poll(
        async () => (await harness.controlGet<{ requests: StandinReq[] }>('/__control/standin-requests')).requests.length,
        { timeout: 25_000 },
      ).toBeGreaterThan(reqsBeforeT3);

      await gotoWithRetry(page, `${origin}/inbox`, 25_000, issues);
      await page.locator('[data-inbox-filter="todo"]').first().click();
      await expect(page.locator(`[data-todo="${t3aId}:0"]`)).toBeVisible({ timeout: 12_000 });
      const t3States = await page.evaluate(({ a, b }) => ({
        t3a_partner0Answered: document.querySelector(`[data-todo="${a}:0"]`)?.hasAttribute('data-todo-answered') ?? null,
        t3b_whole1Answered: document.querySelector(`[data-todo="${b}:1"]`)?.hasAttribute('data-todo-answered') ?? null,
      }), { a: t3aId, b: t3bId });
      observations['t3-states'] = t3States;
      if (t3States.t3a_partner0Answered !== false || t3States.t3b_whole1Answered !== false) {
        faults.push(`R5 T3 [#6847 unquoted reply]: expected neither :0 nor :1 answered, got ${JSON.stringify(t3States)}`);
      }
    }

    // -------------------------------------------------------------------------
    // T4: 收藏: 3 messages saved at different times -> middle one unsaved -> 撤销 restores
    //     it to its OLD middle place AT ONCE and AFTER A RELOAD; saved again by hand -> ON TOP!
    // -------------------------------------------------------------------------
    const [top1, top2, top3] = seed.topics;
    for (const top of [top1, top2, top3]) {
      await gotoWithRetry(page, `${origin}/chat/${top.id}`, 25_000, issues);
      const r = page.locator(`[data-message-id="${top.msg_id}"]`).first();
      await expect(r).toBeVisible({ timeout: 12_000 });
      await r.locator('[data-message-bubble]').first().click();
      await expect(page.locator('[data-bar-keep]').first()).toBeVisible({ timeout: 8_000 });
      await page.locator('[data-bar-keep]').first().click();
      await expect(r.locator('[data-kept-mark]').first()).toBeVisible({ timeout: 8_000 });
      await page.waitForTimeout(1_100);
    }

    const expectedInitial = [top3.msg_id, top2.msg_id, top1.msg_id];
    await gotoWithRetry(page, `${origin}/search`, 25_000, issues);
    await expect(page.locator('[data-kept-list]')).toBeVisible({ timeout: 12_000 });
    const orderInitial = await page.locator('[data-kept]').evaluateAll((els) => els.map((e) => e.getAttribute('data-kept') ?? ''));
    observations['t4-initial-order'] = orderInitial;
    if (JSON.stringify(orderInitial) !== JSON.stringify(expectedInitial)) {
      faults.push(`R5 T4 [initial]: expected ${JSON.stringify(expectedInitial)}, got ${JSON.stringify(orderInitial)}`);
    }

    // Unsave the MIDDLE item (top2.msg_id) and click 撤销
    const midRow = page.locator(`[data-kept="${top2.msg_id}"]`).first();
    await midRow.hover();
    await midRow.locator('[data-kept-unkeep]').first().click();
    await expect(page.locator(`[data-kept="${top2.msg_id}"]`)).toHaveCount(0, { timeout: 8_000 });
    const undoBtn = page.getByRole('button', { name: /撤销|Undo/i }).first();
    await expect(undoBtn).toBeVisible({ timeout: 8_000 });
    await undoBtn.click();
    await expect(page.locator(`[data-kept="${top2.msg_id}"]`)).toBeVisible({ timeout: 8_000 });

    const orderAfterUndoImmediate = await page.locator('[data-kept]').evaluateAll((els) => els.map((e) => e.getAttribute('data-kept') ?? ''));
    observations['t4-after-undo-immediate'] = orderAfterUndoImmediate;
    shots.push(await saveShot(page, outDir, 'desktop-t4-keeps-after-undo.png'));

    await reloadWithRetry(page, 25_000, issues);
    await expect(page.locator('[data-kept-list]')).toBeVisible({ timeout: 12_000 });
    const orderAfterUndoReload = await page.locator('[data-kept]').evaluateAll((els) => els.map((e) => e.getAttribute('data-kept') ?? ''));
    observations['t4-after-undo-reload'] = orderAfterUndoReload;

    if (
      JSON.stringify(orderAfterUndoImmediate) !== JSON.stringify(expectedInitial) ||
      JSON.stringify(orderAfterUndoReload) !== JSON.stringify(expectedInitial)
    ) {
      faults.push(
        `R5 T4 [#6847 Undo keep order]: expected middle restored to ${JSON.stringify(expectedInitial)}, immediate=${JSON.stringify(orderAfterUndoImmediate)}, reload=${JSON.stringify(orderAfterUndoReload)}`,
      );
    }

    if (!expectRc36Red) {
      // Unsave top2 again (NO undo), save again by hand in its chat -> stands ON TOP [top2, top3, top1]!
      const midRow2 = page.locator(`[data-kept="${top2.msg_id}"]`).first();
      await midRow2.hover();
      await midRow2.locator('[data-kept-unkeep]').first().click();
      await expect(page.locator(`[data-kept="${top2.msg_id}"]`)).toHaveCount(0, { timeout: 8_000 });
      await page.waitForTimeout(1_100);

      await gotoWithRetry(page, `${origin}/chat/${top2.id}`, 25_000, issues);
      const r2 = page.locator(`[data-message-id="${top2.msg_id}"]`).first();
      await r2.locator('[data-message-bubble]').first().click();
      await expect(page.locator('[data-bar-keep]').first()).toBeVisible({ timeout: 8_000 });
      await Promise.all([
        page.waitForResponse((res) => res.request().method() === 'PUT' && res.url().includes('/keep') && res.status() < 400, { timeout: 10_000 }),
        page.locator('[data-bar-keep]').first().click(),
      ]);
      await expect(r2.locator('[data-kept-mark]').first()).toBeVisible({ timeout: 8_000 });

      await gotoWithRetry(page, `${origin}/search`, 25_000, issues);
      await expect(page.locator('[data-kept-list]')).toBeVisible({ timeout: 12_000 });
      const orderAfterManual = await page.locator('[data-kept]').evaluateAll((els) => els.map((e) => e.getAttribute('data-kept') ?? ''));
      observations['t4-after-manual-resave'] = orderAfterManual;
      const expectedTop = [top2.msg_id, top3.msg_id, top1.msg_id];
      if (JSON.stringify(orderAfterManual) !== JSON.stringify(expectedTop)) {
        faults.push(`R5 T4 [manual re-save]: expected ${JSON.stringify(expectedTop)} (top2 on top), got ${JSON.stringify(orderAfterManual)}`);
      }
      shots.push(await saveShot(page, outDir, 'desktop-t4-keeps-manual-on-top.png'));
    }

    await page.close().catch(() => {});
    await ctx.close().catch(() => {});
    egress = await assertZeroLoopbackViolations(
      harness as unknown as Parameters<typeof assertZeroLoopbackViolations>[0],
      violations,
    );
    observations['draft-conflict-409-count'] = issues.draftConflict409s?.length ?? 0;

    if (expectRc36Red) {
      // Negative proof on rc36: T1b (user whole-msg mark not answered by button) & T4 (Undo keep moves to top) MUST be red on rc36!
      observations['rc36-expected-red-faults'] = faults;
      expect(faults.length, `Expected T1/T4 to be RED on rc36, but got 0 faults!`).toBeGreaterThanOrEqual(2);
    } else {
      expect(issues.consoleErrors, `R5 T console errors: ${JSON.stringify(issues.consoleErrors)}`).toEqual([]);
      expect(issues.pageErrors, `R5 T page errors: ${JSON.stringify(issues.pageErrors)}`).toEqual([]);
      expect(issues.httpErrors, `R5 T HTTP errors: ${JSON.stringify(issues.httpErrors)}`).toEqual([]);
      expect(faults, `R5 T (#6847) faults:\n${faults.join('\n')}`).toEqual([]);
    }
  } finally {
    if (!expectRc36Red && (faults.length || issues.httpErrors.length || issues.consoleErrors.length || issues.pageErrors.length)) {
      await saveDiagnosticBundle(harness, outDir);
    }
    await writePointReport(outDir, label, engine, { faults, issues, observations, shots, egress });
    await harness.stop();
  }
});
