/**
 * rc34 Row 7 — Point 4: Inbox by Keyboard, tab Unread (three unread rows, #6729 — NEW on rc34).
 *
 * Verifies on Chromium & WebKit (desktop 1280x800 and phone 390x844):
 *   1. Three unread rows on tab Unread: top, middle, bottom.
 *   2. Enter on "Mark read" of the MIDDLE row -> focus moves to the NEXT row's link (bottom).
 *   3. Enter on "Mark read" of the LAST row (bottom) -> focus moves to the row BEFORE (top).
 *   4. Enter on "Mark read" of the final remaining row (top, none left) -> focus moves to the Unread tab!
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

type Inbox3Seed = {
  unread_top: string;
  unread_middle: string;
  unread_bottom: string;
};

async function readFocus(page: Page) {
  return await page.evaluate(() => {
    const el = document.activeElement as HTMLElement | null;
    if (!el) return { tag: 'NONE', role: null, text: '', href: null, flipId: null, sessionId: null };
    const flip = el.closest('[data-flip-id]') as HTMLElement | null;
    const row = el.closest('[data-inbox-session-id]') as HTMLElement | null;
    return {
      tag: el.tagName,
      role: el.getAttribute('role'),
      text: (el.textContent ?? '').trim().slice(0, 60),
      href: el.getAttribute('href'),
      flipId: flip?.getAttribute('data-flip-id') ?? null,
      sessionId: row?.getAttribute('data-inbox-session-id') ?? null,
    };
  });
}

test('Row 7 Point 4: Inbox Unread tab keyboard focus preservation (middle -> next, last -> prev, none -> Unread tab)', async ({
  browser,
}, testInfo) => {
  const engine = testInfo.project.name;
  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/rc34-row7-reports', engine, 'p4-inbox-keyboard');

  const issues: PageIssueLog = { consoleErrors: [], proxyDrops: [], pageErrors: [], httpErrors: [] };
  const faults: string[] = [];
  const shots: string[] = [];
  const focusTrace: Record<string, unknown> = {};
  const egressResults: Record<string, unknown> = {};

  const runWidth = async (widthLabel: 'desktop' | 'phone', viewport: { width: number; height: number }, hasTouch: boolean) => {
    const harness = new Rc34Row7ManagedHarness<Inbox3Seed>();
    const info = await harness.start('inbox3');
    const origin = info.instances.a.origin;
    const violations: EgressViolation[] = [];
    const ctx = await browser.newContext({ ignoreHTTPSErrors: true, viewport, hasTouch });
    violations.push(...(await installBrowserLoopbackGuard(ctx)));
    const page = await ctx.newPage();
    attachIssueTracker(page, issues);
    try {
      await signInPage(page, origin);
      await gotoWithRetry(page, `${origin}/inbox`);
      const unreadTab = page.getByRole('tab', { name: /Unread/i }).first();
      await unreadTab.click();

      const rows = page.locator('[data-inbox-session-id]');
      await expect(rows).toHaveCount(3, { timeout: 15_000 });
      const initialIds = await rows.evaluateAll((els) => els.map((e) => e.getAttribute('data-inbox-session-id') ?? ''));
      const [firstId, middleId, lastId] = initialIds;
      focusTrace[`${widthLabel}-initial-order`] = initialIds;

      // 1. Enter on Mark read of MIDDLE row -> focus moves to NEXT row's link (lastId)
      const middleRow = page.locator(`[data-inbox-session-id="${middleId}"]`);
      await middleRow.locator('a').first().focus();
      await page.keyboard.press('Tab');
      const r1 = page.waitForResponse((r) => r.request().method() === 'POST' && r.url().includes(`/api/sessions/${middleId}/mark-read`), { timeout: 10_000 });
      await page.keyboard.press('Enter');
      await r1;
      await expect(middleRow).toHaveCount(0, { timeout: 10_000 });
      await page.waitForTimeout(300);

      const fAfterMiddle = await readFocus(page);
      focusTrace[`${widthLabel}-after-middle`] = fAfterMiddle;
      if (fAfterMiddle.tag !== 'A' || fAfterMiddle.sessionId !== lastId) {
        faults.push(`P4 [${widthLabel}] [NEW on rc34]: after middle row (${middleId}), expected focus on next row link (${lastId}), got ${JSON.stringify(fAfterMiddle)}`);
      }
      shots.push(await saveShot(page, outDir, `${widthLabel}-after-middle.png`));

      // 2. Enter on Mark read of LAST row (lastId) -> focus moves to row BEFORE (firstId)
      const lastRow = page.locator(`[data-inbox-session-id="${lastId}"]`);
      await lastRow.locator('a').first().focus();
      await page.keyboard.press('Tab');
      const r2 = page.waitForResponse((r) => r.request().method() === 'POST' && r.url().includes(`/api/sessions/${lastId}/mark-read`), { timeout: 10_000 });
      await page.keyboard.press('Enter');
      await r2;
      await expect(lastRow).toHaveCount(0, { timeout: 10_000 });
      await page.waitForTimeout(300);

      const fAfterLast = await readFocus(page);
      focusTrace[`${widthLabel}-after-last`] = fAfterLast;
      if (fAfterLast.tag !== 'A' || fAfterLast.sessionId !== firstId) {
        faults.push(`P4 [${widthLabel}] [NEW on rc34]: after last row (${lastId}), expected focus on previous row link (${firstId}), got ${JSON.stringify(fAfterLast)}`);
      }

      // 3. Enter on Mark read of final remaining row (firstId) -> none left -> focus moves to Unread tab!
      const firstRow = page.locator(`[data-inbox-session-id="${firstId}"]`);
      await firstRow.locator('a').first().focus();
      await page.keyboard.press('Tab');
      const r3 = page.waitForResponse((r) => r.request().method() === 'POST' && r.url().includes(`/api/sessions/${firstId}/mark-read`), { timeout: 10_000 });
      await page.keyboard.press('Enter');
      await r3;
      await expect(firstRow).toHaveCount(0, { timeout: 10_000 });
      await page.waitForTimeout(300);

      const fAfterEmpty = await readFocus(page);
      focusTrace[`${widthLabel}-after-none-left`] = fAfterEmpty;
      if (fAfterEmpty.role !== 'tab' || !/Unread/i.test(fAfterEmpty.text)) {
        faults.push(`P4 [${widthLabel}] [NEW on rc34]: after last remaining row (${firstId}), expected focus on Unread tab, got ${JSON.stringify(fAfterEmpty)}`);
      }
      shots.push(await saveShot(page, outDir, `${widthLabel}-after-none-left.png`));

      egressResults[widthLabel] = await assertZeroLoopbackViolations(
        harness as unknown as Parameters<typeof assertZeroLoopbackViolations>[0],
        violations,
      );
    } finally {
      await page.close().catch(() => {});
      await ctx.close().catch(() => {});
      await harness.stop();
    }
  };

  try {
    await runWidth('desktop', DESKTOP, false);
    await runWidth('phone', PHONE, true);
    expect(issues.consoleErrors, `P4 console errors: ${JSON.stringify(issues.consoleErrors)}`).toEqual([]);
    expect(issues.pageErrors, `P4 page errors: ${JSON.stringify(issues.pageErrors)}`).toEqual([]);
    expect(issues.httpErrors, `P4 HTTP errors: ${JSON.stringify(issues.httpErrors)}`).toEqual([]);
    expect(faults, `P4 Inbox keyboard faults:\n${faults.join('\n')}`).toEqual([]);
  } finally {
    await writePointReport(outDir, 'p4-inbox-keyboard', engine, { faults, issues, focusTrace, shots, egress: egressResults });
  }
});
