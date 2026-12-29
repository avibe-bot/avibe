/**
 * rc43 Row g — The Page's Four (#6942, #6944, #6949, #6952) + Desktop/Phone Shell Glow (#6980)
 * + Unified List Row Long-Press (#6977), real hosted service, Chromium + WebKit, Desktop + Phone:
 *   - #6980: Console & Settings glows render on fixed `-z-10` backdrop on desktop (Dark & Light) and
 *            outer shell on phone; zero `background-attachment: fixed` anywhere in DOM; `<main>` stays
 *            transparent while scrolling; flat home `/` has no glow backdrop.
 *   - #6977: Unified `useRowLongPress` on phone (`hasTouch: true`) for Todo rows (`/inbox` -> `待办`)
 *            and Topic rows (`/projects`): touch hold >= 480ms opens sheet, sets/clears `data-finger-held`,
 *            swallows trailing click, zero selection; move > 8px cancels hold; short tap navigates;
 *            desktop sidebar topic row right-click menu opens cleanly.
 *   - #6952: Scrolled Bots strip upper mask hides row-1 names (`letters <= 16.5`) while leaving row-2
 *            unread counts whole (`counts >= 16.5`) in Dark & Light.
 *   - #6944: Selection toolbar waits for release through pauses, hides at once on new drag, appears on
 *            release outside viewport right edge.
 *   - #6949: `/archived` wide desktop (`>= 900px`), 75 archived rows, scroll pagination + windowing,
 *            server search `ALPHA-68`, empty search, restore; Phone compact layout + `ALPHA-42` + 0 overflow.
 *   - #6942: Finger held on Inbox `未读`/`全部`/`待办` sets `data-finger-held`, `-webkit-user-select: none`,
 *            selects nothing, clears on lift.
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

async function auditShellGlow(page: Page) {
  return page.evaluate(() => {
    const glow = document.querySelector<HTMLElement>('[data-app-shell-glow]');
    const main = document.querySelector<HTMLElement>('main');
    const htmlStyle = getComputedStyle(document.documentElement);
    const mainStyle = main ? getComputedStyle(main) : null;
    const glowStyle = glow ? getComputedStyle(glow) : null;
    const glowRect = glow ? glow.getBoundingClientRect() : null;
    const outerShell = main?.parentElement?.parentElement ?? null;
    const outerStyle = outerShell ? getComputedStyle(outerShell) : null;

    // Walk every visible element on the page and count any `background-attachment: fixed`
    const fixedEls: string[] = [];
    for (const el of Array.from(document.querySelectorAll<HTMLElement>('*'))) {
      const s = getComputedStyle(el);
      if (s.display === 'none') continue;
      if (s.backgroundAttachment && s.backgroundAttachment.includes('fixed')) {
        fixedEls.push(`${el.tagName.toLowerCase()}.${(el.className || '').toString().slice(0, 40)}`);
      }
    }
    return {
      glowKind: glow?.getAttribute('data-app-shell-glow') ?? null,
      glowDisplay: glowStyle?.display ?? null,
      glowPosition: glowStyle?.position ?? null,
      glowZIndex: glowStyle?.zIndex ?? null,
      glowHasImage: Boolean(glowStyle && glowStyle.backgroundImage && glowStyle.backgroundImage !== 'none'),
      glowAttachment: glowStyle?.backgroundAttachment ?? null,
      glowRect: glowRect
        ? { top: Math.round(glowRect.top), left: Math.round(glowRect.left), w: Math.round(glowRect.width), h: Math.round(glowRect.height) }
        : null,
      mainBgImage: mainStyle?.backgroundImage ?? null,
      mainAttachment: mainStyle?.backgroundAttachment ?? null,
      outerHasImage: Boolean(outerStyle && outerStyle.backgroundImage && outerStyle.backgroundImage !== 'none'),
      htmlBgColor: htmlStyle.backgroundColor,
      fixedAttachmentCount: fixedEls.length,
      fixedAttachmentSamples: fixedEls.slice(0, 5),
    };
  });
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

test('rc43 Row g (#6980 glow, #6977 long press, #6942, #6944, #6949, #6952): Desktop + Phone', async ({
  browser,
}, testInfo) => {
  test.setTimeout(240_000);
  const engine = testInfo.project.name;
  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/rc43-rowg-reports', engine, 'rg-pages');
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
    // 1. #6980 (Desktop) + #6952 (Desktop): Fixed backdrop glow (Dark & Light, Settings, Flat /)
    //    + Scrolled Bots strip upper mask
    // -------------------------------------------------------------------------
    await gotoWithRetry(desk, `${origin}/inbox`, 25_000, issues);
    const scroller = desk.locator('aside .bot-strip-scroller').first();
    await expect(scroller).toBeVisible({ timeout: 15_000 });
    await expect(desk.locator('aside [data-bot-handle]')).toHaveCount(8, { timeout: 12_000 });

    const measure6952AndGlow = async (theme: 'dark' | 'light') => {
      await desk.evaluate((t) => window.localStorage.setItem('vibe-remote-theme', t), theme);
      await desk.emulateMedia({ colorScheme: theme });
      await reloadWithRetry(desk, 25_000, issues);
      await expect(scroller).toBeVisible({ timeout: 15_000 });
      await expect(desk.locator('aside [data-bot-handle]')).toHaveCount(8, { timeout: 12_000 });
      await desk.waitForTimeout(250);

      const glow = await auditShellGlow(desk);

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
      shots.push(await saveShot(desk, outDir, `desk-6980-6952-console-${theme}.png`));
      return { glow, edge };
    };

    const resDark = await measure6952AndGlow('dark');
    const resLight = await measure6952AndGlow('light');
    await desk.evaluate(() => window.localStorage.setItem('vibe-remote-theme', 'dark'));
    await desk.emulateMedia({ colorScheme: 'dark' });

    // Check /settings glow (#6980)
    await gotoWithRetry(desk, `${origin}/settings`, 25_000, issues);
    await expect(desk.locator('[data-app-shell-glow="settings"]')).toBeVisible({ timeout: 12_000 });
    await desk.waitForTimeout(250);
    const settingsGlow = await auditShellGlow(desk);
    await waitAllVisibleImagesLoaded(desk);
    shots.push(await saveShot(desk, outDir, 'desk-6980-settings-glow-dark.png'));

    // Check flat home / (#6980: no glow backdrop, zero fixed attachment)
    await gotoWithRetry(desk, `${origin}/`, 25_000, issues);
    await expect(desk.locator('main')).toBeVisible({ timeout: 12_000 });
    await desk.waitForTimeout(250);
    const flatHomeGlow = await auditShellGlow(desk);

    observations['pr6980_desk_glow'] = {
      consoleDark: resDark.glow,
      consoleLight: resLight.glow,
      settingsDark: settingsGlow,
      flatHome: flatHomeGlow,
    };
    observations['pr6952_bots_upper_edge'] = { dark: resDark.edge, light: resLight.edge };

    for (const [label, g] of [['consoleDark', resDark.glow], ['consoleLight', resLight.glow]] as const) {
      if (
        g.glowKind !== 'console' ||
        g.glowPosition !== 'fixed' ||
        !g.glowHasImage ||
        g.glowAttachment === 'fixed' ||
        g.mainBgImage !== 'none' ||
        g.fixedAttachmentCount !== 0
      ) {
        faults.push(`#6980 (${label}) FAILED: ${JSON.stringify(g)}`);
      }
    }
    if (
      settingsGlow.glowKind !== 'settings' ||
      settingsGlow.glowPosition !== 'fixed' ||
      !settingsGlow.glowHasImage ||
      settingsGlow.mainBgImage !== 'none' ||
      settingsGlow.fixedAttachmentCount !== 0
    ) {
      faults.push(`#6980 (settingsDark) FAILED: ${JSON.stringify(settingsGlow)}`);
    }
    if (flatHomeGlow.glowKind !== null || flatHomeGlow.mainBgImage !== 'none' || flatHomeGlow.fixedAttachmentCount !== 0) {
      faults.push(`#6980 (flatHome) FAILED: ${JSON.stringify(flatHomeGlow)}`);
    }
    for (const [label, e] of [['dark', resDark.edge], ['light', resLight.edge]] as const) {
      if (e.letters > e.closed || e.counts < e.closed) {
        faults.push(`#6952 (${label}) FAILED: letters=${e.letters}, counts=${e.counts}, closed=${e.closed}`);
      }
    }

    // Desktop Sidebar Topic Row right-click sanity (#6977: contextmenu not stuck suppressed)
    const projectToggle = desk.locator('aside button', { hasText: /Smoke Worksp/i }).first();
    await expect(projectToggle).toBeVisible({ timeout: 10_000 });
    await projectToggle.click();
    const firstSidebarRow = desk.locator(`aside a[href="/chat/${seed.inbox_ids[0]}"]`).first();
    await expect(firstSidebarRow).toBeVisible({ timeout: 10_000 });
    await firstSidebarRow.click({ button: 'right' });
    const sidebarMenu = desk.locator('[role="menu"]').first();
    await expect(sidebarMenu).toBeVisible({ timeout: 5_000 });
    observations['pr6977_desk_sidebar_contextmenu'] = true;
    await desk.keyboard.press('Escape');
    await expect(sidebarMenu).toHaveCount(0, { timeout: 5_000 });

    // -------------------------------------------------------------------------
    // 2. #6944 (Desktop): Selection toolbar waits for release, hides on new drag, outside right edge
    // -------------------------------------------------------------------------
    await gotoWithRetry(desk, `${origin}/chat/ses_main`, 25_000, issues);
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
      Object.assign(window, { __rgSeen: seen });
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

    await desk.mouse.move(otherPt.x, otherPt.y);
    await desk.mouse.down();
    await desk.mouse.move(otherPt.x + 80, otherPt.y, { steps: 6 });
    const countOnNewDrag = await toolbar.count();
    await desk.waitForTimeout(600);
    const countStillDown2 = await toolbar.count();
    await desk.mouse.up();
    await expect(toolbar).toBeVisible({ timeout: 5_000 });

    await desk.mouse.click(900, 120);
    await expect(toolbar).toHaveCount(0, { timeout: 5_000 });
    await desk.mouse.move(fromPt.x, fromPt.y);
    await desk.mouse.down();
    await desk.mouse.move(toPt.x, toPt.y, { steps: 6 });
    await desk.mouse.move(1460, toPt.y, { steps: 3 });
    await desk.mouse.up();
    await desk.mouse.move(toPt.x, toPt.y + 120);
    await expect(toolbar).toBeVisible({ timeout: 5_000 });
    const whileDownFrames = await desk.evaluate(() => (window as unknown as { __rgSeen: { whileDown: number } }).__rgSeen.whileDown);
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
    // 3. #6949 (Desktop) + #6980 glow stays viewport-fixed while scrolling /archived!
    // -------------------------------------------------------------------------
    await gotoWithRetry(desk, `${origin}/archived`, 25_000, issues);
    const archPage = desk.locator('[data-archived-page]').first();
    const archList = desk.locator('[data-archived-layout]').first();
    await expect(archList).toHaveAttribute('data-archived-layout', 'wide', { timeout: 15_000 });
    await expect(desk.locator('[data-archived-row]').first()).toBeVisible({ timeout: 12_000 });
    await desk.waitForTimeout(300);

    const archBoxWidth = Math.round((await archPage.boundingBox())!.width);
    const archHeaderCountText = (await archPage.locator('[role="status"]').first().innerText()).trim();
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
    const glowAfterScroll = await auditShellGlow(desk);
    const loadedAfterScroll = Number((await archList.getAttribute('data-archived-loaded')) ?? '0');
    const renderedRowsWhileWindowed = await desk.locator('[data-archived-row]').count();
    const spacerCount = await desk.locator('[data-archived-spacer]').count();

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

    const emptyRespP = desk.waitForResponse(
      (r) => r.url().includes('/api/archived-chats') && r.url().includes('q=NO_MATCH_ZZZ999'),
      { timeout: 12_000 },
    );
    await searchInput.fill('NO_MATCH_ZZZ999');
    expect((await emptyRespP).status()).toBe(200);
    await expect(archPage).toContainText(/没有找到匹配的(已归档会话|已结束话题)/, { timeout: 10_000 });
    await archPage.getByRole('button', { name: /清空搜索|Clear search/i }).first().click();
    await expect(desk.locator('[data-archived-row]').first()).toBeVisible({ timeout: 10_000 });
    const firstArchId = (await desk.locator('[data-archived-row]').first().getAttribute('data-archived-row'))!;
    await desk.locator(`[data-archived-restore="${firstArchId}"]`).first().click();
    await expect(desk.locator(`[data-archived-row="${firstArchId}"]`)).toHaveCount(0, { timeout: 10_000 });

    observations['pr6949_desk_archived'] = {
      archBoxWidth,
      archHeaderCountText,
      loadedAfterScroll,
      renderedRowsWhileWindowed,
      spacerCount,
      searchCountText,
      glowFixedRectAfterScroll: glowAfterScroll.glowRect,
      glowFixedCountAfterScroll: glowAfterScroll.fixedAttachmentCount,
    };
    if (
      archBoxWidth < 900 ||
      !archHeaderCountText.includes('75') ||
      loadedAfterScroll < 60 ||
      spacerCount < 1 ||
      renderedRowsWhileWindowed >= loadedAfterScroll ||
      !searchCountText.includes('1') ||
      glowAfterScroll.fixedAttachmentCount !== 0 ||
      (glowAfterScroll.glowRect?.top ?? -1) !== 0
    ) {
      faults.push(`#6949/#6980 scrolled archived FAILED: ${JSON.stringify(observations['pr6949_desk_archived'])}`);
    }

    await desk.close().catch(() => {});
    await ctxDesk.close().catch(() => {});

    // =========================================================================
    // PART B: PHONE (390x844, Dark, hasTouch: true) — #6980 + #6942 + #6977 + #6949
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
    // 4. #6980 (Phone) + #6942 (Phone finger-hold) + #6977 (Phone Todo long-press!)
    // -------------------------------------------------------------------------
    await gotoWithRetry(phone, `${origin}/inbox`, 25_000, issues);
    await expect(phone.locator('[data-inbox-session-id]').first()).toBeVisible({ timeout: 15_000 });
    await phone.waitForTimeout(250);
    const phoneGlow = await auditShellGlow(phone);
    await waitAllVisibleImagesLoaded(phone);
    shots.push(await saveShot(phone, outDir, 'phone-6980-console-glow.png'));
    observations['pr6980_phone_glow'] = phoneGlow;
    if (
      phoneGlow.glowDisplay !== 'none' ||
      phoneGlow.mainBgImage !== 'none' ||
      phoneGlow.fixedAttachmentCount !== 0
    ) {
      faults.push(`#6980 (Phone) FAILED: ${JSON.stringify(phoneGlow)}`);
    }

    // #6942 finger-hold across unread, all, todo
    const testFingerHoldOn = async (tab: 'unread' | 'all' | 'todo', rowSelector: string) => {
      await phone.locator(`[data-inbox-filter="${tab}"]:visible`).first().click();
      await expect(phone.locator(`[data-inbox-filter="${tab}"]:visible`).first()).toHaveAttribute('aria-selected', 'true', { timeout: 8_000 });
      await expect(phone.locator(rowSelector).first()).toBeVisible({ timeout: 10_000 });
      return phone.evaluate((sel) => {
        const el = document.querySelector<HTMLElement>(sel)!;
        const r = el.getBoundingClientRect();
        const down = new PointerEvent('pointerdown', {
          bubbles: true, cancelable: true, pointerType: 'touch', pointerId: 11, isPrimary: true,
          clientX: r.left + 30, clientY: r.top + r.height / 2,
        });
        el.dispatchEvent(down);
        const heldWhileDown = document.documentElement.hasAttribute('data-finger-held');
        const st = getComputedStyle(el);
        const userSelect = st.userSelect || '';
        const webkitUserSelect = st.getPropertyValue('-webkit-user-select') || '';
        const effectiveNone = userSelect === 'none' || webkitUserSelect === 'none';
        const selectedWhileDown = window.getSelection()?.toString() ?? '';
        window.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, cancelable: true, pointerType: 'touch', pointerId: 11, isPrimary: true }));
        const heldAfterUp = document.documentElement.hasAttribute('data-finger-held');
        return { heldWhileDown, userSelect, webkitUserSelect, effectiveNone, selectedWhileDown, heldAfterUp };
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

    // #6977a: Phone Todo row long-press (>= 480ms) opens action sheet, swallows trailing click, move >8px cancels!
    // We are already on the `todo` tab!
    const todoSel = '[data-todo]';
    // (i) Move > 8px cancels long press -> NO sheet opens
    await phone.evaluate((sel) => {
      const el = document.querySelector<HTMLElement>(sel)!;
      const r = el.getBoundingClientRect();
      el.dispatchEvent(new PointerEvent('pointerdown', {
        bubbles: true, cancelable: true, pointerType: 'touch', pointerId: 21, isPrimary: true,
        clientX: r.left + 40, clientY: r.top + r.height / 2,
      }));
      el.dispatchEvent(new PointerEvent('pointermove', {
        bubbles: true, cancelable: true, pointerType: 'touch', pointerId: 21, isPrimary: true,
        clientX: r.left + 40, clientY: r.top + r.height / 2 + 24,
      }));
    }, todoSel);
    await phone.waitForTimeout(580);
    const todoDialogAfterMove = await phone.locator('[role="dialog"]').count();
    await phone.evaluate(() => {
      window.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, cancelable: true, pointerType: 'touch', pointerId: 21, isPrimary: true }));
    });
    await phone.waitForTimeout(150);

    // (ii) Hold still for 580ms -> sheet opens, trailing synthetic click swallowed (stays on /inbox!), data-finger-held clears on lift
    await phone.evaluate((sel) => {
      const el = document.querySelector<HTMLElement>(sel)!;
      const r = el.getBoundingClientRect();
      el.dispatchEvent(new PointerEvent('pointerdown', {
        bubbles: true, cancelable: true, pointerType: 'touch', pointerId: 22, isPrimary: true,
        clientX: r.left + 40, clientY: r.top + r.height / 2,
      }));
    }, todoSel);
    await phone.waitForTimeout(580);
    const todoSheet = phone.locator('[role="dialog"]').first();
    await expect(todoSheet).toBeVisible({ timeout: 5_000 });
    const todoSelectedOnHold = await phone.evaluate(() => window.getSelection()?.toString() ?? '');
    // Lift finger + trailing synthetic click on the row's link MUST be swallowed (no navigation off /inbox!)
    await phone.evaluate((sel) => {
      const el = document.querySelector<HTMLElement>(sel)!;
      window.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, cancelable: true, pointerType: 'touch', pointerId: 22, isPrimary: true }));
      const link = el.querySelector<HTMLElement>('a');
      link?.click();
    }, todoSel);
    await phone.waitForTimeout(250);
    const todoStayedOnInbox = /\/inbox(\?|$)/.test(phone.url());
    const todoHeldCleared = await phone.evaluate(() => !document.documentElement.hasAttribute('data-finger-held'));
    await waitAllVisibleImagesLoaded(phone);
    shots.push(await saveShot(phone, outDir, 'phone-6977-todo-longpress.png'));
    await phone.keyboard.press('Escape');
    await expect(todoSheet).toHaveCount(0, { timeout: 5_000 });
    // Wait for longPressGuard click-swallow window to expire before testing short tap
    await phone.waitForTimeout(750);
    await phone.locator('[data-todo] a').first().click();
    await expect(phone).toHaveURL(/\/chat\/ses_main/, { timeout: 10_000 });

    observations['pr6977_phone_todo_longpress'] = {
      todoDialogAfterMove,
      sheetOpened: true,
      todoSelectedOnHold,
      todoStayedOnInbox,
      todoHeldCleared,
      shortTapNavigated: true,
    };
    if (todoDialogAfterMove !== 0 || todoSelectedOnHold !== '' || !todoStayedOnInbox || !todoHeldCleared) {
      faults.push(`#6977 (Phone Todo long-press) FAILED: ${JSON.stringify(observations['pr6977_phone_todo_longpress'])}`);
    }

    // -------------------------------------------------------------------------
    // 5. #6977b: Phone Topic row long-press on /projects -> Smoke Workspace!
    // -------------------------------------------------------------------------
    await gotoWithRetry(phone, `${origin}/projects`, 25_000, issues);
    const wsBtn = phone.locator('main button', { hasText: /Smoke Workspace/i }).first();
    await expect(wsBtn).toBeVisible({ timeout: 12_000 });
    await wsBtn.click();
    const topicRowLoc = phone.locator(`main a[href="/chat/${seed.inbox_ids[0]}"]`).first();
    await expect(topicRowLoc).toBeVisible({ timeout: 12_000 });
    const topicSel = `main a[href="/chat/${seed.inbox_ids[0]}"]`;

    // (i) Move > 8px cancels long press
    await phone.evaluate((sel) => {
      const el = document.querySelector<HTMLElement>(sel)!;
      const target = el.closest<HTMLElement>('[data-topic-row]') || el.parentElement || el;
      const r = target.getBoundingClientRect();
      target.dispatchEvent(new PointerEvent('pointerdown', {
        bubbles: true, cancelable: true, pointerType: 'touch', pointerId: 31, isPrimary: true,
        clientX: r.left + 40, clientY: r.top + r.height / 2,
      }));
      target.dispatchEvent(new PointerEvent('pointermove', {
        bubbles: true, cancelable: true, pointerType: 'touch', pointerId: 31, isPrimary: true,
        clientX: r.left + 40, clientY: r.top + r.height / 2 + 24,
      }));
    }, topicSel);
    await phone.waitForTimeout(580);
    const topicDialogAfterMove = await phone.locator('[role="dialog"]').count();
    await phone.evaluate(() => {
      window.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, cancelable: true, pointerType: 'touch', pointerId: 31, isPrimary: true }));
    });
    await phone.waitForTimeout(150);

    // (ii) Hold still for 580ms -> topic action sheet opens, trailing click swallowed, zero selection!
    await phone.evaluate((sel) => {
      const el = document.querySelector<HTMLElement>(sel)!;
      const target = el.closest<HTMLElement>('[data-topic-row]') || el.parentElement || el;
      const r = target.getBoundingClientRect();
      target.dispatchEvent(new PointerEvent('pointerdown', {
        bubbles: true, cancelable: true, pointerType: 'touch', pointerId: 32, isPrimary: true,
        clientX: r.left + 40, clientY: r.top + r.height / 2,
      }));
    }, topicSel);
    await phone.waitForTimeout(580);
    const topicSheet = phone.locator('[role="dialog"]').first();
    await expect(topicSheet).toBeVisible({ timeout: 5_000 });
    const topicSelectedOnHold = await phone.evaluate(() => window.getSelection()?.toString() ?? '');
    await phone.evaluate((sel) => {
      const el = document.querySelector<HTMLElement>(sel)!;
      window.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, cancelable: true, pointerType: 'touch', pointerId: 32, isPrimary: true }));
      el.click();
    }, topicSel);
    await phone.waitForTimeout(250);
    const topicStayedOnProjects = /\/projects(\?|$)/.test(phone.url());
    const topicHeldCleared = await phone.evaluate(() => !document.documentElement.hasAttribute('data-finger-held'));
    await waitAllVisibleImagesLoaded(phone);
    shots.push(await saveShot(phone, outDir, 'phone-6977-topic-longpress.png'));
    await phone.keyboard.press('Escape');
    await expect(topicSheet).toHaveCount(0, { timeout: 5_000 });

    observations['pr6977_phone_topic_longpress'] = {
      topicDialogAfterMove,
      sheetOpened: true,
      topicSelectedOnHold,
      topicStayedOnProjects,
      topicHeldCleared,
    };
    if (topicDialogAfterMove !== 0 || topicSelectedOnHold !== '' || !topicStayedOnProjects || !topicHeldCleared) {
      faults.push(`#6977 (Phone Topic long-press) FAILED: ${JSON.stringify(observations['pr6977_phone_topic_longpress'])}`);
    }

    // -------------------------------------------------------------------------
    // 6. #6949 (Phone): /archived compact layout, search ALPHA-42, zero overflow
    // -------------------------------------------------------------------------
    await gotoWithRetry(phone, `${origin}/archived`, 25_000, issues);
    const phoneArchList = phone.locator('[data-archived-layout]').first();
    await expect(phoneArchList).toHaveAttribute('data-archived-layout', 'compact', { timeout: 15_000 });
    await expect(phone.locator('[data-archived-row]').first()).toBeVisible({ timeout: 10_000 });
    const phoneArchOverflow = await phone.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    const pSearchP = phone.waitForResponse(
      (r) => r.url().includes('/api/archived-chats') && r.url().includes('q=ALPHA-42'),
      { timeout: 12_000 },
    );
    await phone.locator('input[placeholder*="搜索"]').first().fill('ALPHA-42');
    expect((await pSearchP).status()).toBe(200);
    await expect(phone.locator('[data-archived-row]')).toHaveCount(1, { timeout: 10_000 });
    await expect(phone.locator('[data-archived-row]').first()).toContainText('星际归档验证ALPHA-42');
    observations['pr6949_phone_archived'] = { layout: 'compact', overflowPx: phoneArchOverflow, alpha42Found: true };
    if (phoneArchOverflow > 2) {
      faults.push(`#6949 (Phone) horizontal overflow: ${phoneArchOverflow}px`);
    }

    await phone.close().catch(() => {});
    await ctxPhone.close().catch(() => {});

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
    expect(issues.consoleErrors, `Rg console errors: ${JSON.stringify(issues.consoleErrors)}`).toEqual([]);
    expect(issues.pageErrors, `Rg page errors: ${JSON.stringify(issues.pageErrors)}`).toEqual([]);
    expect(issues.httpErrors, `Rg HTTP errors: ${JSON.stringify(issues.httpErrors)}`).toEqual([]);
    expect(faults, `Rg faults:\n${faults.join('\n')}`).toEqual([]);
  } catch (err) {
    faults.push(`Uncaught error: ${String(err).slice(0, 400)}`);
    throw err;
  } finally {
    if (faults.length || issues.httpErrors.length || issues.consoleErrors.length || issues.pageErrors.length) {
      await saveDiagnosticBundle(harness, outDir);
    }
    await writePointReport(outDir, 'rg-pages', engine, { faults, issues, observations, shots, egress });
    await harness.stop();
  }
});
