import { expect, test } from '../support/browserTest';

import { open, ORIGIN } from './support';
import { registerSidebarAuditAfterEach, serveSidebarProduct } from './sidebarAudit';

const VIEWPORT = { width: 1665, height: 1329 };

registerSidebarAuditAfterEach();

// PR-gating U1 update-check behavior contract (split from sidebar-floating.spec.ts):
// opening the Build & Version popup stays strictly read-only, Escape restores
// focus to the trigger badge, and clicking Refresh sends exactly one
// POST /api/update/check with an empty JSON object. Dock layering, --popover
// color, viewport resize anchor geometry, and screenshots live in nightly
// sidebar-floating.spec.ts.
test('version details open read-only and explicit Refresh sends one update check (light)', async ({ page }) => {
  const denied = await serveSidebarProduct(page);
  const revision = 'e9648725eac2abcdef1234567890abcdef12345678';
  await page.route('**/api/version**', (route) => route.fulfill({
    json: { current: '0.0.0.dev0', has_update: false, build: { kind: 'source', revision } },
  }));
  await page.setViewportSize(VIEWPORT);
  await open(page, '/', { theme: 'light' });
  const badge = page.getByTitle(`Source Revision: ${revision}`, { exact: true });
  await badge.click();
  const popup = page.getByRole('dialog').filter({ hasText: 'Build & Version' });
  await expect(popup).toBeVisible();
  await expect(badge).toHaveAttribute('aria-controls', (await popup.getAttribute('id'))!);
  expect(denied).toEqual([]);

  await page.keyboard.press('Escape');
  await expect(popup).toHaveCount(0);
  await expect(badge).toBeFocused();
  await badge.click();
  await expect(popup).toBeVisible();
  expect(denied).toEqual([]);

  // Only the explicit Refresh below may check for updates. Keep opening the
  // popup read-only and require exactly one request after Refresh (0 or >1 fails).
  let updateCheckCalls = 0;
  await page.route(`${ORIGIN}/api/update/check`, (route) => {
    updateCheckCalls += 1;
    expect(route.request().method()).toBe('POST');
    expect(route.request().postDataJSON()).toEqual({});
    return route.fulfill({ json: {
      ok: true, snapshot: { current: '0.0.0.dev0', has_update: false, build: { kind: 'source', revision } },
    } });
  });
  expect(updateCheckCalls).toBe(0);
  const updateCheckResponse = page.waitForResponse(
    (response) => response.url() === `${ORIGIN}/api/update/check` && response.request().method() === 'POST',
  );
  await popup.getByRole('button', { name: 'Refresh build information' }).click();
  await updateCheckResponse;
  expect(updateCheckCalls).toBe(1);
  await expect(popup).toBeVisible();
  await popup.getByRole('button', { name: 'Close', exact: true }).click();
  await expect(popup).toHaveCount(0);
  expect(updateCheckCalls).toBe(1);
  expect(denied).toEqual([]);
});
