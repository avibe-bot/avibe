/**
 * rc36 Row 9 — Point G:
 *   1. 智能 (#6808): the privacy eye hides & shows accounts/addresses, survives reload, and holds in 模型网关 (/settings/models).
 *   2. FONTS (#6825): no computed font-family on five pages (/inbox, /projects, /contacts, /intelligence, /settings/models)
 *      names `Inter` or `JetBrains Mono`.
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
  PHONE,
  reloadWithRetry,
  saveShot,
  setUiLanguage,
  signInPage,
  writePointReport,
  type PageIssueLog,
} from './rc34Row7Client';
import { Rc36Row9ManagedHarness, waitAllVisibleImagesLoaded } from './rc36Row9Client';

test('Row 9 Point G: Intelligence privacy eye (#6808) syncs with Model Hub + reload, and no Inter/JetBrains Mono fonts (#6825)', async ({
  browser,
}, testInfo) => {
  const engine = testInfo.project.name;
  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/rc36-row9-reports', engine, 'r9-g-intel-fonts');
  const harness = new Rc36Row9ManagedHarness();
  const info = await harness.start('r9_g_intel_fonts');
  const origin = info.instances.a.origin;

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

    // 1. FONTS (#6825): check computed font-family across 5 real pages
    const fivePages = ['/inbox', '/projects', '/contacts', '/intelligence', '/settings/models'];
    const badFonts: Array<{ page: string; tag: string; fontFamily: string }> = [];
    for (const p of fivePages) {
      await gotoWithRetry(page, `${origin}${p}`, 25_000, issues);
      await page.waitForTimeout(500);
      const found = await page.evaluate(() => {
        const hits: Array<{ tag: string; fontFamily: string }> = [];
        const nodes = [document.documentElement, document.body, ...Array.from(document.querySelectorAll('h1, h2, h3, p, button, a, code, pre, span'))].slice(0, 180);
        for (const el of nodes) {
          const ff = getComputedStyle(el).fontFamily;
          if (/\bInter\b|JetBrains Mono/i.test(ff)) {
            hits.push({ tag: el.tagName, fontFamily: ff });
          }
        }
        return hits;
      });
      for (const h of found) badFonts.push({ page: p, ...h });
    }
    observations['font-check-pages'] = fivePages;
    observations['bad-fonts'] = badFonts;
    if (badFonts.length > 0) {
      faults.push(`R9 G [#6825 fonts]: found forbidden Inter / JetBrains Mono in computed font-family: ${JSON.stringify(badFonts.slice(0, 5))}`);
    }

    // 2. 智能 (#6808): stub deterministic quota + balance accounts on /intelligence so the eye is visibly rendered
    //    (real page + real localStorage/preference persistence + real /settings/models privacy state!)
    await page.route('**/api/models/quota**', (route) =>
      route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          ok: true,
          quota: {
            refresh_interval_seconds: 300,
            sources: [
              {
                source_id: 'q_g0',
                vendor: 'gemini',
                display_name: 'Gemini',
                account_label: 'lin@example.com',
                plan: 'Pro',
                fetched_at: new Date().toISOString(),
                state: 'ok',
                windows: [{ id: 'w', kind: 'weekly', label: 'Weekly', used_pct: 40, resets_at: new Date(Date.now() + 3_600_000).toISOString() }],
              },
              {
                source_id: 'q_g1',
                vendor: 'gemini',
                display_name: 'Gemini',
                account_label: 'second@example.com',
                plan: 'Pro',
                fetched_at: new Date().toISOString(),
                state: 'ok',
                windows: [{ id: 'w', kind: 'weekly', label: 'Weekly', used_pct: 10, resets_at: new Date(Date.now() + 3_600_000).toISOString() }],
              },
            ],
          },
        }),
      }),
    );

    await gotoWithRetry(page, `${origin}/intelligence`, 25_000, issues);
    await expect(page.locator('main')).toContainText('lin@example.com', { timeout: 12_000 });
    const eyeBtn = page.getByRole('button', { name: /隐藏账号和 API 连接信息|显示账号和 API 连接信息|Hide account|Show account/i }).first();
    await expect(eyeBtn).toBeVisible({ timeout: 10_000 });
    await waitAllVisibleImagesLoaded(page);
    shots.push(await saveShot(page, outDir, 'desktop-intel-shown.png'));

    // Click eye -> hides lin@example.com
    await eyeBtn.click();
    await expect(page.locator('main')).not.toContainText('lin@example.com', { timeout: 8_000 });
    shots.push(await saveShot(page, outDir, 'desktop-intel-hidden.png'));

    // Reload -> stays hidden!
    await reloadWithRetry(page, 25_000, issues);
    await expect(page.getByRole('button', { name: /显示账号和 API 连接信息|Show account/i }).first()).toBeVisible({ timeout: 12_000 });
    if ((await page.locator('main').innerText()).includes('lin@example.com')) {
      faults.push('R9 G [#6808]: hidden choice did not survive reload on /intelligence');
    }

    // Open 模型网关 (/settings/models) -> SAME hidden state holds there!
    await gotoWithRetry(page, `${origin}/settings/models`, 25_000, issues);
    await expect(page.getByRole('button', { name: /显示账号和 API 连接信息|Show account/i }).first()).toBeVisible({ timeout: 12_000 }).catch(() => {
      faults.push('R9 G [#6808]: privacy hidden choice did not hold in 模型网关 (/settings/models)');
    });
    shots.push(await saveShot(page, outDir, 'desktop-models-hidden-sync.png'));

    // Toggle back to shown -> verify shown again on /intelligence!
    await page.getByRole('button', { name: /显示账号和 API 连接信息|Show account/i }).first().click();
    await gotoWithRetry(page, `${origin}/intelligence`, 25_000, issues);
    await expect(page.locator('main')).toContainText('lin@example.com', { timeout: 12_000 });

    await page.close().catch(() => {});
    await ctx.close().catch(() => {});

    // Quick phone font check on /inbox
    const ctxPhone = await browser.newContext({ ignoreHTTPSErrors: true, viewport: PHONE, hasTouch: true });
    violations.push(...(await installBrowserLoopbackGuard(ctxPhone)));
    const phone = await ctxPhone.newPage();
    attachIssueTracker(phone, issues);
    await signInPage(phone, origin);
    await gotoWithRetry(phone, `${origin}/inbox`, 25_000, issues);
    const phoneBadFont = await phone.evaluate(() => /\bInter\b|JetBrains Mono/i.test(getComputedStyle(document.body).fontFamily));
    if (phoneBadFont) faults.push('R9 G [phone/#6825]: body computed font-family still names Inter or JetBrains Mono');
    await phone.close().catch(() => {});
    await ctxPhone.close().catch(() => {});

    egress = await assertZeroLoopbackViolations(
      harness as unknown as Parameters<typeof assertZeroLoopbackViolations>[0],
      violations,
    );
    expect(issues.consoleErrors, `R9 G console errors: ${JSON.stringify(issues.consoleErrors)}`).toEqual([]);
    expect(issues.pageErrors, `R9 G page errors: ${JSON.stringify(issues.pageErrors)}`).toEqual([]);
    expect(issues.httpErrors, `R9 G HTTP errors: ${JSON.stringify(issues.httpErrors)}`).toEqual([]);
    expect(faults, `R9 G faults:\n${faults.join('\n')}`).toEqual([]);
  } finally {
    await writePointReport(outDir, 'r9-g-intel-fonts', engine, { faults, issues, observations, shots, egress });
    await harness.stop();
  }
});
