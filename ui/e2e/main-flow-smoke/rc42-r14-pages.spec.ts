/**
 * rc42 Row 14 — The Page's Four + Stranger Avibe Card (#6942, #6944, #6949, #6952, #6938),
 * real hosted service, Chromium + WebKit, Desktop (1440x900) + Phone (390x844):
 *   - #6952: Scrolled Bots strip upper mask hides row-above names (`letters <= closed`) while leaving row-below unread counts whole (`counts >= closed`) in Dark & Light.
 *   - #6944: Selection toolbar over selected words waits until mouse release through pauses, hides at once on new drag, and still appears on release outside viewport.
 *   - #6938: Card for a non-friend Avibe in chat (Desktop + Phone): shows address, stranger notice, body, 发送 & 不发, NO 加进通讯录; pressing 发送 -> 200 & [data-letter-delivery="waiting"]; pressing 不发 -> 200 & declined.
 *   - #6949: /archived wide desktop layout (`data-archived-layout="wide"`, >900px), 75 archived chats, server-paged scroll + windowing (`[data-archived-spacer]`), server search `?q=ALPHA-68` -> `找到 1 条`, empty search state, restore row; Phone compact layout + search `ALPHA-42` + zero horizontal overflow.
 *   - #6942: Finger held (`touch` pointerdown) on Inbox lists (Unread, All, Todo) sets `data-finger-held` on `<html>`, disables text selection (`userSelect === 'none'`), selects nothing, and releases cleanly on lift.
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
  reloadWithRetry,
  saveShot,
  signInPage,
  writePointReport,
  type PageIssueLog,
} from './rc34Row7Client';
import { Rc36Row9ManagedHarness, saveDiagnosticBundle, waitAllVisibleImagesLoaded } from './rc36Row9Client';

interface R14Seed {
  sel_msg_id: string;
  stranger_cards: {
    desk_send: { letter_id: string; address: string };
    desk_decline: { letter_id: string; address: string };
    phone_send: { letter_id: string; address: string };
  };
  archived_count: number;
  inbox_ids: string[];
  p4_session_id: string;
  runtime_info: {
    vibe_file: string;
    ui_dist: string;
    wheel_run: boolean;
    wheel_sha256: string;
    version: string;
  };
}

async function caretOf(page: Page, msgId: string, needle: string, offset: number): Promise<{ x: number; y: number }> {
  return page.evaluate(
    ({ id, text, off }) => {
      const root = document.querySelector(`[data-message-id="${id}"]`);
      if (!root) throw new Error(`Message ${id} not found`);
      const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
      let node: Node | null;
      while ((node = walker.nextNode())) {
        const val = node.textContent || '';
        const idx = val.indexOf(text);
        if (idx >= 0) {
          const range = document.createRange();
          const pos = Math.min(val.length, idx + off);
          range.setStart(node, pos);
          range.setEnd(node, Math.min(val.length, pos + 1));
          const r = range.getBoundingClientRect();
          if (r.width > 0 || r.height > 0) {
            return { x: r.left + Math.min(2, r.width / 2), y: r.top + r.height / 2 };
          }
        }
      }
      throw new Error(`Text "${text}" not found inside message ${id}`);
    },
    { id: msgId, text: needle, off: offset },
  );
}

test('rc42 Row 14 (#6942, #6944, #6949, #6952, #6938): Page changes + Stranger Avibe card (Desktop + Phone)', async ({
  browser,
}, testInfo) => {
  test.setTimeout(240_000);
  const engine = testInfo.project.name;
  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/rc42-row14-reports', engine, 'r14-pages');
  const harness = new Rc36Row9ManagedHarness<R14Seed>();
  const info = await harness.start('r14_rc42_pages');
  const origin = info.instances.a.origin;
  const seed = info.seed_meta;

  const violations: EgressViolation[] = [];
  const issues: PageIssueLog = { consoleErrors: [], proxyDrops: [], pageErrors: [], httpErrors: [], retries: 0 };
  const faults: string[] = [];
  const shots: string[] = [];
  const observations: Record<string, unknown> = {
    runtime_info: seed.runtime_info,
    archived_seeded: seed.archived_count,
  };
  let egress: unknown = null;

  try {
    await harness.controlPost('/__control/set-language', { language: 'zh' });

    // =========================================================================
    // PART A: DESKTOP (1440x900)
    // =========================================================================
    const ctxDesk = await browser.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP, colorScheme: 'dark' });
    await ctxDesk.addInitScript(() => {
      try {
        if (!window.localStorage.getItem('vibe-remote-theme')) {
          window.localStorage.setItem('vibe-remote-theme', 'dark');
        }
      } catch {}
    });
    violations.push(...(await installBrowserLoopbackGuard(ctxDesk)));
    const loginDesk = await ctxDesk.newPage();
    await signInPage(loginDesk, origin);
    await loginDesk.close();

    const desk = await ctxDesk.newPage();
    attachIssueTracker(desk, issues);

    // -------------------------------------------------------------------------
    // 1. #6952: Scrolled Bots strip upper edge hides row-1 names & keeps row-2 unread counts whole (Dark & Light)
    // -------------------------------------------------------------------------
    await gotoWithRetry(desk, `${origin}/inbox`, 25_000, issues);
    const scroller = desk.locator('aside .bot-strip-scroller').first();
    await expect(scroller).toBeVisible({ timeout: 15_000 });
    await expect(desk.locator('aside [data-bot-handle]')).toHaveCount(8, { timeout: 12_000 });

    const measure6952 = async (theme: 'dark' | 'light') => {
      await desk.evaluate((t) => window.localStorage.setItem('vibe-remote-theme', t), theme);
      await desk.emulateMedia({ colorScheme: theme });
      await reloadWithRetry(desk, 25_000, issues);
      await expect(scroller).toBeVisible({ timeout: 15_000 });
      await expect(desk.locator('aside [data-bot-handle]')).toHaveCount(8, { timeout: 12_000 });
      await desk.waitForTimeout(250);
      await expect
        .poll(async () => scroller.evaluate((n) => n.scrollHeight > n.clientHeight + 1), { timeout: 10_000 })
        .toBe(true);
      await expect
        .poll(
          async () => {
            const box = (await scroller.boundingBox())!;
            await desk.mouse.move(box.x + box.width / 2, box.y + Math.min(80, box.height / 2));
            await desk.mouse.wheel(0, 220);
            return scroller.evaluate((n) => n.scrollTop);
          },
          { timeout: 10_000 },
        )
        .toBeGreaterThan(20);
      await expect(scroller).toHaveClass(/bot-strip-more-above/, { timeout: 5_000 });
      await expect(scroller).not.toHaveClass(/bot-strip-more-below/, { timeout: 5_000 });
      await desk.mouse.move(900, 600);
      await desk.waitForTimeout(200);
      const edge = await scroller.evaluate((node) => {
        const top = node.getBoundingClientRect().top;
        const slots = Array.from(node.children).map((s) => s.getBoundingClientRect());
        const above = slots.filter((s) => s.top < top);
        const below = slots.filter((s) => s.top >= top);
        const cssAbove = parseFloat(getComputedStyle(node).getPropertyValue('--bot-strip-above'));
        return {
          cssAbove,
          closed: cssAbove - 1,
          letters: above.length ? Math.round((Math.max(...above.map((s) => s.bottom - top)) - 1.5) * 100) / 100 : -99,
          counts: below.length ? Math.round((Math.min(...below.map((s) => s.top - top)) - 4) * 100) / 100 : 999,
          scrollTop: Math.round(node.scrollTop),
        };
      });
      await waitAllVisibleImagesLoaded(desk);
      shots.push(await saveShot(desk, outDir, `desk-6952-bots-scrolled-${theme}.png`));
      return edge;
    };

    const edgeDark = await measure6952('dark');
    const edgeLight = await measure6952('light');
    // Return to dark for remaining shots
    await desk.evaluate(() => window.localStorage.setItem('vibe-remote-theme', 'dark'));
    await desk.emulateMedia({ colorScheme: 'dark' });

    observations['pr6952_bots_upper_edge'] = { dark: edgeDark, light: edgeLight };
    for (const [label, e] of [['dark', edgeDark], ['light', edgeLight]] as const) {
      if (e.letters > e.closed || e.counts < e.closed) {
        faults.push(`#6952 (${label}) FAILED: letters=${e.letters}, counts=${e.counts}, closed=${e.closed}`);
      }
    }

    // -------------------------------------------------------------------------
    // 2. #6944: Selection toolbar waits for release through pauses, hides on new drag, appears on release outside
    // -------------------------------------------------------------------------
    await gotoWithRetry(desk, `${origin}/chat/ses_main`, 25_000, issues);
    // Wait for stranger cards above to finish hydrating before measuring caret coordinates on selRow!
    await expect(desk.locator(`[data-send-card="${seed.stranger_cards.desk_send.letter_id}"]`).first()).toBeVisible({ timeout: 15_000 });
    const selRow = desk.locator(`[data-message-id="${seed.sel_msg_id}"]`).first();
    await expect(selRow).toBeVisible({ timeout: 15_000 });
    await selRow.evaluate((el) => el.scrollIntoView({ block: 'center' }));
    await desk.waitForTimeout(450);

    const toolbar = desk.getByRole('toolbar');
    const fromPt = await caretOf(desk, seed.sel_msg_id, 'Before', 0);
    const midPt = await caretOf(desk, seed.sel_msg_id, 'words', 2);
    const toPt = await caretOf(desk, seed.sel_msg_id, 'carefully', 5);
    const otherPt = await caretOf(desk, seed.sel_msg_id, '前面', 0);

    await desk.evaluate(() => {
      const seen = { down: false, whileDown: 0 };
      Object.assign(window, { __r14Seen: seen });
      window.addEventListener('pointermove', (ev) => { seen.down = ev.buttons === 1; }, true);
      window.addEventListener('pointerup', () => { seen.down = false; }, true);
      const tick = () => {
        if (seen.down && document.querySelector('[role="toolbar"]') && !window.getSelection()?.isCollapsed) {
          seen.whileDown += 1;
        }
        requestAnimationFrame(tick);
      };
      tick();
    });

    await desk.mouse.move(fromPt.x, fromPt.y);
    await desk.mouse.down();
    await desk.mouse.move(midPt.x, midPt.y, { steps: 6 });
    await desk.waitForTimeout(800);
    await desk.mouse.move(toPt.x, toPt.y, { steps: 6 });
    await desk.waitForTimeout(800);
    const countWhileDown1 = await toolbar.count();
    await desk.mouse.up();
    await expect(toolbar).toBeVisible({ timeout: 5_000 });
    shots.push(await saveShot(desk, outDir, 'desk-6944-selection-toolbar.png'));

    // New drag outside selection hides old toolbar at once and waits for release
    await desk.mouse.move(otherPt.x, otherPt.y);
    await desk.mouse.down();
    await desk.mouse.move(otherPt.x + 80, otherPt.y, { steps: 6 });
    const countOnNewDrag = await toolbar.count();
    await desk.waitForTimeout(600);
    const countStillDown2 = await toolbar.count();
    await desk.mouse.up();
    await expect(toolbar).toBeVisible({ timeout: 5_000 });

    // Release outside viewport still brings toolbar
    await desk.mouse.click(900, 120);
    await expect(toolbar).toHaveCount(0, { timeout: 5_000 });
    await desk.mouse.move(fromPt.x, fromPt.y);
    await desk.mouse.down();
    await desk.mouse.move(toPt.x, toPt.y, { steps: 6 });
    await desk.mouse.move(1460, toPt.y, { steps: 3 });
    await desk.mouse.up();
    await desk.mouse.move(toPt.x, toPt.y + 120);
    await expect(toolbar).toBeVisible({ timeout: 5_000 });
    const whileDownFrames = await desk.evaluate(() => (window as unknown as { __r14Seen: { whileDown: number } }).__r14Seen.whileDown);

    // Clear selection cleanly
    await desk.mouse.click(900, 120);
    await expect(toolbar).toHaveCount(0, { timeout: 5_000 });

    observations['pr6944_selection_toolbar'] = {
      countWhileDown1,
      countOnNewDrag,
      countStillDown2,
      whileDownFrames,
      outsideReleaseShowed: true,
    };
    if (countWhileDown1 !== 0 || countOnNewDrag !== 0 || countStillDown2 !== 0 || whileDownFrames > 3) {
      faults.push(`#6944 FAILED: ${JSON.stringify(observations['pr6944_selection_toolbar'])}`);
    }

    // -------------------------------------------------------------------------
    // 3. #6938 (Desktop): Non-friend Avibe letter card in chat (发送 + 不发, NO 加进通讯录)
    // -------------------------------------------------------------------------
    const cardSendLoc = desk.locator(`[data-send-card="${seed.stranger_cards.desk_send.letter_id}"]`).first();
    const cardDeclineLoc = desk.locator(`[data-send-card="${seed.stranger_cards.desk_decline.letter_id}"]`).first();
    await expect(cardSendLoc).toBeVisible({ timeout: 15_000 });
    await cardSendLoc.scrollIntoViewIfNeeded();
    await desk.waitForTimeout(250);

    const deskSendCardText = (await cardSendLoc.innerText()).trim();
    const deskHasAddContactBtn = await cardSendLoc.getByRole('button', { name: /加进通讯录|Add to contacts/i }).count();
    const deskHasSendBtn = await cardSendLoc.getByRole('button', { name: '发送', exact: true }).count();
    const deskHasDeclineBtn = await cardSendLoc.getByRole('button', { name: '不发', exact: true }).count();
    await waitAllVisibleImagesLoaded(desk);
    shots.push(await saveShot(desk, outDir, 'desk-6938-stranger-card.png'));

    // Click 发送 -> real POST /api/mail/sending/decide -> 200 -> [data-letter-delivery="waiting"]
    const sendDecideP = desk.waitForResponse(
      (r) => r.url().includes('/api/mail/sending/decide') && r.request().method() === 'POST',
      { timeout: 12_000 },
    );
    await cardSendLoc.getByRole('button', { name: '发送', exact: true }).click();
    const sendDecideStatus = (await sendDecideP).status();
    await expect(cardSendLoc.locator('[data-letter-delivery="waiting"]')).toBeVisible({ timeout: 10_000 });
    const sendBtnsAfter = await cardSendLoc.getByRole('button', { name: '发送', exact: true }).count();

    // Click 不发 on second card -> real POST /api/mail/sending/decide -> 200 -> buttons gone
    await cardDeclineLoc.scrollIntoViewIfNeeded();
    const declineDecideP = desk.waitForResponse(
      (r) => r.url().includes('/api/mail/sending/decide') && r.request().method() === 'POST',
      { timeout: 12_000 },
    );
    await cardDeclineLoc.getByRole('button', { name: '不发', exact: true }).click();
    const declineDecideStatus = (await declineDecideP).status();
    await expect(cardDeclineLoc.getByRole('button', { name: '不发', exact: true })).toHaveCount(0, { timeout: 10_000 });

    observations['pr6938_desk_stranger_card'] = {
      addressShown: deskSendCardText.includes('bob@two'),
      strangerNoticeShown: deskSendCardText.includes('不在通讯录里'),
      bodyShown: deskSendCardText.includes('我们要十箱'),
      deskHasAddContactBtn,
      deskHasSendBtn,
      deskHasDeclineBtn,
      sendDecideStatus,
      sendBtnsAfter,
      declineDecideStatus,
    };
    if (
      !deskSendCardText.includes('bob@two') ||
      !deskSendCardText.includes('不在通讯录里') ||
      !deskSendCardText.includes('我们要十箱') ||
      deskHasAddContactBtn !== 0 ||
      deskHasSendBtn !== 1 ||
      deskHasDeclineBtn !== 1 ||
      sendDecideStatus !== 200 ||
      sendBtnsAfter !== 0 ||
      declineDecideStatus !== 200
    ) {
      faults.push(`#6938 (Desktop) FAILED: ${JSON.stringify(observations['pr6938_desk_stranger_card'])}`);
    }

    // -------------------------------------------------------------------------
    // 4. #6949 (Desktop): /archived wide layout, server-paged scroll + windowing, server search, restore
    // -------------------------------------------------------------------------
    await gotoWithRetry(desk, `${origin}/archived`, 25_000, issues);
    const archPage = desk.locator('[data-archived-page]').first();
    await expect(archPage).toBeVisible({ timeout: 15_000 });
    const archList = desk.locator('[data-archived-layout]').first();
    await expect(archList).toBeVisible({ timeout: 15_000 });
    await expect(archList).toHaveAttribute('data-archived-layout', 'wide', { timeout: 10_000 });
    await expect(desk.locator('[data-archived-row]').first()).toBeVisible({ timeout: 12_000 });
    await desk.waitForTimeout(300);

    const archBoxWidth = Math.round((await archPage.boundingBox())!.width);
    const archHeaderCountText = (await archPage.locator('[role="status"]').first().innerText()).trim();
    await waitAllVisibleImagesLoaded(desk);
    shots.push(await saveShot(desk, outDir, 'desk-6949-archived-wide.png'));

    // Scroll down to load next pages & trigger row windowing!
    for (let s = 0; s < 8; s++) {
      await desk.evaluate(() => {
        const shell = document.getElementById('app-shell-scroll');
        const owner = shell && getComputedStyle(shell).overflowY !== 'visible' ? shell : document.scrollingElement!;
        owner.scrollTop += 1200;
      });
      await desk.waitForTimeout(250);
    }
    await expect
      .poll(async () => Number((await archList.getAttribute('data-archived-loaded')) ?? '0'), { timeout: 12_000 })
      .toBeGreaterThanOrEqual(60);
    const loadedAfterScroll = Number((await archList.getAttribute('data-archived-loaded')) ?? '0');
    const renderedRowsWhileWindowed = await desk.locator('[data-archived-row]').count();
    const spacerCount = await desk.locator('[data-archived-spacer]').count();

    // Server-paged search for ALPHA-68 (on page 3, NOT in initial 30!)
    const searchInput = desk.locator('input[placeholder*="搜索"]').first();
    await searchInput.scrollIntoViewIfNeeded();
    const searchRespP = desk.waitForResponse(
      (r) => r.url().includes('/api/archived-chats') && r.url().includes('q=ALPHA-68'),
      { timeout: 12_000 },
    );
    await searchInput.fill('ALPHA-68');
    expect((await searchRespP).status()).toBe(200);
    await expect(desk.locator('[data-archived-row]')).toHaveCount(1, { timeout: 10_000 });
    await expect(desk.locator('[data-archived-row]').first()).toContainText('星际归档验证ALPHA-68');
    const searchCountText = (await archPage.locator('[role="status"]').first().innerText()).trim();

    // Unmatched search shows empty search copy
    const emptyRespP = desk.waitForResponse(
      (r) => r.url().includes('/api/archived-chats') && r.url().includes('q=NO_MATCH_ZZZ999'),
      { timeout: 12_000 },
    );
    await searchInput.fill('NO_MATCH_ZZZ999');
    expect((await emptyRespP).status()).toBe(200);
    await expect(archPage).toContainText(/没有找到匹配的(已归档会话|已结束话题)/, { timeout: 10_000 });

    // Clear search -> full list returns
    const clearBtn = archPage.getByRole('button', { name: /清空搜索|Clear search/i }).first();
    await clearBtn.click();
    await expect(desk.locator('[data-archived-row]').first()).toBeVisible({ timeout: 10_000 });
    const countAfterClear = (await archPage.locator('[role="status"]').first().innerText()).trim();

    // Restore 1 archived chat -> disappears from /archived cleanly
    const firstArchRow = desk.locator('[data-archived-row]').first();
    const firstArchId = (await firstArchRow.getAttribute('data-archived-row'))!;
    const restoreBtn = desk.locator(`[data-archived-restore="${firstArchId}"]`).first();
    await restoreBtn.click();
    await expect(desk.locator(`[data-archived-row="${firstArchId}"]`)).toHaveCount(0, { timeout: 10_000 });

    observations['pr6949_desk_archived'] = {
      archBoxWidth,
      archHeaderCountText,
      loadedAfterScroll,
      renderedRowsWhileWindowed,
      spacerCount,
      searchCountText,
      countAfterClear,
      restoredId: firstArchId,
    };
    if (
      archBoxWidth < 900 ||
      !archHeaderCountText.includes('75') ||
      loadedAfterScroll < 60 ||
      spacerCount < 1 ||
      renderedRowsWhileWindowed >= loadedAfterScroll ||
      !searchCountText.includes('1')
    ) {
      faults.push(`#6949 (Desktop) FAILED: ${JSON.stringify(observations['pr6949_desk_archived'])}`);
    }

    await desk.close().catch(() => {});
    await ctxDesk.close().catch(() => {});

    // =========================================================================
    // PART B: PHONE (390x844, Dark) — #6942 + #6949 compact + #6938 mobile card
    // =========================================================================
    const ctxPhone = await browser.newContext({ ignoreHTTPSErrors: true, viewport: PHONE, colorScheme: 'dark', hasTouch: true });
    await ctxPhone.addInitScript(() => {
      try {
        window.localStorage.setItem('vibe-remote-theme', 'dark');
      } catch {}
    });
    violations.push(...(await installBrowserLoopbackGuard(ctxPhone)));
    const loginPh = await ctxPhone.newPage();
    await signInPage(loginPh, origin);
    await loginPh.close();

    const phone = await ctxPhone.newPage();
    attachIssueTracker(phone, issues);

    // -------------------------------------------------------------------------
    // 5. #6942 (Phone): Finger held on Inbox lists (Unread, All, Todo) sets data-finger-held & selects nothing
    // -------------------------------------------------------------------------
    await gotoWithRetry(phone, `${origin}/inbox`, 25_000, issues);
    await expect(phone.locator('[data-inbox-session-id]').first()).toBeVisible({ timeout: 15_000 });

    const testFingerHoldOn = async (tab: 'unread' | 'all' | 'todo', rowSelector: string) => {
      await phone.locator(`[data-inbox-filter="${tab}"]:visible`).first().click();
      await expect(phone.locator(`[data-inbox-filter="${tab}"]:visible`).first()).toHaveAttribute('aria-selected', 'true', { timeout: 8_000 });
      await expect(phone.locator(rowSelector).first()).toBeVisible({ timeout: 10_000 });
      return phone.evaluate((sel) => {
        const el = document.querySelector<HTMLElement>(sel)!;
        const down = new PointerEvent('pointerdown', { bubbles: true, cancelable: true, pointerType: 'touch', pointerId: 7, isPrimary: true });
        el.dispatchEvent(down);
        const heldWhileDown = document.documentElement.hasAttribute('data-finger-held');
        const st = getComputedStyle(el);
        const userSelect = st.userSelect || '';
        const webkitUserSelect = st.getPropertyValue('-webkit-user-select') || (st as unknown as Record<string, string>).webkitUserSelect || '';
        const rootWebkitUserSelect = getComputedStyle(document.documentElement).getPropertyValue('-webkit-user-select') || '';
        const effectiveNone = userSelect === 'none' || webkitUserSelect === 'none';
        const selectedWhileDown = window.getSelection()?.toString() ?? '';
        const up = new PointerEvent('pointerup', { bubbles: true, cancelable: true, pointerType: 'touch', pointerId: 7, isPrimary: true });
        window.dispatchEvent(up);
        const heldAfterUp = document.documentElement.hasAttribute('data-finger-held');
        return { heldWhileDown, userSelect, webkitUserSelect, rootWebkitUserSelect, effectiveNone, selectedWhileDown, heldAfterUp };
      }, rowSelector);
    };

    const holdUnread = await testFingerHoldOn('unread', '[data-inbox-session-id]');
    const holdAll = await testFingerHoldOn('all', '[data-inbox-session-id]');
    const holdTodo = await testFingerHoldOn('todo', '[data-todo]');
    observations['pr6942_phone_finger_hold'] = { unread: holdUnread, all: holdAll, todo: holdTodo };
    for (const [tab, r] of [['unread', holdUnread], ['all', holdAll], ['todo', holdTodo]] as const) {
      if (!r.heldWhileDown || !r.effectiveNone || r.selectedWhileDown !== '' || r.heldAfterUp) {
        faults.push(`#6942 (Phone ${tab}) FAILED: ${JSON.stringify(r)}`);
      }
    }

    // -------------------------------------------------------------------------
    // 6. #6949 (Phone): /archived compact layout, search ALPHA-42, zero horizontal overflow
    // -------------------------------------------------------------------------
    await gotoWithRetry(phone, `${origin}/archived`, 25_000, issues);
    const phoneArchList = phone.locator('[data-archived-layout]').first();
    await expect(phoneArchList).toBeVisible({ timeout: 15_000 });
    await expect(phoneArchList).toHaveAttribute('data-archived-layout', 'compact', { timeout: 10_000 });
    await expect(phone.locator('[data-archived-row]').first()).toBeVisible({ timeout: 10_000 });
    const phoneArchOverflow = await phone.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    const phoneSearch = phone.locator('input[placeholder*="搜索"]').first();
    const pSearchP = phone.waitForResponse(
      (r) => r.url().includes('/api/archived-chats') && r.url().includes('q=ALPHA-42'),
      { timeout: 12_000 },
    );
    await phoneSearch.fill('ALPHA-42');
    expect((await pSearchP).status()).toBe(200);
    await expect(phone.locator('[data-archived-row]')).toHaveCount(1, { timeout: 10_000 });
    await expect(phone.locator('[data-archived-row]').first()).toContainText('星际归档验证ALPHA-42');
    await waitAllVisibleImagesLoaded(phone);
    shots.push(await saveShot(phone, outDir, 'phone-6949-archived.png'));
    observations['pr6949_phone_archived'] = { layout: 'compact', overflowPx: phoneArchOverflow, alpha42Found: true };
    if (phoneArchOverflow > 2) {
      faults.push(`#6949 (Phone) horizontal overflow: ${phoneArchOverflow}px`);
    }

    // -------------------------------------------------------------------------
    // 7. #6938 (Phone): Non-friend Avibe stranger card on 390px phone -> 发送 -> waiting
    // -------------------------------------------------------------------------
    await gotoWithRetry(phone, `${origin}/chat/ses_main`, 25_000, issues);
    const phoneCard = phone.locator(`[data-send-card="${seed.stranger_cards.phone_send.letter_id}"]`).first();
    await expect(phoneCard).toBeVisible({ timeout: 15_000 });
    await phoneCard.scrollIntoViewIfNeeded();
    await phone.waitForTimeout(250);
    const phoneCardText = (await phoneCard.innerText()).trim();
    const phoneCardAddBtn = await phoneCard.getByRole('button', { name: /加进通讯录|Add to contacts/i }).count();
    const phoneCardOverflow = await phone.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    await waitAllVisibleImagesLoaded(phone);
    shots.push(await saveShot(phone, outDir, 'phone-6938-stranger-card.png'));

    const pDecideP = phone.waitForResponse(
      (r) => r.url().includes('/api/mail/sending/decide') && r.request().method() === 'POST',
      { timeout: 12_000 },
    );
    await phoneCard.getByRole('button', { name: '发送', exact: true }).click();
    const phoneDecideStatus = (await pDecideP).status();
    await expect(phoneCard.locator('[data-letter-delivery="waiting"]')).toBeVisible({ timeout: 10_000 });

    observations['pr6938_phone_stranger_card'] = {
      addressShown: phoneCardText.includes('dave@four'),
      strangerNoticeShown: phoneCardText.includes('不在通讯录里'),
      phoneCardAddBtn,
      phoneCardOverflow,
      phoneDecideStatus,
    };
    if (
      !phoneCardText.includes('dave@four') ||
      !phoneCardText.includes('不在通讯录里') ||
      phoneCardAddBtn !== 0 ||
      phoneCardOverflow > 2 ||
      phoneDecideStatus !== 200
    ) {
      faults.push(`#6938 (Phone) FAILED: ${JSON.stringify(observations['pr6938_phone_stranger_card'])}`);
    }

    await phone.close().catch(() => {});
    await ctxPhone.close().catch(() => {});

    // Count & filter expected non-gateway provenance 409s
    const prov409 = issues.httpErrors.filter(
      (e) => e.status === 409 && e.url.includes('/api/models/turns/') && e.url.includes('/provenance'),
    );
    observations['non-gateway-provenance-409'] = prov409.length;
    if (prov409.length > 0) {
      issues.httpErrors = issues.httpErrors.filter(
        (e) => !(e.status === 409 && e.url.includes('/api/models/turns/') && e.url.includes('/provenance')),
      );
      issues.consoleErrors = issues.consoleErrors.filter((c) => !/409/.test(c));
    }

    egress = await assertZeroLoopbackViolations(
      harness as unknown as Parameters<typeof assertZeroLoopbackViolations>[0],
      violations,
    );
    expect(issues.consoleErrors, `R14 console errors: ${JSON.stringify(issues.consoleErrors)}`).toEqual([]);
    expect(issues.pageErrors, `R14 page errors: ${JSON.stringify(issues.pageErrors)}`).toEqual([]);
    expect(issues.httpErrors, `R14 HTTP errors: ${JSON.stringify(issues.httpErrors)}`).toEqual([]);
    expect(faults, `R14 faults:\n${faults.join('\n')}`).toEqual([]);
  } catch (err) {
    faults.push(`Uncaught error: ${String(err).slice(0, 400)}`);
    throw err;
  } finally {
    if (faults.length || issues.httpErrors.length || issues.consoleErrors.length || issues.pageErrors.length) {
      await saveDiagnosticBundle(harness, outDir);
    }
    await writePointReport(outDir, 'r14-pages', engine, { faults, issues, observations, shots, egress });
    await harness.stop();
  }
});
