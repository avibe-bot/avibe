import { expect, test } from '../support/browserTest';

// Pointer/touch selection interactions across desktop, chromium-touch, and webkit-touch.
for (const lang of ['en', 'zh'] as const) {
  test.describe(lang, () => {
    test.beforeEach(async ({ page }) => {
      await page.addInitScript((value) => localStorage.setItem('i18nextLng', value), lang);
      await page.route('**/*', async (route) => {
        const url = new URL(route.request().url());
        if (url.origin !== 'http://127.0.0.1:5227' || route.request().method() !== 'GET') return route.abort();
        if (url.pathname === '/api/models/sources') return route.fulfill({ json: { sources: [] } });
        if (url.pathname.startsWith('/api/')) return route.abort();
        return route.continue();
      });
    });

    test('select all survives the complete native tap and can still be dismissed', async ({ page }, testInfo) => {
      await page.goto('/e2e/chat-interactions/fixture.html');
      await page.locator('strong').evaluate((node) => {
        const range = document.createRange();
        range.selectNodeContents(node);
        const selection = window.getSelection()!;
        selection.removeAllRanges();
        selection.addRange(range);
      });
      const selectAll = page.getByRole('button', { name: lang === 'zh' ? '全选' : 'Select all' });
      await expect(selectAll).toBeVisible();
      // Real React/DOM delivery is needed here: a passive touchend listener
      // would appear correct in jsdom but fail to cancel the browser default.
      await page.evaluate(() => document.addEventListener('touchend', (event) => {
        document.body.dataset.touchEndConsumed = String(event.defaultPrevented);
      }, { once: true }));
      if (testInfo.project.use.hasTouch) {
        await selectAll.tap();
        await expect(page.locator('body')).toHaveAttribute('data-touch-end-consumed', 'true');
      } else await selectAll.click();
      // Inspect after the compatibility mouse/click events and the selection
      // debounce, not just synchronously inside the pointerup handler.
      await page.waitForTimeout(900);
      expect(await page.evaluate(() => window.getSelection()?.toString())).toContain('Second paragraph 🌱.');
      await expect(page.getByRole('toolbar')).toBeVisible();
      // Headless touch browsers do not expose the OS selection menu/handles;
      // clear through the Selection API to check that no sticky lock restores it.
      await page.evaluate(() => window.getSelection()?.removeAllRanges());
      await expect(page.getByRole('toolbar')).toBeHidden();
    });
  });
}
