/**
 * rc36 Row 9 — Point H: SETTINGS -> Models -> Tools -> 添加搜索服务 (SearchApi, #6195):
 *   1. SearchApi stands LAST among the search services in 「添加搜索服务」.
 *   2. Made-up key -> loopback SearchApi peer returns 401 -> refused, error shown, nothing saved.
 *   3. Valid key (sk-searchapi-valid-smoke-key) -> loopback peer returns 200 -> added to Search order list.
 *   4. Move SearchApi up/down in Search order, then remove it cleanly.
 */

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
import { Rc36Row9ManagedHarness, waitAllVisibleImagesLoaded } from './rc36Row9Client';

type SearchApiSeed = {
  searchapi_valid_key: string;
  searchapi_peer_url: string;
};

test('Row 9 Point H (#6195): Settings Models Tools SearchApi last in list, 401 refused, valid add/move/remove', async ({
  browser,
}, testInfo) => {
  const engine = testInfo.project.name;
  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/rc36-row9-reports', engine, 'r9-h-searchapi');
  const harness = new Rc36Row9ManagedHarness<SearchApiSeed>();
  const info = await harness.start('r9_h_searchapi');
  const origin = info.instances.a.origin;
  const seed = info.seed_meta;

  const violations: EgressViolation[] = [];
  const issues: PageIssueLog = { consoleErrors: [], proxyDrops: [], pageErrors: [], httpErrors: [], retries: 0 };
  const faults: string[] = [];
  const shots: string[] = [];
  const observations: Record<string, unknown> = {};
  let egress: unknown = null;

  try {
    const ctx = await browser.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP });
    violations.push(...(await installBrowserLoopbackGuard(ctx)));
    const page = await ctx.newPage();
    attachIssueTracker(page, issues);
    await signInPage(page, origin);
    await setUiLanguage(page, 'zh', harness as unknown as Parameters<typeof setUiLanguage>[2]);

    await gotoWithRetry(page, `${origin}/settings/models`, 25_000, issues);
    const toolsTab = page.getByRole('tab', { name: /工具|Tools/i }).first();
    await expect(toolsTab).toBeVisible({ timeout: 15_000 });
    await toolsTab.click();

    const addSearchBtn = page.getByRole('button', { name: /添加搜索服务|Add search service/i }).first();
    await expect(addSearchBtn).toBeVisible({ timeout: 12_000 });
    await addSearchBtn.click();

    const dialog = page.getByRole('dialog').last();
    await expect(dialog).toBeVisible({ timeout: 10_000 });
    // 1. Check SearchApi is LAST of the search service regions (<section aria-label=...>) in the dialog!
    const allSections = await dialog.locator('section[aria-label]').evaluateAll((els) =>
      els.map((el) => ({
        label: el.getAttribute('aria-label') ?? '',
        text: (el.textContent ?? '').trim().slice(0, 80),
      })),
    );
    const searchSections = allSections.filter((s) => !/仅网页读取|Fetch only/i.test(s.text) && !/本机|本地读取|Local fetch|Jina/i.test(s.label));
    observations['all-dialog-sections'] = allSections.map((s) => s.label);
    observations['search-service-regions'] = searchSections.map((s) => s.label);
    if (searchSections.length === 0 || !/SearchApi/i.test(searchSections[searchSections.length - 1].label)) {
      faults.push(`R9 H [#6195]: SearchApi is not last among search services in dialog: ${JSON.stringify(observations['search-service-regions'])} (all=${JSON.stringify(observations['all-dialog-sections'])})`);
    }
    await waitAllVisibleImagesLoaded(page);
    shots.push(await saveShot(page, outDir, 'desktop-add-search-service-dialog.png'));

    // Click Add SearchApi -> opens AddApiKeyDialog
    const searchApiRegion = dialog.locator('section[aria-label]').filter({ hasText: /SearchApi/i }).last();
    await searchApiRegion.getByRole('button', { name: /添加|Add/i }).first().click();

    // 2. Try made-up invalid key -> peer returns 401 -> refused, nothing saved!
    const keyInput = page.getByRole('dialog').last().locator('input[type="password"], input[type="text"]').first();
    await expect(keyInput).toBeVisible({ timeout: 8_000 });
    await keyInput.fill('sk-invalid-fake-key-401');
    const saveBtn = page.getByRole('dialog').last().getByRole('button', { name: /添加|保存|Save|Add/i }).last();
    await saveBtn.click();
    await expect(page.getByRole('dialog').last()).toContainText(/无效|401|拒绝|失败|invalid|rejected|check/i, { timeout: 12_000 }).catch(() => {
      faults.push('R9 H [401]: made-up key did not show refusal message in dialog');
    });
    shots.push(await saveShot(page, outDir, 'desktop-searchapi-401-refused.png'));
    // Filter expected 400/401/422 from intentional bad-key probe
    issues.httpErrors = issues.httpErrors.filter((e) => !(e.url.includes('/api/models/sources') && (e.status === 400 || e.status === 401 || e.status === 422)));
    issues.consoleErrors = issues.consoleErrors.filter((c) => !c.includes('/api/models/sources') && !c.includes('status of 401') && !c.includes('status of 400') && !c.includes('status of 422'));

    // 3. Enter VALID key -> peer returns 200 -> SearchApi detail dialog opens automatically & row added to Search order list!
    await keyInput.fill(seed.searchapi_valid_key);
    await saveBtn.click();
    // Wait for the post-add SearchApi detail dialog (showing 移除), capture it, then close it so Tools order list is interactive
    const autoDetail = page.getByRole('dialog').last();
    await expect(autoDetail).toContainText(/SearchApi/i, { timeout: 15_000 });
    await expect(autoDetail.getByRole('button', { name: /移除|Remove/i }).first()).toBeVisible({ timeout: 10_000 });
    shots.push(await saveShot(page, outDir, 'desktop-searchapi-detail-after-add.png'));
    const closeDetailBtn = autoDetail.getByRole('button', { name: /关闭|Close/i }).first();
    if (await closeDetailBtn.isVisible().catch(() => false)) {
      await closeDetailBtn.click();
    } else {
      await page.keyboard.press('Escape');
    }
    await expect(page.getByRole('dialog')).toHaveCount(0, { timeout: 8_000 });

    const searchApiRow = page.locator('[data-executor]').filter({ hasText: /SearchApi/i }).first();
    await expect(searchApiRow).toBeVisible({ timeout: 12_000 });
    shots.push(await saveShot(page, outDir, 'desktop-searchapi-added.png'));

    // 4. Move SearchApi up (or down) in order, then re-open detail & remove it cleanly!
    const moveUp = searchApiRow.getByRole('button', { name: /上移|Move .* up/i }).first();
    if (await moveUp.isEnabled().catch(() => false)) {
      await moveUp.click();
      await page.waitForTimeout(500);
    }
    shots.push(await saveShot(page, outDir, 'desktop-searchapi-moved.png'));

    // Re-open SearchApi service detail & remove
    await searchApiRow.locator('button[data-search-source]').first().click();
    const removeBtn = page.getByRole('dialog').last().getByRole('button', { name: /移除|删除|Remove|Delete/i }).first();
    await expect(removeBtn).toBeVisible({ timeout: 10_000 });
    await removeBtn.click();
    // Confirm removal if a confirmation button appears
    const confirmRemove = page.getByRole('button', { name: /确认|移除|删除|Remove|Delete/i }).last();
    if (await confirmRemove.isVisible().catch(() => false)) {
      await confirmRemove.click();
    }
    await expect(page.locator('[data-executor]').filter({ hasText: /SearchApi/i })).toHaveCount(0, { timeout: 12_000 });

    observations['peer-requests'] = await harness.controlGet('/__control/searchapi-requests');
    await page.close().catch(() => {});
    await ctx.close().catch(() => {});

    egress = await assertZeroLoopbackViolations(
      harness as unknown as Parameters<typeof assertZeroLoopbackViolations>[0],
      violations,
    );
    expect(issues.consoleErrors, `R9 H console errors: ${JSON.stringify(issues.consoleErrors)}`).toEqual([]);
    expect(issues.pageErrors, `R9 H page errors: ${JSON.stringify(issues.pageErrors)}`).toEqual([]);
    expect(issues.httpErrors, `R9 H HTTP errors: ${JSON.stringify(issues.httpErrors)}`).toEqual([]);
    expect(faults, `R9 H SearchApi faults:\n${faults.join('\n')}`).toEqual([]);
  } finally {
    await writePointReport(outDir, 'r9-h-searchapi', engine, { faults, issues, observations, shots, egress });
    await harness.stop();
  }
});
