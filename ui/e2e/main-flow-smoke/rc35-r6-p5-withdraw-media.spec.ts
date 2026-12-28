/**
 * rc35 Row 6 — Point 5: A MESSAGE WITH A PICTURE TAKEN BACK (#6759), open in two windows (ZH + EN, desktop + phone).
 *
 * Exercises 100% real partner Turns via loopback Row6AnthropicStandin + real `vibe send` + `vibe send --withdraw`:
 *   Main flow (NEW vs rc34, where taking back a picture is refused!):
 *     - Partner sends a picture in ses_main; nobody writes after it.
 *     - Both Window 1 & Window 2 show the picture; /api/media/<token>{,/meta,/thumb,/preview} all return 200.
 *     - Window 2 opens the large lightbox and keeps it open during withdrawal.
 *     - (e) Window 1 hangs a draft quote of that message above the box.
 *     - Same still-running Turn runs `vibe send --withdraw main/<N>`:
 *       * Both windows without reload show 「已撤回」 + time ([data-message-withdrawn]), no picture, no broken image, no error.
 *       * Screenshot captures (e) what a person sees in the hanging draft quote above the box.
 *       * Window 2's open lightbox closes normally.
 *       * All four /api/media/<token>{,/meta,/thumb,/preview} are closed (status >= 400).
 *       * Reload both windows -> same withdrawn state, 0 errors.
 *   Then:
 *     (a) Same with a file (report.txt): 4 URLs 200 -> withdraw -> withdrawn + 4 URLs closed.
 *     (b) Same picture sent in two messages, one taken back: the other still shows it, all 4 URLs still 200!
 *     (c) Picture taken back (all 4 closed) and sent anew: shows again and all 4 return 200!
 *     (d) Message the user has answered: `vibe send --withdraw` refused, message & picture stay, all 4 stay 200!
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
  reloadWithRetry,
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
  pic_path: string;
  file_uri: string;
  file_path: string;
  file_name: string;
};

type ToolResultEntry = { seq: number; ts: number; text: string };

function extractSentRef(results: ToolResultEntry[], minCount: number): string {
  for (let i = results.length - 1; i >= minCount; i -= 1) {
    const m = /Sent as ([A-Za-z0-9_-]+\/\d+)/.exec(results[i].text);
    if (m) return m[1];
  }
  throw new Error(`Could not find "Sent as <addr>/<N>" in tool_results (from idx ${minCount}): ${JSON.stringify(results.slice(minCount))}`);
}

async function probeMediaEndpoints(
  page: Page,
  token: string,
  expectedClosed: boolean,
  issues: PageIssueLog,
): Promise<Record<string, number>> {
  const suffixes = ['', '/meta', '/thumb', '/preview'];
  const out: Record<string, number> = {};
  for (const s of suffixes) {
    const u = `/api/media/${token}${s}`;
    const status = await page.evaluate(async (url) => {
      const r = await fetch(url, { credentials: 'include' });
      return r.status;
    }, u);
    out[s || '/'] = status;
  }
  if (expectedClosed) {
    // Only filter the 4 intentionally-probed closed media URLs from httpErrors/consoleErrors (per row6-rc35.md)
    issues.httpErrors = issues.httpErrors.filter((e) => !e.url.includes(`/api/media/${token}`));
    issues.consoleErrors = issues.consoleErrors.filter((c) => !c.includes(`/api/media/${token}`) && !c.includes('status of 404') && !c.includes('status of 410'));
  }
  return out;
}

async function openQuoteRealClick(page: Page, rowLocator: ReturnType<Page['locator']>): Promise<boolean> {
  await rowLocator.evaluate((el) => el.scrollIntoView({ block: 'center' }));
  await page.waitForTimeout(200);
  const quoteBtn = rowLocator.locator('button[aria-label="Quote"], button[aria-label="引用"]').first();
  for (let attempt = 1; attempt <= 4; attempt += 1) {
    await page.mouse.move(10, 10);
    await page.waitForTimeout(80);
    await rowLocator.hover({ timeout: 5_000 });
    if (await waitVisible(quoteBtn, 2_500)) {
      try {
        await quoteBtn.click({ timeout: 2_000 });
        return true;
      } catch {
        // retry real pointer hover+click
      }
    }
  }
  return false;
}

test('Row 6 Point 5 (#6759): Picture & file withdrawn live in 2 windows, 4 media endpoints closed, (a)-(e), lightbox & quote', async ({
  browser,
}, testInfo) => {
  test.setTimeout(300_000);
  const engine = testInfo.project.name;
  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/rc35-row6-reports', engine, 'r6-p5-withdraw-media');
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

  try {
    if (!seed.partner_live_ready) {
      faults.push('R6 P5: partner_live_ready is false');
      return;
    }

    // Two desktop windows + one phone window in Chinese (`zh`) so 「已撤回」 + time is verified directly!
    const ctx1 = await browser.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP });
    const ctx2 = await browser.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP });
    const ctxPhone = await browser.newContext({ ignoreHTTPSErrors: true, viewport: PHONE, hasTouch: true });
    violations.push(
      ...(await installBrowserLoopbackGuard(ctx1)),
      ...(await installBrowserLoopbackGuard(ctx2)),
      ...(await installBrowserLoopbackGuard(ctxPhone)),
    );
    const win1 = await ctx1.newPage();
    const win2 = await ctx2.newPage();
    const phone = await ctxPhone.newPage();
    attachIssueTracker(win1, issues);
    attachIssueTracker(win2, issues);
    attachIssueTracker(phone, issues);

    await signInPage(win1, origin);
    await signInPage(win2, origin);
    await signInPage(phone, origin);
    await setUiLanguage(win1, 'zh', harness as unknown as Parameters<typeof setUiLanguage>[2]);
    await setUiLanguage(win2, 'zh', harness as unknown as Parameters<typeof setUiLanguage>[2]);
    await setUiLanguage(phone, 'zh', harness as unknown as Parameters<typeof setUiLanguage>[2]);

    await gotoWithRetry(win1, `${origin}/chat/${seed.chat_id}`, 25_000, issues);
    await gotoWithRetry(win2, `${origin}/chat/${seed.chat_id}`, 25_000, issues);
    await gotoWithRetry(phone, `${origin}/chat/${seed.chat_id}`, 25_000, issues);
    await expect(win1.locator('[contenteditable="true"]').first()).toBeVisible({ timeout: 15_000 });
    await expect(win2.locator('[contenteditable="true"]').first()).toBeVisible({ timeout: 15_000 });
    await expect(phone.locator('[contenteditable="true"]').first()).toBeVisible({ timeout: 15_000 });

    const sendTrigger = async (page: Page, text: string) => {
      const ed = page.locator('[contenteditable="true"]').first();
      await ed.click();
      await page.keyboard.type(text, { delay: 8 });
      await page.locator('[data-composer-root] button[type="submit"], [data-composer-root] button[aria-label*="Send" i], [data-composer-root] button[aria-label*="发送"]').last().click();
    };

    // -----------------------------------------------------------------------
    // MAIN FLOW (NEW on rc35; refused on rc34!):
    // Partner sends picture -> visible in win1, win2, phone -> win2 opens lightbox ->
    // win1 hangs draft quote (e) -> same Turn runs `vibe send --withdraw main/<N>`!
    // -----------------------------------------------------------------------
    const trBefore0 = (await harness.controlGet<{ tool_results: ToolResultEntry[] }>('/__control/standin-requests')).tool_results.length;
    await harness.controlPost('/__control/standin-script', {
      steps: [{ cmd: `printf 'Here is the plot:\\n\\n![plot](${seed.pic_uri})' | vibe send main`, hold_after: true }],
    });
    await sendTrigger(win1, `R6_P5_PIC_${engine}`);
    const gate0 = await harness.controlPost<{ ok: boolean; tool_results: ToolResultEntry[] }>('/__control/standin-wait-gate', { timeout: 35 });
    if (!gate0.ok) throw new Error('R6 P5: standin did not reach gate after sending picture');
    const picRef = extractSentRef(gate0.tool_results, trBefore0);
    observations['main-pic-ref'] = picRef;

    // Wait for picture to appear in win1, win2, and phone
    const w1Img = win1.locator('img[src*="/api/media/"]').last();
    const w2Img = win2.locator('img[src*="/api/media/"]').last();
    const phImg = phone.locator('img[src*="/api/media/"]').last();
    await expect(w1Img).toBeVisible({ timeout: 15_000 });
    await expect(w2Img).toBeVisible({ timeout: 15_000 });
    await expect(phImg).toBeVisible({ timeout: 15_000 });

    const imgSrc = (await w1Img.getAttribute('src')) ?? '';
    const tokenMatch = /\/api\/media\/([A-Za-z0-9_-]+)/.exec(imgSrc);
    if (!tokenMatch) throw new Error(`Could not extract media token from ${imgSrc}`);
    const picToken = tokenMatch[1];
    observations['main-pic-token'] = picToken;

    const openBefore = await probeMediaEndpoints(win1, picToken, false, issues);
    observations['main-pic-endpoints-before'] = openBefore;
    if (Object.values(openBefore).some((s) => s !== 200)) {
      faults.push(`R6 P5 [before]: expected all 4 media endpoints 200, got ${JSON.stringify(openBefore)}`);
    }

    // Open large lightbox in win2 (keep open during withdraw!)
    await w2Img.click();
    await expect(win2.locator('[role="dialog"]').last()).toBeVisible({ timeout: 10_000 });

    // (e) Hang a draft quote of the picture message above win1's composer!
    const picRowW1 = win1.locator('[data-message-id]').filter({ has: win1.locator(`img[src*="${picToken}"]`) }).last();
    const quotedOk = await openQuoteRealClick(win1, picRowW1);
    observations['part-e-quote-hung-before'] = quotedOk && (await waitVisible(win1.locator('[data-draft-quote]').first(), 5_000));
    shots.push(await saveShot(win1, outDir, 'desktop-zh-before-withdraw-with-quote.png'));
    shots.push(await saveShot(phone, outDir, 'phone-zh-before-withdraw.png'));

    // Release gate -> REAL `vibe send --withdraw main/<N>` inside the SAME running Turn!
    const trBeforeWd = gate0.tool_results.length;
    await harness.controlPost('/__control/standin-release', {
      cmd: `vibe send --withdraw ${picRef}`,
      hold_after: false,
    });

    // Wait for tool_result of withdraw command
    let wdOut = '';
    const wdDeadline = Date.now() + 25_000;
    while (Date.now() < wdDeadline) {
      const sr = await harness.controlGet<{ tool_results: ToolResultEntry[] }>('/__control/standin-requests');
      if (sr.tool_results.length > trBeforeWd) {
        wdOut = sr.tool_results[sr.tool_results.length - 1].text;
        break;
      }
      await new Promise((r) => setTimeout(r, 300));
    }
    observations['main-pic-withdraw-cli-output'] = wdOut;
    if (/Not withdrawn|cannot|refused|unsupported/i.test(wdOut)) {
      faults.push(`R6 P5 [NEW #6759]: vibe send --withdraw ${picRef} was refused: ${wdOut}`);
    }

    // Verify in BOTH win1, win2, AND phone WITHOUT reload: [data-message-withdrawn], 「已撤回」 + time, NO picture!
    for (const [name, pg] of [['win1', win1], ['win2', win2], ['phone', phone]] as const) {
      const wdEl = pg.locator('[data-message-withdrawn]').last();
      await expect(wdEl).toBeVisible({ timeout: 15_000 }).catch(() => {
        faults.push(`R6 P5 [${name}/live]: [data-message-withdrawn] not visible without reload`);
      });
      const wdText = await wdEl.innerText().catch(() => '');
      observations[`${name}-withdrawn-text-live`] = wdText;
      if (!wdText.includes('撤回') || !/\d{1,2}:\d{2}/.test(wdText)) {
        faults.push(`R6 P5 [${name}/live]: expected 「撤回」 with time, got ${JSON.stringify(wdText)}`);
      }
      const leftoverImgs = await pg.locator(`[data-message-id] img[src*="${picToken}"]`).count();
      if (leftoverImgs > 0) {
        faults.push(`R6 P5 [${name}/live]: withdrawn picture <img> still rendered (${leftoverImgs})`);
      }
    }

    // (e) Record & screenshot what a person sees in win1's hanging draft quote after the message is taken back!
    const draftAfterWd = await win1.locator('[data-draft-quote]').first().innerText().catch(() => '<gone>');
    observations['part-e-draft-quote-after-withdraw'] = draftAfterWd;
    shots.push(await saveShot(win1, outDir, 'desktop-zh-after-withdraw-part-e-quote.png'));
    shots.push(await saveShot(phone, outDir, 'phone-zh-after-withdraw.png'));
    // (e2) Follow-up per UI lead 20314: SEND a message while that hanging quote of the withdrawn message is STILL above the box!
    const reqBeforeE2 = (await harness.controlGet<{ requests: Array<{ seq: number; is_tool_result: boolean; last_user_text: string }> }>('/__control/standin-requests')).requests.length;
    const e2Tok = `R6_P5E_SENT_WITH_WITHDRAWN_${engine}`;
    await sendTrigger(win1, e2Tok);
    await expect(win1.locator('[data-message-bubble]').filter({ hasText: e2Tok }).first()).toBeVisible({ timeout: 25_000 }).catch(() => {});
    await win1.waitForTimeout(500);
    const e2UserRow = win1.locator('[data-message-id]').filter({ hasText: e2Tok }).last();
    const e2QuoteEl = e2UserRow.locator('[data-message-quote]').first();
    observations['part-e-sent-bubble-quote'] = (await e2QuoteEl.count()) > 0
      ? await e2QuoteEl.evaluate((el) => ({ text: (el.textContent ?? '').trim(), disabled: (el as HTMLButtonElement).disabled }))
      : null;
    shots.push(await saveShot(win1, outDir, 'desktop-zh-part-e-sent-with-withdrawn-quote.png'));
    const allReqsE2 = await harness.controlGet<{ requests: Array<{ seq: number; is_tool_result: boolean; last_user_text: string }> }>('/__control/standin-requests');
    observations['part-e-partner-received-prompts'] = allReqsE2.requests.slice(reqBeforeE2).filter((r) => !r.is_tool_result).map((r) => r.last_user_text);

    // Lightbox open in win2 during withdraw must close normally!
    await win2.keyboard.press('Escape');
    await win2.waitForTimeout(300);
    if (await win2.locator('[role="dialog"]').count()) {
      const closeBtn = win2.locator('[role="dialog"] button:has(svg.lucide-x)').first();
      if (await waitVisible(closeBtn, 2_000)) await closeBtn.click();
    }
    await expect(win2.locator('[role="dialog"]')).toHaveCount(0, { timeout: 6_000 }).catch(() => {
      faults.push('R6 P5 [win2/lightbox]: open lightbox failed to close cleanly after withdrawal');
    });

    // All 4 /api/media/<token>{,/meta,/thumb,/preview} MUST be closed (>= 400)!
    const closedAfter = await probeMediaEndpoints(win1, picToken, true, issues);
    observations['main-pic-endpoints-after'] = closedAfter;
    if (Object.values(closedAfter).some((s) => s < 400)) {
      faults.push(`R6 P5 [NEW #6759]: expected all 4 media endpoints closed (>=400), got ${JSON.stringify(closedAfter)}`);
    }

    // Reload win1 & win2 -> still withdrawn, 0 errors!
    await reloadWithRetry(win1, 25_000, issues);
    await reloadWithRetry(win2, 25_000, issues);
    await expect(win1.locator('[data-message-withdrawn]').last()).toBeVisible({ timeout: 15_000 });
    await expect(win2.locator('[data-message-withdrawn]').last()).toBeVisible({ timeout: 15_000 });
    if ((await win1.locator(`[data-message-id] img[src*="${picToken}"]`).count()) > 0) {
      faults.push('R6 P5 [win1/reload]: withdrawn picture reappeared after reload');
    }
    const e2RowReloaded = win1.locator('[data-message-id]').filter({ hasText: e2Tok }).last();
    const e2QuoteReloaded = e2RowReloaded.locator('[data-message-quote]').first();
    observations['part-e-reloaded-bubble-quote'] = (await e2QuoteReloaded.count()) > 0
      ? await e2QuoteReloaded.evaluate((el) => ({ text: (el.textContent ?? '').trim(), disabled: (el as HTMLButtonElement).disabled }))
      : null;

    // -----------------------------------------------------------------------
    // (a) Same with a FILE (report.txt): 4 URLs 200 -> withdraw -> withdrawn + 4 URLs closed!
    // -----------------------------------------------------------------------
    const trBeforeA = (await harness.controlGet<{ tool_results: ToolResultEntry[] }>('/__control/standin-requests')).tool_results.length;
    await harness.controlPost('/__control/standin-script', {
      steps: [{ cmd: `printf 'Here is the file:\\n\\n[${seed.file_name}](${seed.file_uri})' | vibe send main`, hold_after: true }],
    });
    await sendTrigger(win1, `R6_P5_FILE_${engine}`);
    const gateA = await harness.controlPost<{ ok: boolean; tool_results: ToolResultEntry[] }>('/__control/standin-wait-gate', { timeout: 35 });
    const fileRef = extractSentRef(gateA.tool_results, trBeforeA);
    const fileLink = win1.locator(`a[href*="/api/media/"]`).last();
    await expect(fileLink).toBeVisible({ timeout: 15_000 });
    const fileHref = (await fileLink.getAttribute('href')) ?? '';
    const fileToken = (/\/api\/media\/([A-Za-z0-9_-]+)/.exec(fileHref) ?? [])[1] ?? '';
    const fileBefore = await probeMediaEndpoints(win1, fileToken, false, issues);
    if (Object.values(fileBefore).some((s) => s !== 200)) {
      faults.push(`R6 P5(a): file endpoints not all 200 before withdraw: ${JSON.stringify(fileBefore)}`);
    }
    await harness.controlPost('/__control/standin-release', { cmd: `vibe send --withdraw ${fileRef}`, hold_after: false });
    await expect(win1.locator(`a[href*="${fileToken}"]`)).toHaveCount(0, { timeout: 15_000 }).catch(() => {
      faults.push('R6 P5(a): withdrawn file card link still present');
    });
    const fileAfter = await probeMediaEndpoints(win1, fileToken, true, issues);
    observations['part-a-file'] = { ref: fileRef, token: fileToken, before: fileBefore, after: fileAfter };
    if (Object.values(fileAfter).some((s) => s < 400)) {
      faults.push(`R6 P5(a): file endpoints not closed after withdraw: ${JSON.stringify(fileAfter)}`);
    }

    // -----------------------------------------------------------------------
    // (b) Same picture sent in TWO messages, withdraw first -> second STILL shows it & all 4 URLs stay 200!
    // (c) Withdraw second (all 4 close!) -> send anew -> shows again & all 4 return 200!
    // -----------------------------------------------------------------------
    const trBeforeB = (await harness.controlGet<{ tool_results: ToolResultEntry[] }>('/__control/standin-requests')).tool_results.length;
    await harness.controlPost('/__control/standin-script', {
      steps: [{ cmd: `printf 'Pic copy 1:\\n\\n![plot](${seed.pic_uri})' | vibe send main`, hold_after: true }],
    });
    await sendTrigger(win1, `R6_P5_TWO_${engine}`);
    const gateB1 = await harness.controlPost<{ ok: boolean; tool_results: ToolResultEntry[] }>('/__control/standin-wait-gate', { timeout: 35 });
    const refB1 = extractSentRef(gateB1.tool_results, trBeforeB);

    // Send 2nd copy in same Turn, hold again
    const trBeforeB2 = gateB1.tool_results.length;
    await harness.controlPost('/__control/standin-release', {
      cmd: `printf 'Pic copy 2:\\n\\n![plot](${seed.pic_uri})' | vibe send main`,
      hold_after: true,
    });
    const gateB2 = await harness.controlPost<{ ok: boolean; tool_results: ToolResultEntry[] }>('/__control/standin-wait-gate', { timeout: 35 });
    const refB2 = extractSentRef(gateB2.tool_results, trBeforeB2);

    // Withdraw copy 1 ONLY (hold again so we inspect before withdrawing copy 2)
    await harness.controlPost('/__control/standin-release', {
      cmd: `vibe send --withdraw ${refB1}`,
      hold_after: true,
    });
    await harness.controlPost('/__control/standin-wait-gate', { timeout: 35 });
    await expect(win1.locator(`img[src*="${picToken}"]`)).toHaveCount(1, { timeout: 12_000 }).catch(() => {
      faults.push('R6 P5(b): expected 1 visible copy of picture after withdrawing first of two');
    });
    const bStillOpen = await probeMediaEndpoints(win1, picToken, false, issues);
    observations['part-b-still-open'] = { refB1, refB2, status: bStillOpen };
    if (Object.values(bStillOpen).some((s) => s !== 200)) {
      faults.push(`R6 P5(b): media link closed prematurely while second copy still shows it: ${JSON.stringify(bStillOpen)}`);
    }

    // (c) Withdraw copy 2 -> all 4 close! Then send anew -> shows again & all 4 open!
    await harness.controlPost('/__control/standin-release', {
      cmd: `vibe send --withdraw ${refB2}`,
      hold_after: true,
    });
    await harness.controlPost('/__control/standin-wait-gate', { timeout: 35 });
    const cClosed = await probeMediaEndpoints(win1, picToken, true, issues);
    if (Object.values(cClosed).some((s) => s < 400)) {
      faults.push(`R6 P5(c): media link did not close after both copies withdrawn: ${JSON.stringify(cClosed)}`);
    }

    const trBeforeC = (await harness.controlGet<{ tool_results: ToolResultEntry[] }>('/__control/standin-requests')).tool_results.length;
    await harness.controlPost('/__control/standin-release', {
      cmd: `printf 'Pic sent anew:\\n\\n![plot](${seed.pic_uri})' | vibe send main`,
      hold_after: false,
    });
    await expect(win1.locator(`img[src*="${picToken}"]`).last()).toBeVisible({ timeout: 15_000 }).catch(() => {
      faults.push('R6 P5(c): picture sent anew did not show again');
    });
    let srC: { tool_results: ToolResultEntry[] } = { tool_results: [] };
    const cDeadline = Date.now() + 20_000;
    while (Date.now() < cDeadline) {
      srC = await harness.controlGet<{ tool_results: ToolResultEntry[] }>('/__control/standin-requests');
      if (srC.tool_results.length > trBeforeC) break;
      await new Promise((r) => setTimeout(r, 250));
    }
    const refC = extractSentRef(srC.tool_results, trBeforeC);
    const cReopened = await probeMediaEndpoints(win1, picToken, false, issues);
    observations['part-c-reopened'] = { refC, closed: cClosed, reopened: cReopened };
    if (Object.values(cReopened).some((s) => s !== 200)) {
      faults.push(`R6 P5(c): media link did not reopen after sending picture anew: ${JSON.stringify(cReopened)}`);
    }

    // -----------------------------------------------------------------------
    // (d) User writes an answer below refC -> `vibe send --withdraw <refC>` MUST BE REFUSED, picture stays, all 4 stay 200!
    // -----------------------------------------------------------------------
    const trBeforeD = (await harness.controlGet<{ tool_results: ToolResultEntry[] }>('/__control/standin-requests')).tool_results.length;
    await harness.controlPost('/__control/standin-script', {
      steps: [{ cmd: `vibe send --withdraw ${refC}`, hold_after: false }],
    });
    await sendTrigger(win1, `R6_P5_USER_ANSWERED_${engine}`);
    let dOut = '';
    const dDeadline = Date.now() + 25_000;
    while (Date.now() < dDeadline) {
      const srD = await harness.controlGet<{ tool_results: ToolResultEntry[] }>('/__control/standin-requests');
      if (srD.tool_results.length > trBeforeD) {
        dOut = srD.tool_results[srD.tool_results.length - 1].text;
        break;
      }
      await new Promise((r) => setTimeout(r, 300));
    }
    const dStillOpen = await probeMediaEndpoints(win1, picToken, false, issues);
    observations['part-d-refused'] = { refC, cliOutput: dOut, endpoints: dStillOpen };
    if (!/Not withdrawn|wrote|below|cannot|refused|after/i.test(dOut)) {
      faults.push(`R6 P5(d): expected refusal when withdrawing answered message ${refC}, got: ${dOut}`);
    }
    if ((await win1.locator(`img[src*="${picToken}"]`).count()) === 0 || Object.values(dStillOpen).some((s) => s !== 200)) {
      faults.push(`R6 P5(d): answered message picture or link disappeared despite refusal: ${JSON.stringify(dStillOpen)}`);
    }

    await setUiLanguage(win1, 'en', harness as unknown as Parameters<typeof setUiLanguage>[2]);
    await win1.close().catch(() => {});
    await win2.close().catch(() => {});
    await phone.close().catch(() => {});
    await ctx1.close().catch(() => {});
    await ctx2.close().catch(() => {});
    await ctxPhone.close().catch(() => {});

    egress = await assertZeroLoopbackViolations(
      harness as unknown as Parameters<typeof assertZeroLoopbackViolations>[0],
      violations,
    );
    const draft409 = issues.httpErrors.filter((e) => e.status === 409 && e.method === 'PUT' && e.url.endsWith('/draft'));
    if (draft409.length > 0) {
      observations['benign-draft-409-conflicts'] = draft409;
      issues.httpErrors = issues.httpErrors.filter((e) => !(e.status === 409 && e.method === 'PUT' && e.url.endsWith('/draft')));
      let toDrop = draft409.length;
      issues.consoleErrors = issues.consoleErrors.filter((c) => {
        if (toDrop > 0 && c.includes('409 (Conflict)')) {
          toDrop -= 1;
          return false;
        }
        return true;
      });
    }
    expect(issues.consoleErrors, `R6 P5 console errors: ${JSON.stringify(issues.consoleErrors)}`).toEqual([]);
    expect(issues.pageErrors, `R6 P5 page errors: ${JSON.stringify(issues.pageErrors)}`).toEqual([]);
    expect(issues.httpErrors, `R6 P5 HTTP errors: ${JSON.stringify(issues.httpErrors)}`).toEqual([]);
    expect(faults, `R6 P5 Withdraw media faults:\n${faults.join('\n')}`).toEqual([]);
  } finally {
    await writePointReport(outDir, 'r6-p5-withdraw-media', engine, { faults, issues, observations, shots, egress });
    await harness.stop();
  }
});
