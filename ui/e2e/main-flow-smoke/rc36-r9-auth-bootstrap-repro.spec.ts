/**
 * Minimal repro of the Personal-owner bootstrap->stale->remote_chat_access_forbidden bug
 * (present on both rc33 7d612c4bf4 and rc36 ff34b87f42; zero product files touched).
 *
 * Setup: 1 browser window, Personal instance, NO pre-existing remote_access.instance_binding.v1 row.
 * Expected (after fix): partner receives message and replies.
 * Actual (bug): first request runs binding_is_ready(..., bootstrap=True) -> reconcile_instance_binding ->
 * sets authorization_state='stale', then controller core/session_turns.py:3571 denies every partner Turn
 * with remote_chat_access_forbidden (web_unsent=true / 没有发出).
 */
import path from 'node:path';
import { expect, test } from '@playwright/test';
import { attachIssueTracker, DESKTOP, gotoWithRetry, saveShot, setUiLanguage, signInPage, writePointReport, type PageIssueLog } from './rc34Row7Client';
import { Rc36Row9ManagedHarness, saveDiagnosticBundle } from './rc36Row9Client';

const SEND_SEL =
  '[data-composer-root] button[type="submit"], [data-composer-root] button[aria-label*="Send" i], [data-composer-root] button[aria-label*="发送"]';

test('Repro: single-window Personal owner without pre-existing instance_binding hits remote_chat_access_forbidden', async ({ browser }, testInfo) => {
  test.setTimeout(120_000);
  const engine = testInfo.project.name;
  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/rc36-row9-reports', engine, 'r9-auth-bootstrap-repro');
  const harness = new Rc36Row9ManagedHarness<{ main_chat_id: string }>();
  const info = await harness.start('r9_auth_repro');
  const origin = info.instances.a.origin;
  const issues: PageIssueLog = { consoleErrors: [], proxyDrops: [], pageErrors: [], httpErrors: [], retries: 0 };
  const faults: string[] = [];
  const shots: string[] = [];
  const observations: Record<string, unknown> = {};
  try {
    const ctx = await browser.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP });
    const page = await ctx.newPage();
    attachIssueTracker(page, issues);
    await signInPage(page, origin);
    await setUiLanguage(page, 'zh', harness as unknown as Parameters<typeof setUiLanguage>[2]);
    await gotoWithRetry(page, `${origin}/chat/ses_main`, 25_000, issues);
    await harness.controlPost('/__control/standin-script', {
      steps: [{ cmd: `printf 'Repro reply ok' | vibe send main`, hold_after: false }],
    });
    await page.locator('[contenteditable="true"]').first().click();
    await page.keyboard.type(`AUTH_BOOTSTRAP_REPRO_${engine}`, { delay: 8 });
    await page.locator(SEND_SEL).last().click();
    await expect(page.locator('body')).toContainText('Repro reply ok', { timeout: 20_000 });
    shots.push(await saveShot(page, outDir, 'repro-passed.png'));
  } finally {
    await saveDiagnosticBundle(harness, outDir);
    await writePointReport(outDir, 'r9-auth-bootstrap-repro', engine, { faults, issues, observations, shots, egress: null });
    await harness.stop();
  }
});
