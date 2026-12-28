/**
 * rc38 Row 10 — Point V: THE VAULT PAGE (#6853, Stage-1 switch OFF, made-up entries only, no real passkey).
 *   - Opens in BOTH Dark and Light (desktop 1280x800 + phone 390x844) without an error
 *   - Exercises: list, search, an entry's sheet, Vault Settings dialog
 *   - Verifies NOWHERE is a second passkey offered or spoken of!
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
  saveShot,
  setUiLanguage,
  signInPage,
  writePointReport,
  type PageIssueLog,
} from './rc34Row7Client';
import { Rc36Row9ManagedHarness, saveDiagnosticBundle, waitAllVisibleImagesLoaded } from './rc36Row9Client';

const SECOND_PASSKEY_RE = /第二把|备用通行密钥|再添一把|添加备用|再加一把|second passkey|backup passkey|add another passkey|two passkeys/i;

async function stubSyntheticVault(page: Page): Promise<void> {
  await page.route('**/api/vault/secrets**', (route) => {
    if (route.request().method() !== 'GET') return route.continue();
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        ok: true,
        secrets: [
          {
            name: 'DEMO_STANDARD_KEY',
            tags: ['demo'],
            kind: 'secret',
            protection: 'standard',
            signer_kind: null,
            source: 'manual',
            description: 'Synthetic standard entry for Stage-1 Vault UI check',
            policy: {},
            last_used_at: null,
            use_count: 1,
            created_at: new Date().toISOString(),
          },
          {
            name: 'DEMO_PROTECTED_TOKEN',
            tags: ['demo'],
            kind: 'secret',
            protection: 'protected',
            signer_kind: null,
            source: 'manual',
            description: 'Synthetic protected entry for Stage-1 Vault UI check',
            policy: {},
            last_used_at: null,
            use_count: 0,
            created_at: new Date().toISOString(),
          },
        ],
        capabilities: { totp_standard: false, totp_protected: false },
      }),
    });
  });
}

async function assertNoSecondPasskeyCopy(page: Page, where: string, faults: string[]): Promise<void> {
  const txt = await page.evaluate(() => document.body.innerText || '');
  const m = SECOND_PASSKEY_RE.exec(txt);
  if (m) {
    faults.push(`R10 V [#6853 Stage-1 leak at ${where}]: found forbidden second-passkey copy "${m[0]}"`);
  }
}

test('Row 10 Point V (#6853): Vault page in Dark & Light (list, search, entry sheet, Settings; zero second-passkey copy)', async ({
  browser,
}, testInfo) => {
  test.setTimeout(180_000);
  const engine = testInfo.project.name;
  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/rc37-row5-reports', engine, 'r10-v-vaults');
  const harness = new Rc36Row9ManagedHarness<Record<string, unknown>>();
  const info = await harness.start('r9_g_intel_fonts');
  const origin = info.instances.a.origin;

  const violations: EgressViolation[] = [];
  const issues: PageIssueLog = { consoleErrors: [], proxyDrops: [], pageErrors: [], httpErrors: [], retries: 0 };
  const faults: string[] = [];
  const shots: string[] = [];
  const observations: Record<string, unknown> = {};
  let egress: unknown = null;

  try {
    for (const theme of ['dark', 'light'] as const) {
      const ctx = await browser.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP, colorScheme: theme });
      violations.push(...(await installBrowserLoopbackGuard(ctx)));
      const page = await ctx.newPage();
      await page.addInitScript((m) => window.localStorage.setItem('vibe-remote-theme', m), theme);
      await stubSyntheticVault(page);
      attachIssueTracker(page, issues);
      await signInPage(page, origin);
      if (theme === 'dark') {
        await setUiLanguage(page, 'zh', harness as unknown as Parameters<typeof setUiLanguage>[2]);
      }

      // 1. List opens cleanly with made-up entries
      await gotoWithRetry(page, `${origin}/vaults`, 25_000, issues);
      await expect(page.locator('main')).toContainText('DEMO_STANDARD_KEY', { timeout: 12_000 });
      await expect(page.locator('main')).toContainText('DEMO_PROTECTED_TOKEN', { timeout: 10_000 });
      await assertNoSecondPasskeyCopy(page, `${theme}-list`, faults);
      await waitAllVisibleImagesLoaded(page);
      shots.push(await saveShot(page, outDir, `${theme}-desk-vault-list.png`));

      // 2. Search filters cleanly
      const searchBox = page.locator('main input[type="search"], main input[type="text"]').first();
      await expect(searchBox).toBeVisible({ timeout: 8_000 });
      await searchBox.fill('STANDARD');
      await expect(page.locator('main')).toContainText('DEMO_STANDARD_KEY', { timeout: 6_000 });
      await expect(page.locator('main')).not.toContainText('DEMO_PROTECTED_TOKEN', { timeout: 6_000 });
      await assertNoSecondPasskeyCopy(page, `${theme}-search`, faults);
      await searchBox.fill('');
      await expect(page.locator('main')).toContainText('DEMO_PROTECTED_TOKEN', { timeout: 6_000 });

      // 3. Open an entry's edit sheet via its ⋯ menu -> 编辑 (Edit) and verify dialog content visibly renders!
      const stdCard = page.locator('main').locator('div, article, li').filter({ hasText: 'DEMO_STANDARD_KEY' }).filter({ has: page.locator('button[aria-haspopup], button[aria-label*="操作"], button[aria-label*="更多"], button[aria-label*="actions" i]') }).last();
      await stdCard.locator('button[aria-haspopup], button[aria-label*="操作"], button[aria-label*="更多"], button[aria-label*="actions" i]').last().click();
      const editItem = page.getByRole('menuitem', { name: /编辑|Edit/i }).first();
      await expect(editItem).toBeVisible({ timeout: 8_000 });
      await editItem.click();
      const entryDialog = page.getByRole('dialog').last();
      await expect(entryDialog).toBeVisible({ timeout: 10_000 });
      await expect(entryDialog).toContainText(/DEMO_STANDARD_KEY|编辑|Edit/i, { timeout: 10_000 });
      await page.waitForTimeout(250);
      await assertNoSecondPasskeyCopy(page, `${theme}-entry-sheet`, faults);
      shots.push(await saveShot(page, outDir, `${theme}-desk-vault-entry.png`));
      await page.keyboard.press('Escape');
      await expect(page.getByRole('dialog')).toHaveCount(0, { timeout: 8_000 });

      // 4. Open Vault Settings dialog (LazyDialogSlot) -> wait for actual settings copy to paint -> verify zero second-passkey copy!
      const settingsBtn = page.locator('main').getByRole('button', { name: /保险库设置|Vault settings|设置|Settings/i }).first();
      await expect(settingsBtn).toBeVisible({ timeout: 8_000 });
      await settingsBtn.click();
      const settingsDialog = page.getByRole('dialog').last();
      await expect(settingsDialog).toBeVisible({ timeout: 12_000 });
      await expect(settingsDialog).toContainText(/保险库设置|通行密钥|保护档|Vault settings|Passkey/i, { timeout: 12_000 });
      await page.waitForTimeout(300);
      await assertNoSecondPasskeyCopy(page, `${theme}-settings-dialog`, faults);
      await waitAllVisibleImagesLoaded(page);
      shots.push(await saveShot(page, outDir, `${theme}-desk-vault-settings.png`));
      await page.keyboard.press('Escape');

      await page.close().catch(() => {});
      await ctx.close().catch(() => {});
    }

    // Phone Dark smoke of /vaults list + Settings
    const ctxPhone = await browser.newContext({ ignoreHTTPSErrors: true, viewport: PHONE, hasTouch: true, colorScheme: 'dark' });
    violations.push(...(await installBrowserLoopbackGuard(ctxPhone)));
    const pPage = await ctxPhone.newPage();
    await pPage.addInitScript(() => window.localStorage.setItem('vibe-remote-theme', 'dark'));
    await stubSyntheticVault(pPage);
    attachIssueTracker(pPage, issues);
    await signInPage(pPage, origin);
    await gotoWithRetry(pPage, `${origin}/vaults`, 25_000, issues);
    await expect(pPage.locator('main')).toContainText('DEMO_STANDARD_KEY', { timeout: 12_000 });
    await assertNoSecondPasskeyCopy(pPage, 'dark-phone-list', faults);
    await waitAllVisibleImagesLoaded(pPage);
    shots.push(await saveShot(pPage, outDir, 'dark-phone-vault-list.png'));
    await pPage.close().catch(() => {});
    await ctxPhone.close().catch(() => {});

    observations['second-passkey-leaks'] = faults.length;
    egress = await assertZeroLoopbackViolations(
      harness as unknown as Parameters<typeof assertZeroLoopbackViolations>[0],
      violations,
    );
    expect(issues.consoleErrors, `R10 V console errors: ${JSON.stringify(issues.consoleErrors)}`).toEqual([]);
    expect(issues.pageErrors, `R10 V page errors: ${JSON.stringify(issues.pageErrors)}`).toEqual([]);
    expect(issues.httpErrors, `R10 V HTTP errors: ${JSON.stringify(issues.httpErrors)}`).toEqual([]);
    expect(faults, `R10 V (#6853) faults:\n${faults.join('\n')}`).toEqual([]);
  } finally {
    if (faults.length || issues.httpErrors.length || issues.consoleErrors.length || issues.pageErrors.length) {
      await saveDiagnosticBundle(harness, outDir);
    }
    await writePointReport(outDir, 'r10-v-vaults', engine, { faults, issues, observations, shots, egress });
    await harness.stop();
  }
});
