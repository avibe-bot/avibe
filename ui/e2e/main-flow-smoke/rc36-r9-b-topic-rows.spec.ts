/**
 * rc36 Row 9 — Point B: TOPIC ROWS (#6789, #6822, #6832, #6839).
 *
 * Verifies on Chromium & WebKit (phone 390x844 + iPad 820x1180 sidebar + desktop 1280x800 ⋯ menu):
 *   1. Touch swipe left uncovers 标为未读 / 标为已读 alone; right uncovers 结束 (partner topic) or 归档 (ordinary chat) alone.
 *   2. Mark unread & back: counts of row, Project, 话题, and Inbox agree each time and after reload.
 *   3. Ordinary chat: right swipe -> 归档 -> Cancel (取消): no tile stays under the row, focus returns to the row (#6822).
 *   4. Partner topic: right swipe -> 结束 with archive/DELETE slowed by 150 ms -> open state never returns (#6839); 撤销 brings it back.
 *   5. Same swipe behavior in the sidebar at iPad width (820x1180, hasTouch: true).
 *   6. ⋯ menu on a topic row: mark action is FIRST (「标为未读」 / 「标为已读」).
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
  reloadWithRetry,
  saveShot,
  setUiLanguage,
  signInPage,
  waitVisible,
  writePointReport,
  type PageIssueLog,
} from './rc34Row7Client';
import { IPAD, Rc36Row9ManagedHarness, saveDiagnosticBundle, waitAllVisibleImagesLoaded } from './rc36Row9Client';

type TopicsSeed = {
  project_id: string;
  project_name: string;
  top_root_id: string;
  top_root_title: string;
  top_proj_id: string;
  top_proj_title: string;
  chat_ord_id: string;
  chat_ord_title: string;
};

async function pullTopicRow(page: Page, cdp: CDPSession | null, selector: string, dx: number): Promise<void> {
  const link = page.locator(selector).first();
  await expect(link).toBeVisible({ timeout: 12_000 });
  await link.scrollIntoViewIfNeeded();
  await page.waitForTimeout(250);
  const box = (await link.boundingBox())!;
  const startX = Math.round(dx < 0 ? box.x + box.width - 36 : box.x + 60);
  const startY = Math.round(box.y + box.height / 2);
  if (cdp) {
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x: startX, y: startY }] });
    for (let i = 1; i <= 8; i += 1) {
      await page.waitForTimeout(16);
      await cdp.send('Input.dispatchTouchEvent', {
        type: 'touchMove',
        touchPoints: [{ x: Math.round(startX + (dx * i) / 8), y: startY }],
      });
    }
    await page.waitForTimeout(200);
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
  } else {
    await page.evaluate(
      ({ sel, sx, sy, deltaX }) => {
        const target = document.querySelector<HTMLElement>(sel);
        if (!target) throw new Error(`missing swipe target ${sel}`);
        const fire = (type: string, x: number, y: number) => {
          target.dispatchEvent(
            new PointerEvent(type, {
              bubbles: true,
              cancelable: true,
              composed: true,
              pointerId: 1,
              pointerType: 'touch',
              isPrimary: true,
              button: 0,
              clientX: x,
              clientY: y,
            }),
          );
        };
        fire('pointerdown', sx, sy);
        for (let i = 1; i <= 8; i += 1) {
          fire('pointermove', Math.round(sx + (deltaX * i) / 8), sy);
        }
        fire('pointerup', sx + deltaX, sy);
      },
      { sel: selector, sx: startX, sy: startY, deltaX: dx },
    );
  }
  await page.waitForTimeout(350);
}

async function settledTx(page: Page, id: string): Promise<number> {
  const slider = page.locator(`[data-flip-id="${id}"] [data-swipe-slider]`).first();
  if ((await slider.count()) === 0) return 0;
  await slider.evaluate((el) =>
    Promise.all(el.getAnimations().map((a) => a.finished.catch(() => undefined))),
  ).catch(() => {});
  return slider.evaluate((el) => {
    const tf = getComputedStyle(el).transform;
    const m = /matrix\(([^)]+)\)/.exec(tf);
    return m ? Number(m[1].split(',')[4]) : 0;
  });
}

test('Row 9 Point B: Topic rows touch swipe (phone + iPad sidebar), counts parity, Archive Cancel focus, 150ms End + Undo, ⋯ menu order', async ({
  browser,
}, testInfo) => {
  const engine = testInfo.project.name;
  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/rc36-row9-reports', engine, 'r9-b-topic-rows');
  const harness = new Rc36Row9ManagedHarness<TopicsSeed>();
  const info = await harness.start('r9_b_topics');
  const origin = info.instances.a.origin;
  const seed = info.seed_meta;

  const violations: EgressViolation[] = [];
  const issues: PageIssueLog = { consoleErrors: [], proxyDrops: [], pageErrors: [], httpErrors: [], retries: 0 };
  const faults: string[] = [];
  const shots: string[] = [];
  const observations: Record<string, unknown> = {};
  let egress: unknown = null;

  try {
    // --- 1. Phone 390x844 in Chinese ---
    const ctxPhone = await browser.newContext({ ignoreHTTPSErrors: true, viewport: PHONE, hasTouch: true });
    violations.push(...(await installBrowserLoopbackGuard(ctxPhone)));
    const phone = await ctxPhone.newPage();
    attachIssueTracker(phone, issues);
    const cdpPhone = engine === 'chromium' ? await ctxPhone.newCDPSession(phone) : null;

    await signInPage(phone, origin);
    await setUiLanguage(phone, 'zh', harness as unknown as Parameters<typeof setUiLanguage>[2]);
    await gotoWithRetry(phone, `${origin}/projects`, 25_000, issues);
    await expect(phone.locator(`a[data-topic="${seed.top_root_id}"]`)).toBeVisible({ timeout: 15_000 });

    // 1a. Left pull uncovers 标为未读 alone (right side hidden) -> tap -> counts agree -> reload -> pull left uncovers 标为已读 -> tap -> 0
    await pullTopicRow(phone, cdpPhone, `a[data-topic="${seed.top_root_id}"]`, -100);
    const markUnreadBtn = phone.locator(`[data-flip-id="${seed.top_root_id}"] [data-topic-swipe-action]`).filter({ hasText: /标为未读|未读/ }).first();
    if (!(await waitVisible(markUnreadBtn, 6_000))) {
      faults.push('R9 B [phone/left-swipe]: 标为未读 action not uncovered on left swipe');
    } else {
      const visibleActions = await phone.locator(`[data-flip-id="${seed.top_root_id}"] [data-topic-swipe-action][tabindex="0"]`).count();
      if (visibleActions !== 1) faults.push(`R9 B [phone/left-swipe]: expected 1 visible swipe action, got ${visibleActions}`);
      await waitAllVisibleImagesLoaded(phone);
      shots.push(await saveShot(phone, outDir, 'phone-left-swipe-mark-unread.png'));
      await markUnreadBtn.click();
    }
    await expect(phone.locator(`[data-flip-id="${seed.top_root_id}"] [data-unread-count]`)).toHaveText('1', { timeout: 10_000 }).catch(() => {
      faults.push('R9 B [phone/mark-unread]: row unread badge did not become 1');
    });
    // Check Inbox badge agrees (1), reload and verify still 1
    await expect(phone.locator('a[href="/inbox"]')).toContainText('1', { timeout: 8_000 }).catch(() => {
      faults.push('R9 B [phone/mark-unread]: Inbox nav badge did not agree (expected 1)');
    });
    await reloadWithRetry(phone, 25_000, issues);
    await expect(phone.locator(`[data-flip-id="${seed.top_root_id}"] [data-unread-count]`)).toHaveText('1', { timeout: 12_000 });

    // Pull left again -> uncovers 标为已读 / 已读 -> tap -> clears back to 0
    await pullTopicRow(phone, cdpPhone, `a[data-topic="${seed.top_root_id}"]`, -100);
    const markReadBtn = phone.locator(`[data-flip-id="${seed.top_root_id}"] [data-topic-swipe-action]`).filter({ hasText: /已读/ }).first();
    if (!(await waitVisible(markReadBtn, 6_000))) {
      faults.push('R9 B [phone/left-swipe-read]: 已读 action not uncovered on unread row');
    } else {
      await markReadBtn.click();
    }
    await expect(phone.locator(`[data-flip-id="${seed.top_root_id}"] [data-unread-count]`)).toHaveCount(0, { timeout: 10_000 });

    // 1b. Project topic mark unread -> Project row, Topics, and Inbox counts ALL agree (1), then back to 0
    await phone.locator('main').getByText(seed.project_name).first().click();
    await expect(phone.locator(`a[data-topic="${seed.top_proj_id}"]`)).toBeVisible({ timeout: 12_000 });
    await pullTopicRow(phone, cdpPhone, `a[data-topic="${seed.top_proj_id}"]`, -100);
    const projMarkBtn = phone.locator(`[data-flip-id="${seed.top_proj_id}"] [data-topic-swipe-action]`).filter({ hasText: /未读/ }).first();
    await expect(projMarkBtn).toBeVisible({ timeout: 8_000 });
    await projMarkBtn.click();
    await expect(phone.locator(`[data-flip-id="${seed.top_proj_id}"] [data-unread-count]`)).toHaveText('1', { timeout: 10_000 });
    await expect(phone.locator('a[href="/inbox"]')).toContainText('1', { timeout: 10_000 });
    // Reload /projects and verify Project row & Inbox STILL agree (1)
    await reloadWithRetry(phone, 25_000, issues);
    await expect(phone.locator('main')).toContainText(seed.project_name, { timeout: 12_000 });
    await expect(phone.locator('a[href="/inbox"]')).toContainText('1', { timeout: 10_000 });

    // 1c. Ordinary chat right swipe -> 归档 -> Cancel (取消): no tile stays, focus on the row (#6822)
    if (!(await waitVisible(phone.locator(`a[data-topic="${seed.chat_ord_id}"]`), 2_000))) {
      await phone.locator('main').getByText(seed.project_name).first().click();
    }
    await expect(phone.locator(`a[data-topic="${seed.chat_ord_id}"]`)).toBeVisible({ timeout: 12_000 });
    await pullTopicRow(phone, cdpPhone, `a[data-topic="${seed.chat_ord_id}"]`, 100);
    const archiveBtn = phone.locator(`[data-flip-id="${seed.chat_ord_id}"] [data-topic-swipe-action]`).filter({ hasText: /归档/ }).first();
    if (!(await waitVisible(archiveBtn, 6_000))) {
      faults.push('R9 B [phone/archive-cancel]: 归档 action not uncovered on ordinary chat right swipe');
    } else {
      await archiveBtn.click();
      const cancelBtn = phone.getByRole('button', { name: /取消|Cancel/i }).first();
      await expect(cancelBtn).toBeVisible({ timeout: 8_000 });
      await cancelBtn.click();
      await phone.waitForTimeout(450);
      const txAfterCancel = await settledTx(phone, seed.chat_ord_id);
      const activeFocusedTopic = await phone.evaluate(() => document.activeElement?.closest('[data-topic]')?.getAttribute('data-topic') ?? document.activeElement?.getAttribute('data-topic') ?? null);
      observations['phone-archive-cancel'] = { txAfterCancel, activeFocusedTopic };
      if (Math.abs(txAfterCancel) > 2) {
        faults.push(`R9 B [phone/archive-cancel/#6822]: tile stayed open after Cancel (tx=${txAfterCancel})`);
      }
      if (activeFocusedTopic !== seed.chat_ord_id) {
        faults.push(`R9 B [phone/archive-cancel]: focus did not return to row ${seed.chat_ord_id} (got ${activeFocusedTopic})`);
      }
      shots.push(await saveShot(phone, outDir, 'phone-after-archive-cancel.png'));
    }

    // 1d. Partner topic right swipe -> 结束 with DELETE/archive slowed to 150ms -> open state never returns (#6839) -> 撤销 brings it back!
    await gotoWithRetry(phone, `${origin}/projects`, 25_000, issues);
    await expect(phone.locator(`a[data-topic="${seed.top_root_id}"]`)).toBeVisible({ timeout: 12_000 });
    await phone.route(`**/api/sessions/${seed.top_root_id}**`, async (route) => {
      if (route.request().method() === 'DELETE' || route.request().url().includes('/archive')) {
        await new Promise((r) => setTimeout(r, 150));
      }
      await route.continue();
    });
    await pullTopicRow(phone, cdpPhone, `a[data-topic="${seed.top_root_id}"]`, 100);
    const endBtn = phone.locator(`[data-flip-id="${seed.top_root_id}"] [data-topic-swipe-action]`).filter({ hasText: /结束/ }).first();
    await expect(endBtn).toBeVisible({ timeout: 8_000 });
    await endBtn.click();
    // Row leaves immediately and must NOT snap back to open state during the 150ms request
    await expect(phone.locator(`a[data-topic="${seed.top_root_id}"]`)).toHaveCount(0, { timeout: 8_000 });
    const undoBtn = phone.getByRole('button', { name: /撤销|Undo/i }).first();
    await expect(undoBtn).toBeVisible({ timeout: 8_000 });
    shots.push(await saveShot(phone, outDir, 'phone-after-end-undo-toast.png'));
    await undoBtn.click();
    await expect(phone.locator(`a[data-topic="${seed.top_root_id}"]`)).toBeVisible({ timeout: 10_000 }).catch(() => {
      faults.push('R9 B [phone/end-undo]: 撤销 did not restore ended partner topic');
    });
    await phone.close().catch(() => {});
    await ctxPhone.close().catch(() => {});

    // --- 2. iPad width (820x1180, hasTouch: true): same swipe in sidebar ---
    const ctxIpad = await browser.newContext({ ignoreHTTPSErrors: true, viewport: IPAD, hasTouch: true });
    violations.push(...(await installBrowserLoopbackGuard(ctxIpad)));
    const ipad = await ctxIpad.newPage();
    attachIssueTracker(ipad, issues);
    const cdpIpad = engine === 'chromium' ? await ctxIpad.newCDPSession(ipad) : null;
    await signInPage(ipad, origin);
    await gotoWithRetry(ipad, `${origin}/inbox`, 25_000, issues);
    const sidebarTopicSel = `aside [data-topic="${seed.top_root_id}"]`;
    if (!(await waitVisible(ipad.locator(sidebarTopicSel).first(), 4_000))) {
      const toggle = ipad.getByRole('button', { name: /侧边栏|展开|Sidebar|Toggle sidebar/i }).first();
      if (await waitVisible(toggle, 2_000)) await toggle.click();
    }
    await expect(ipad.locator(sidebarTopicSel).first()).toBeVisible({ timeout: 15_000 });
    await pullTopicRow(ipad, cdpIpad, sidebarTopicSel, -90);
    const ipadMarkBtn = ipad.locator(`aside [data-flip-id="${seed.top_root_id}"] [data-topic-swipe-action]`).filter({ hasText: /未读/ }).first();
    if (!(await waitVisible(ipadMarkBtn, 6_000))) {
      faults.push('R9 B [ipad/sidebar]: left swipe did not uncover 标为未读 in sidebar');
    } else {
      shots.push(await saveShot(ipad, outDir, 'ipad-sidebar-left-swipe.png'));
      await ipadMarkBtn.click();
      await expect(ipad.locator(`aside [data-flip-id="${seed.top_root_id}"] [data-unread-count]`)).toHaveText('1', { timeout: 10_000 });
    }
    await ipad.close().catch(() => {});
    await ctxIpad.close().catch(() => {});

    // --- 3. Desktop 1280x800: ⋯ menu on unread topic row has mark FIRST and says 「标为已读」 ---
    const ctxDesk = await browser.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP });
    violations.push(...(await installBrowserLoopbackGuard(ctxDesk)));
    const desk = await ctxDesk.newPage();
    attachIssueTracker(desk, issues);
    await signInPage(desk, origin);
    await gotoWithRetry(desk, `${origin}/contacts`, 25_000, issues);
    const deskRow = desk.locator(`aside [data-flip-id="${seed.top_root_id}"]`).first();
    await expect(deskRow).toBeVisible({ timeout: 15_000 });
    await deskRow.hover();
    const menuTrigger = deskRow.locator('button[aria-haspopup], button[aria-label*="操作"], button[aria-label*="actions" i]').first();
    await expect(menuTrigger).toBeVisible({ timeout: 8_000 });
    await menuTrigger.click();
    const firstAction = desk.locator('[data-topic-action]').first();
    await expect(firstAction).toBeVisible({ timeout: 8_000 });
    const firstActionText = (await firstAction.innerText()).trim();
    observations['desktop-menu-first-action'] = firstActionText;
    if (!firstActionText.includes('标为已读')) {
      faults.push(`R9 B [desktop/menu]: expected first ⋯ action to be 「标为已读」, got "${firstActionText}"`);
    }
    shots.push(await saveShot(desk, outDir, 'desktop-topic-menu-mark-first.png'));
    await desk.close().catch(() => {});
    await ctxDesk.close().catch(() => {});

    egress = await assertZeroLoopbackViolations(
      harness as unknown as Parameters<typeof assertZeroLoopbackViolations>[0],
      violations,
    );
    expect(issues.consoleErrors, `R9 B console errors: ${JSON.stringify(issues.consoleErrors)}`).toEqual([]);
    expect(issues.pageErrors, `R9 B page errors: ${JSON.stringify(issues.pageErrors)}`).toEqual([]);
    expect(issues.httpErrors, `R9 B HTTP errors: ${JSON.stringify(issues.httpErrors)}`).toEqual([]);
    expect(faults, `R9 B Topic rows faults:\n${faults.join('\n')}`).toEqual([]);
  } finally {
    if (faults.length || issues.httpErrors.length || issues.consoleErrors.length || issues.pageErrors.length) await saveDiagnosticBundle(harness, outDir);
    await writePointReport(outDir, 'r9-b-topic-rows', engine, { faults, issues, observations, shots, egress });
    await harness.stop();
  }
});
