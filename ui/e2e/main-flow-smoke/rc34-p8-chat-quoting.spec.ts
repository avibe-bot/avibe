/**
 * rc34 Row 7 — Point 8: Quoting in a Chat, letters off (#6745 check).
 * Instrumented with per-step console timing, 3s liveness probes (sign-in, chat open, hover),
 * and explicit 10s timeouts on every hover/click/screenshot to pinpoint any page freeze vs rig issue.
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
  livenessProbe,
  PHONE,
  Rc34Row7ManagedHarness,
  saveShot,
  setUiLanguage,
  signInPage,
  waitVisible,
  writePointReport,
  type PageIssueLog,
} from './rc34Row7Client';

type QuoteSeed = {
  chat_id: string;
  msg_whole_id: string;
  msg_whole_text: string;
  picked_sentence: string;
  msg_img_id: string;
  msg_file_id: string;
  file_name: string;
};

async function openMessageQuoteAction(
  page: Page,
  msgId: string,
  isPhone: boolean,
  logStep: (s: string) => void,
  liveness?: Record<string, string>,
  probeLabel?: string,
): Promise<void> {
  const row = page.locator(`[data-message-id="${msgId}"]`).first();
  logStep(`openQuote(${msgId}): wait row visible`);
  await expect(row).toBeVisible({ timeout: 10_000 });
  logStep(`openQuote(${msgId}): scrollIntoView`);
  await row.evaluate((el) => el.scrollIntoView({ block: 'center' }));
  await page.waitForTimeout(250);
  const bubble = row.locator('[data-message-bubble]').first();
  await expect(bubble).toBeVisible({ timeout: 10_000 });
  if (isPhone) {
    const box = (await bubble.boundingBox())!;
    logStep(`openQuote(${msgId}): phone tap bubble`);
    await page.mouse.click(box.x + 12, box.y + 12);
    const quoteBtn = page.getByRole('button', { name: /^Quote$/i }).last();
    await expect(quoteBtn).toBeVisible({ timeout: 10_000 });
    await quoteBtn.click({ timeout: 10_000 });
  } else {
    logStep(`openQuote(${msgId}): mouse.move(10,10)`);
    await page.mouse.move(10, 10);
    await page.waitForTimeout(100);
    logStep(`openQuote(${msgId}): row.hover(10s)`);
    await row.hover({ timeout: 10_000 });
    if (liveness && probeLabel) {
      liveness[probeLabel] = await livenessProbe(page, probeLabel);
    }
    const quoteBtn = row.locator('button[aria-label="Quote"]').first();
    if (await waitVisible(quoteBtn, 4_000)) {
      logStep(`openQuote(${msgId}): click row Quote btn`);
      try {
        await quoteBtn.click({ timeout: 5_000 });
      } catch {
        // Re-hover row and click DOM button directly if pointer transit across gap unmounted hover bar
        await row.hover({ timeout: 5_000 });
        await waitVisible(quoteBtn, 4_000);
        await quoteBtn.evaluate((el) => (el as HTMLButtonElement).click());
      }
    } else {
      await bubble.hover({ timeout: 10_000 });
      const fallbackBtn = page.locator('button[aria-label="Quote"]').last();
      await expect(fallbackBtn).toBeVisible({ timeout: 10_000 });
      logStep(`openQuote(${msgId}): click fallback Quote btn`);
      await fallbackBtn.evaluate((el) => (el as HTMLButtonElement).click());
    }
  }
}

async function assertDraftQuote(page: Page, expectedText: string, label: string, faults: string[]): Promise<void> {
  const draft = page.locator('[data-draft-quote]').first();
  if (!(await waitVisible(draft, 10_000))) {
    faults.push(`P8 [${label}]: [data-draft-quote] not visible`);
    return;
  }
  await expect(draft).toContainText(expectedText, { timeout: 10_000 }).catch(() => {});
  const info = await draft.evaluate((el) => ({
    text: (el.textContent ?? '').trim(),
    hasQuoteIcon: Boolean(el.querySelector('svg.lucide-quote')),
    hasMailIcon: Boolean(el.querySelector('svg.lucide-mail')),
  }));
  if (!info.hasQuoteIcon || info.hasMailIcon) {
    faults.push(`P8 [${label}]: draft quote icon wrong (hasQuote=${info.hasQuoteIcon}, hasMail=${info.hasMailIcon})`);
  }
  if (!info.text.includes(expectedText)) {
    faults.push(`P8 [${label}]: draft quote expected "${expectedText}", got "${info.text}"`);
  }
}

async function dropDraftQuote(page: Page, label: string, faults: string[]): Promise<void> {
  const dropBtn = page.locator('[data-draft-quote] button[aria-label="Remove the quote"]').first();
  if (!(await waitVisible(dropBtn, 8_000))) {
    faults.push(`P8 [${label}]: Remove the quote (X) button not visible`);
    return;
  }
  await dropBtn.click({ timeout: 10_000 });
  await expect(page.locator('[data-draft-quote]')).toHaveCount(0, { timeout: 8_000 }).catch(() => {
    faults.push(`P8 [${label}]: clicking X did not remove [data-draft-quote]`);
  });
}

test('Row 7 Point 8: Quoting in a chat (whole, picked sentence, image, file, reload draft, sent jump, dispatch text, withdrawn)', async ({
  browser,
}, testInfo) => {
  test.setTimeout(150_000);
  const engine = testInfo.project.name;
  const startedAt = Date.now();
  const steps: string[] = [];
  const liveness: Record<string, string> = {};
  const logStep = (s: string) => {
    const line = `[P8 ${engine} +${((Date.now() - startedAt) / 1000).toFixed(1)}s] ${s}`;
    steps.push(line);
    console.log(line);
  };

  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/rc34-row7-reports', engine, 'p8-chat-quoting');
  logStep('0. start harness(quoting)');
  const harness = new Rc34Row7ManagedHarness<QuoteSeed>();
  const info = await harness.start('quoting');
  const origin = info.instances.a.origin;
  const seed = info.seed_meta;

  const violations: EgressViolation[] = [];
  const issues: PageIssueLog = { consoleErrors: [], proxyDrops: [], pageErrors: [], httpErrors: [] };
  const faults: string[] = [];
  const shots: string[] = [];
  const observations: Record<string, unknown> = { steps, liveness };

  let egress: unknown = null;
  try {
    // --- Desktop 1280x800: full Point 8 flow ---
    logStep('1. create desktop context & sign in');
    const ctxDesk = await browser.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP });
    violations.push(...(await installBrowserLoopbackGuard(ctxDesk)));
    const page = await ctxDesk.newPage();
    attachIssueTracker(page, issues);
    await signInPage(page, origin);
    liveness['after-signin'] = await livenessProbe(page, `${engine}/after-signin`);

    logStep(`2. open chat /chat/${seed.chat_id}`);
    await gotoWithRetry(page, `${origin}/chat/${seed.chat_id}`, 15_000);
    if (!(await waitVisible(page.locator(`[data-message-id="${seed.msg_file_id}"]`), 12_000))) {
      logStep('2b. retry open chat after initial wait');
      await gotoWithRetry(page, `${origin}/chat/${seed.chat_id}`, 15_000);
    }
    await expect(page.locator(`[data-message-id="${seed.msg_file_id}"]`)).toBeVisible({ timeout: 15_000 });
    liveness['after-chat-open'] = await livenessProbe(page, `${engine}/after-chat-open`);

    // 1. Quote whole partner message -> Quote icon (no Mail), right words, X drops it
    logStep('3. quote whole partner message');
    await openMessageQuoteAction(page, seed.msg_whole_id, false, logStep, liveness, `${engine}/after-hover-whole`);
    await assertDraftQuote(page, 'Alpha lead sentence from partner', 'desktop-whole', faults);
    shots.push(await saveShot(page, outDir, 'desktop-draft-quote-whole.png'));
    await dropDraftQuote(page, 'desktop-whole', faults);

    // 2. Quote a picked sentence via real mouse drag across the exact Range rect -> SelectionQuoteToolbar
    logStep('4. quote picked sentence');
    const wholeRow = page.locator(`[data-message-id="${seed.msg_whole_id}"]`).first();
    await wholeRow.evaluate((el) => el.scrollIntoView({ block: 'center' }));
    await page.waitForTimeout(250);
    const dragCoords = await page.evaluate(
      ({ mid, sentence }) => {
        const bubble = document.querySelector(`[data-message-id="${mid}"] [data-message-bubble]`);
        if (!bubble) return null;
        const walker = document.createTreeWalker(bubble, NodeFilter.SHOW_TEXT);
        let node: Node | null;
        while ((node = walker.nextNode())) {
          const idx = (node.textContent ?? '').indexOf(sentence);
          if (idx !== -1) {
            const range = document.createRange();
            range.setStart(node, idx);
            range.setEnd(node, idx + sentence.length);
            const rects = Array.from(range.getClientRects()).filter((r) => r.width > 0 && r.height > 0);
            if (!rects.length) return null;
            const first = rects[0];
            const last = rects[rects.length - 1];
            return {
              x1: first.left + 2,
              y1: first.top + first.height / 2,
              x2: last.right - 2,
              y2: last.top + last.height / 2,
            };
          }
        }
        return null;
      },
      { mid: seed.msg_whole_id, sentence: seed.picked_sentence },
    );
    if (!dragCoords) {
      faults.push('P8 [desktop-picked]: could not locate picked sentence text coordinates');
    } else {
      await page.mouse.move(dragCoords.x1, dragCoords.y1);
      await page.mouse.down();
      await page.mouse.move(dragCoords.x2, dragCoords.y2, { steps: 10 });
      await page.mouse.up();
      await page.waitForTimeout(250);
      const selQuoteBtn = page.getByRole('button', { name: /^Quote$/i }).last();
      if (!(await waitVisible(selQuoteBtn, 6_000))) {
        faults.push('P8 [desktop-picked]: SelectionQuoteToolbar Quote button did not appear');
      } else {
        await selQuoteBtn.click({ timeout: 10_000 });
        const ed = page.locator('[contenteditable="true"]').first();
        await expect(ed).toContainText('Beta picked sentence for partial quote', { timeout: 8_000 }).catch(() => {
          faults.push('P8 [desktop-picked]: clicking SelectionQuoteToolbar Quote did not insert picked sentence into composer');
        });
        observations['desktop-picked-composer-text'] = (await ed.innerText().catch(() => '')).trim();
        shots.push(await saveShot(page, outDir, 'desktop-draft-quote-picked.png'));
        await ed.click({ timeout: 10_000 });
        await page.keyboard.press('ControlOrMeta+a');
        await page.keyboard.press('Backspace');
        await page.waitForTimeout(200);
      }
    }

    // 3. Quote message with a picture -> "Picture" + Quote icon, X drops it
    logStep('5. quote image message');
    await openMessageQuoteAction(page, seed.msg_img_id, false, logStep);
    await assertDraftQuote(page, 'Picture', 'desktop-image', faults);
    await dropDraftQuote(page, 'desktop-image', faults);

    // 4. Quote message with a file -> "quote-doc.txt" + Quote icon, X drops it
    logStep('6. quote file message');
    await openMessageQuoteAction(page, seed.msg_file_id, false, logStep);
    await assertDraftQuote(page, seed.file_name, 'desktop-file', faults);
    shots.push(await saveShot(page, outDir, 'desktop-draft-quote-file.png'));
    await dropDraftQuote(page, 'desktop-file', faults);

    // 5. Reload persistence: quote whole message + type draft text -> reload -> still hangs WITH typed text!
    logStep('7. quote whole + type draft + reload persistence');
    await openMessageQuoteAction(page, seed.msg_whole_id, false, logStep);
    await assertDraftQuote(page, 'Alpha lead sentence from partner', 'desktop-reload-before', faults);
    const editor = page.locator('[contenteditable="true"]').first();
    await editor.click({ timeout: 10_000 });
    const draftTyped = `SMOKE_PROBE_QUOTED_REPLY_${engine}`;
    const draftSaved = page
      .waitForResponse((r) => r.request().method() === 'PUT' && r.url().includes(`/api/sessions/${seed.chat_id}/draft`), {
        timeout: 8_000,
      })
      .catch(() => null);
    await page.keyboard.type(draftTyped, { delay: 20 });
    await draftSaved;
    await page.waitForTimeout(700);

    await page.reload({ waitUntil: 'domcontentloaded', timeout: 15_000 });
    await expect(page.locator('[data-draft-quote]').first()).toBeVisible({ timeout: 12_000 }).catch(() => {
      faults.push('P8 [desktop-reload]: [data-draft-quote] did not survive reload');
    });
    await assertDraftQuote(page, 'Alpha lead sentence from partner', 'desktop-reload-after', faults);
    await expect(page.locator('[contenteditable="true"]').first()).toContainText(draftTyped, { timeout: 10_000 }).catch(() => {});
    const restoredText = (await page.locator('[contenteditable="true"]').first().innerText().catch(() => '')).trim();
    observations['desktop-restored-draft-text'] = restoredText;
    if (!restoredText.includes(draftTyped)) {
      faults.push(`P8 [desktop-reload]: typed draft text lost on reload (got "${restoredText}")`);
    }
    shots.push(await saveShot(page, outDir, 'desktop-after-reload-hanging.png'));

    // 6. Send -> bubble has [data-message-quote] at top (Quote icon, never Mail), tap jumps, fake_claude prompt names quoted words!
    logStep('8. send quoted message + check sent bubble + agent prompt + jump');
    const sendBtn = page.locator('button[type="submit"], button[aria-label*="Send" i]').last();
    await sendBtn.click({ timeout: 10_000 });
    const sentQuote = page.locator('[data-message-quote]').last();
    await expect(sentQuote).toBeVisible({ timeout: 12_000 });
    const sentInfo = await sentQuote.evaluate((el) => ({
      text: (el.textContent ?? '').trim(),
      disabled: (el as HTMLButtonElement).disabled,
      hasQuoteIcon: Boolean(el.querySelector('svg.lucide-quote')),
      hasMailIcon: Boolean(el.querySelector('svg.lucide-mail')),
    }));
    observations['desktop-sent-quote'] = sentInfo;
    if (!sentInfo.hasQuoteIcon || sentInfo.hasMailIcon || sentInfo.disabled || !sentInfo.text.includes('Alpha lead sentence')) {
      faults.push(`P8 [desktop-sent]: sent [data-message-quote] wrong: ${JSON.stringify(sentInfo)}`);
    }
    shots.push(await saveShot(page, outDir, 'desktop-sent-quote-bubble.png'));

    await expect(page.locator('body')).toContainText('SMOKE_AGENT_REPLY', { timeout: 20_000 }).catch(() => {
      faults.push('P8 [desktop-agent]: fake_claude did not reply after sending quoted message');
    });
    const dispatchRes = await harness.controlPost<{ dispatch_texts?: string[]; claude_prompts?: string[] }>(
      '/__control/last-dispatch-text',
      { session_id: seed.chat_id },
    );
    observations['desktop-dispatch-texts'] = dispatchRes.dispatch_texts;
    observations['desktop-claude-prompts'] = dispatchRes.claude_prompts;
    const newestPrompt = (dispatchRes.claude_prompts ?? []).slice(-1)[0] ?? '';
    if (!newestPrompt.includes('Alpha lead sentence')) {
      faults.push(`P8 [desktop-agent]: prompt received by fake_claude did not name the quoted words (prompt=${JSON.stringify(newestPrompt.slice(0, 400))})`);
    }

    await sentQuote.click({ timeout: 10_000 });
    await page.waitForTimeout(600);
    const jumpedInView = await page.locator(`[data-message-id="${seed.msg_whole_id}"]`).first().evaluate((el) => {
      const r = el.getBoundingClientRect();
      return r.top >= -10 && r.bottom <= window.innerHeight + 100;
    });
    observations['desktop-jumped-in-view'] = jumpedInView;
    if (!jumpedInView) {
      faults.push('P8 [desktop-jump]: tapping [data-message-quote] did not jump to the quoted message');
    }

    // 7. Withdraw the quoted message -> reload in Chinese -> disabled 「已撤回」!
    logStep('9. withdraw quoted message + reload zh');
    const wdRes = await harness.controlPost<{ ok?: boolean; rowcount?: number }>('/__control/withdraw-message', {
      session_id: seed.chat_id,
      message_id: seed.msg_whole_id,
    });
    observations['desktop-withdraw-control'] = wdRes;
    if (!wdRes.ok || wdRes.rowcount !== 1) {
      faults.push(`P8 [desktop-withdrawn]: control withdraw-message did not update 1 row: ${JSON.stringify(wdRes)}`);
    }
    await setUiLanguage(page, 'zh', harness);
    await gotoWithRetry(page, `${origin}/chat/${seed.chat_id}`, 15_000);
    const withdrawnQuote = page.locator('[data-message-quote]').last();
    await expect(withdrawnQuote).toBeVisible({ timeout: 12_000 });
    await expect(withdrawnQuote).toContainText(/已撤回|Taken back/, { timeout: 12_000 }).catch(() => {});
    const withdrawnInfo = await withdrawnQuote.evaluate((el) => ({
      text: (el.textContent ?? '').trim(),
      disabled: (el as HTMLButtonElement).disabled,
    }));
    observations['desktop-withdrawn-quote'] = withdrawnInfo;
    if (!withdrawnInfo.disabled || !/已撤回|Taken back/.test(withdrawnInfo.text)) {
      faults.push(`P8 [desktop-withdrawn]: expected disabled Taken back/已撤回, got ${JSON.stringify(withdrawnInfo)}`);
    }
    shots.push(await saveShot(page, outDir, 'desktop-withdrawn-quote-zh.png'));

    await setUiLanguage(page, 'en', harness);
    await page.close().catch(() => {});
    await ctxDesk.close().catch(() => {});

    // --- Phone 390x844: quote message by tap -> draft quote visible with Quote icon -> X removes ---
    logStep('10. phone 390x844 tap-to-quote');
    const ctxPhone = await browser.newContext({ ignoreHTTPSErrors: true, viewport: PHONE, hasTouch: true });
    violations.push(...(await installBrowserLoopbackGuard(ctxPhone)));
    const phone = await ctxPhone.newPage();
    attachIssueTracker(phone, issues);
    await signInPage(phone, origin);
    await gotoWithRetry(phone, `${origin}/chat/${seed.chat_id}`, 15_000);
    await expect(phone.locator(`[data-message-id="${seed.msg_file_id}"]`)).toBeVisible({ timeout: 12_000 });
    await openMessageQuoteAction(phone, seed.msg_file_id, true, logStep);
    await assertDraftQuote(phone, seed.file_name, 'phone-file', faults);
    shots.push(await saveShot(phone, outDir, 'phone-draft-quote-file.png'));
    await dropDraftQuote(phone, 'phone-file', faults);
    await phone.close().catch(() => {});
    await ctxPhone.close().catch(() => {});

    logStep('11. done & egress audit');
    egress = await assertZeroLoopbackViolations(
      harness as unknown as Parameters<typeof assertZeroLoopbackViolations>[0],
      violations,
    );
    expect(issues.consoleErrors, `P8 console errors: ${JSON.stringify(issues.consoleErrors)}`).toEqual([]);
    expect(issues.pageErrors, `P8 page errors: ${JSON.stringify(issues.pageErrors)}`).toEqual([]);
    expect(issues.httpErrors, `P8 HTTP errors: ${JSON.stringify(issues.httpErrors)}`).toEqual([]);
    expect(faults, `P8 Chat quoting faults:\n${faults.join('\n')}`).toEqual([]);
  } finally {
    await writePointReport(outDir, 'p8-chat-quoting', engine, { faults, issues, observations, shots, egress });
    await harness.stop();
  }
});
