/**
 * rc35 Row 6 — Point 5(e) follow-up observation (per UI lead sesj9ptdac2mk/20314):
 *   Partner sends picture + text ("Here is the plot:") -> user hangs draft quote above composer ->
 *   partner withdraws message via real `vibe send --withdraw` -> user SENDS while the hanging quote is still there!
 *   Reports faithfully (no fault assertion on behavior):
 *     1. What the sent user bubble's [data-message-quote] shows (old words, 「已撤回」, or none) + screenshot.
 *     2. Exact literal prompt the partner received in Row6AnthropicStandin (old words vs taken-back note).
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
  waitVisible,
  writePointReport,
  type PageIssueLog,
} from './rc34Row7Client';
import { Rc35Row6ManagedHarness } from './rc35Row6Client';

type WithdrawSeed = {
  chat_id: string;
  partner_live_ready?: boolean;
  pic_uri: string;
};

type ToolResultEntry = { seq: number; ts: number; text: string };
type StandinReq = { seq: number; is_tool_result: boolean; last_user_text: string };

test('Row 6 Point 5(e) observation: sending while hanging quote of withdrawn message is above composer', async ({
  browser,
}, testInfo) => {
  test.setTimeout(150_000);
  const engine = testInfo.project.name;
  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/rc35-row6-reports', engine, 'r6-p5e-send-withdrawn-quote');
  const harness = new Rc35Row6ManagedHarness<WithdrawSeed>();
  const info = await harness.start('r6_withdraw');
  const origin = info.instances.a.origin;
  const seed = info.seed_meta;

  const violations: EgressViolation[] = [];
  const issues: PageIssueLog = { consoleErrors: [], proxyDrops: [], pageErrors: [], httpErrors: [], retries: 0 };
  const faults: string[] = [];
  const shots: string[] = [];
  const observations: Record<string, unknown> = {};
  let egress: unknown = null;

  const SEND_SEL =
    '[data-composer-root] button[type="submit"], [data-composer-root] button[aria-label*="Send" i], [data-composer-root] button[aria-label*="发送"]';

  try {
    const ctx = await browser.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP });
    violations.push(...(await installBrowserLoopbackGuard(ctx)));
    const page = await ctx.newPage();
    attachIssueTracker(page, issues);
    await signInPage(page, origin);
    await setUiLanguage(page, 'zh', harness as unknown as Parameters<typeof setUiLanguage>[2]);
    await gotoWithRetry(page, `${origin}/chat/${seed.chat_id}`, 25_000, issues);
    await expect(page.locator('[contenteditable="true"]').first()).toBeVisible({ timeout: 15_000 });
    await expect(page.locator('[data-composer-root]')).toContainText(/Claude Smoke Partner|claude-smoke-partner/i, { timeout: 15_000 }).catch(() => {});
    await page.waitForTimeout(800);

    // 1. Partner sends picture + "Here is the plot:" and pauses at gate
    const tr0 = (await harness.controlGet<{ tool_results: ToolResultEntry[] }>('/__control/standin-requests')).tool_results.length;
    await harness.controlPost('/__control/standin-script', {
      steps: [{ cmd: `printf 'Here is the plot:\\n\\n![plot](${seed.pic_uri})' | vibe send main`, hold_after: true }],
    });
    const ed = page.locator('[contenteditable="true"]').first();
    await ed.click();
    await page.keyboard.type(`R6_P5E_TRIGGER_${engine}`, { delay: 8 });
    await page.locator(SEND_SEL).last().click();

    const gate = await harness.controlPost<{ ok: boolean; tool_results: ToolResultEntry[] }>('/__control/standin-wait-gate', { timeout: 35 });
    if (!gate.ok) {
      observations['debug-standin'] = await harness.controlGet('/__control/standin-requests').catch(() => null);
      observations['debug-logs'] = await harness.controlGet('/__control/service-logs').catch(() => null);
      shots.push(await saveShot(page, outDir, 'debug-gate-timeout.png'));
    }
    const m = /Sent as ([A-Za-z0-9_-]+\/\d+)/.exec(gate.tool_results[gate.tool_results.length - 1]?.text ?? '');
    if (!m) throw new Error(`No Sent as ref in ${JSON.stringify(gate.tool_results.slice(tr0))}`);
    const picRef = m[1];
    observations['pic-ref'] = picRef;

    const picRow = page.locator('[data-message-id]').filter({ has: page.locator('img[src*="/api/media/"]') }).last();
    await expect(picRow).toBeVisible({ timeout: 15_000 });

    // 2. Hang draft quote of picRow above composer via real hover+click
    const quoteBtn = picRow.locator('button[aria-label="Quote"], button[aria-label="引用"]').first();
    for (let attempt = 1; attempt <= 4; attempt += 1) {
      await page.mouse.move(10, 10);
      await page.waitForTimeout(80);
      await picRow.hover({ timeout: 5_000 });
      if (await waitVisible(quoteBtn, 2_500)) {
        try {
          await quoteBtn.click({ timeout: 2_000 });
          break;
        } catch {
          // retry
        }
      }
    }
    await expect(page.locator('[data-draft-quote]').first()).toBeVisible({ timeout: 8_000 });

    // 3. Partner withdraws picRef inside the same Turn, then Turn ends cleanly
    await harness.controlPost('/__control/standin-release', {
      cmd: `vibe send --withdraw ${picRef}`,
      hold_after: false,
    });
    await expect(page.locator('[data-message-withdrawn]').last()).toBeVisible({ timeout: 15_000 });
    await page.waitForTimeout(600);
    observations['draft-quote-still-hanging-text'] = await page.locator('[data-draft-quote]').first().innerText().catch(() => '<gone>');

    // 4. User SENDS a message while that hanging quote is STILL above the box!
    const reqCountBeforeSend = (await harness.controlGet<{ requests: StandinReq[] }>('/__control/standin-requests')).requests.length;
    const sendTok = `R6_P5E_SEND_WITH_WITHDRAWN_${engine}`;
    await ed.click();
    await page.keyboard.type(sendTok, { delay: 10 });
    await page.locator(SEND_SEL).last().click();

    await expect(page.locator('[data-message-bubble]').filter({ hasText: sendTok }).first()).toBeVisible({ timeout: 25_000 });
    await page.waitForTimeout(500);

    const userRow = page.locator('[data-message-id]').filter({ hasText: sendTok }).last();
    const sentQuoteEl = userRow.locator('[data-message-quote]').first();
    const hasSentQuote = (await sentQuoteEl.count()) > 0;
    observations['sent-bubble-quote'] = hasSentQuote
      ? await sentQuoteEl.evaluate((el) => ({
          text: (el.textContent ?? '').trim(),
          disabled: (el as HTMLButtonElement).disabled,
          className: el.className,
        }))
      : null;
    shots.push(await saveShot(page, outDir, 'desktop-zh-sent-with-withdrawn-quote.png'));
    await page.reload({ waitUntil: 'domcontentloaded', timeout: 25_000 });
    await expect(page.locator('[data-message-id]').filter({ hasText: sendTok }).last()).toBeVisible({ timeout: 15_000 });
    await page.waitForTimeout(500);
    const reloadedUserRow = page.locator('[data-message-id]').filter({ hasText: sendTok }).last();
    const reloadedQuoteEl = reloadedUserRow.locator('[data-message-quote]').first();
    observations['reloaded-bubble-quote'] = (await reloadedQuoteEl.count()) > 0
      ? await reloadedQuoteEl.evaluate((el) => ({ text: (el.textContent ?? '').trim(), disabled: (el as HTMLButtonElement).disabled }))
      : null;
    shots.push(await saveShot(page, outDir, 'desktop-zh-sent-with-withdrawn-quote-reloaded.png'));

    // Also inspect what the partner (Row6AnthropicStandin) literally received on that Turn!
    const allReqs = await harness.controlGet<{ requests: StandinReq[] }>('/__control/standin-requests');
    const newReqs = allReqs.requests.slice(reqCountBeforeSend).filter((r) => !r.is_tool_result);
    observations['partner-received-prompts'] = newReqs.map((r) => r.last_user_text);

    await page.close().catch(() => {});
    await ctx.close().catch(() => {});
    egress = await assertZeroLoopbackViolations(
      harness as unknown as Parameters<typeof assertZeroLoopbackViolations>[0],
      violations,
    );
  } finally {
    await writePointReport(outDir, 'r6-p5e-send-withdrawn-quote', engine, { faults, issues, observations, shots, egress });
    await harness.stop();
  }
});
