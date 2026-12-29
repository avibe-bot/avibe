import type { Page } from '@playwright/test';

import { expect, test } from '../support/browserTest';
import { DESKTOP, NARROW, open, serveProduct } from './support';

const TOTAL_PAGES = 6;
const PAGE_SIZE = 30;
const TOTAL_ROWS = TOTAL_PAGES * PAGE_SIZE;

async function mountSixPageWaitsFixture(page: Page) {
  const denied = await serveProduct(page, 'en');
  const requestedPages: number[] = [];

  await page.route('**/api/harness/waits**', (route) => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith('/counts')) {
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ ok: true, counts: { waiting: TOTAL_ROWS, problem: 0 } }),
      });
    }
    const pageNum = Math.max(1, Number(url.searchParams.get('page') ?? '1'));
    const limit = Math.max(1, Number(url.searchParams.get('limit') ?? String(PAGE_SIZE)));
    requestedPages.push(pageNum);

    const start = (pageNum - 1) * limit;
    const end = Math.min(TOTAL_ROWS, start + limit);
    const waits = Array.from({ length: Math.max(0, end - start) }, (_, index) => {
      const n = start + index + 1;
      const padded = String(n).padStart(3, '0');
      return {
        id: `task_${padded}`,
        kind: 'task',
        name: `Scheduled wait ${padded}`,
        owner: { session_id: 'ses_main', title: 'Main Bot', handle: 'main', deleted: false },
        lifecycle_state: 'waiting',
        lifecycle_detail: null,
        health: 'healthy',
        consecutive_failures: 0,
        next_run_at: new Date(Date.now() + n * 60_000).toISOString(),
        waiting_since: null,
        finished_at: null,
        is_command: false,
        runtime: { running: false },
        problem: false,
      };
    });

    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        ok: true,
        counts: { waiting: TOTAL_ROWS, problem: 0, paused: 0, finished: 0 },
        total: TOTAL_ROWS,
        page: pageNum,
        limit,
        has_more: end < TOTAL_ROWS,
        waits,
      }),
    });
  });

  return { denied, requestedPages };
}

test.describe('Waits page scroll pagination', () => {
  test('desktop width loads exactly one page on open and page two only after scrolling to the bottom', async ({ page }) => {
    const { denied, requestedPages } = await mountSixPageWaitsFixture(page);

    await page.setViewportSize(DESKTOP);
    await open(page, '/harness');
    await expect(page.locator('[data-wait-row="task:task_001"]')).toBeVisible();

    const shellOverflowY = await page.locator('#app-shell-scroll').evaluate(
      (el) => getComputedStyle(el).overflowY,
    );
    expect(shellOverflowY).toBe('visible');

    // Let any eager IntersectionObserver callbacks settle; page 2 must NOT fire on open.
    await page.waitForTimeout(400);
    expect(requestedPages).toEqual([1]);
    expect(await page.locator('[data-wait-row]').count()).toBe(PAGE_SIZE);

    // Scroll the window to the end of page 1 -> loads page 2 (and stops at page 2).
    await page.evaluate(() => {
      window.scrollTo(0, document.documentElement.scrollHeight);
    });
    await expect(page.locator('[data-wait-row="task:task_031"]')).toBeVisible();
    await page.waitForTimeout(300);
    expect(requestedPages).toEqual([1, 2]);
    expect(await page.locator('[data-wait-row]').count()).toBe(PAGE_SIZE * 2);
    expect(denied).toEqual([]);
  });

  test('phone width loads exactly one page on open and page two only after scrolling the shell to the bottom', async ({ page }) => {
    const { denied, requestedPages } = await mountSixPageWaitsFixture(page);

    await page.setViewportSize(NARROW);
    await open(page, '/harness');
    await expect(page.locator('[data-wait-row="task:task_001"]')).toBeVisible();

    const shellOverflowY = await page.locator('#app-shell-scroll').evaluate(
      (el) => getComputedStyle(el).overflowY,
    );
    expect(['auto', 'scroll']).toContain(shellOverflowY);

    await page.waitForTimeout(400);
    expect(requestedPages).toEqual([1]);
    expect(await page.locator('[data-wait-row]').count()).toBe(PAGE_SIZE);

    // Scroll the mobile #app-shell-scroll container to the end of page 1 -> loads page 2.
    await page.locator('#app-shell-scroll').evaluate((el) => {
      el.scrollTop = el.scrollHeight;
    });
    await expect(page.locator('[data-wait-row="task:task_031"]')).toBeVisible();
    await page.waitForTimeout(300);
    expect(requestedPages).toEqual([1, 2]);
    expect(await page.locator('[data-wait-row]').count()).toBe(PAGE_SIZE * 2);
    expect(denied).toEqual([]);
  });
});
