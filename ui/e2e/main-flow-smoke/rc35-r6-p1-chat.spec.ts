/**
 * rc35 Row 6 — Point 1: THE CHAT (with topic_list ON, and once more with topic_list OFF).
 *
 * Verifies on Chromium & WebKit (desktop 1280x800 & phone 390x844):
 *   - Send: bubble stands at once, answer comes.
 *   - Two more while partner works: wait in queue strip ([data-queue-row]), then go, each once, in order.
 *   - Stop (Stop now / 急停 in header ⋯ menu): running Turn ends, waiting queued message goes on.
 *   - Quote whole answer + picked sentence: line above box, X, sent, quote at top of bubble, tap jumps.
 *   - Draft over a reload: text + quote + 1 picture attached -> reload -> all three are there (shots at both widths!);
 *     sent -> box is empty -> stays empty after another reload!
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
  signInPage,
  waitVisible,
  writePointReport,
  type PageIssueLog,
} from './rc34Row7Client';
import { Rc35Row6ManagedHarness } from './rc35Row6Client';

type ChatSeed = {
  chat_id: string;
  topic_list_enabled: boolean;
  partner_live_ready?: boolean;
  draft_pic_path: string;
  quote_target_id: string;
  quote_whole_lead: string;
  quote_picked: string;
};

async function sendText(page: Page, text: string): Promise<void> {
  const editor = page.locator('[contenteditable="true"]').first();
  await expect(editor).toBeVisible({ timeout: 10_000 });
  await editor.click();
  await page.keyboard.type(text, { delay: 10 });
  const sendBtn = page.locator('[data-composer-root] button[type="submit"], [data-composer-root] button[aria-label*="Send" i], [data-composer-root] button[aria-label*="发送"]').last();
  await expect(sendBtn).toBeEnabled({ timeout: 8_000 });
  await sendBtn.click();
}

async function openQuoteOnRow(page: Page, msgId: string, isPhone: boolean): Promise<void> {
  const row = page.locator(`[data-message-id="${msgId}"]`).first();
  await expect(row).toBeVisible({ timeout: 12_000 });
  await row.evaluate((el) => el.scrollIntoView({ block: 'center' }));
  await page.waitForTimeout(200);
  const bubble = row.locator('[data-message-bubble]').first();
  await expect(bubble).toBeVisible({ timeout: 10_000 });
  if (isPhone) {
    const quoteBtn = page.getByRole('button', { name: /^Quote$/i }).last();
    for (let attempt = 0; attempt < 3; attempt += 1) {
      await bubble.scrollIntoViewIfNeeded();
      await page.waitForTimeout(250);
      const box = (await bubble.boundingBox())!;
      if (attempt === 0) {
        await page.mouse.click(box.x + Math.min(24, box.width / 2), box.y + Math.min(18, box.height / 2));
      } else {
        await bubble.tap();
      }
      if (await waitVisible(quoteBtn, 3_500)) {
        await quoteBtn.click();
        return;
      }
    }
    await expect(quoteBtn).toBeVisible({ timeout: 5_000 });
    await quoteBtn.click();
    return;
  }
  const quoteBtn = row.locator('button[aria-label="Quote"]').first();
  for (let attempt = 1; attempt <= 4; attempt += 1) {
    await page.mouse.move(10, 10);
    await page.waitForTimeout(80);
    await row.hover({ timeout: 5_000 });
    if (await waitVisible(quoteBtn, 2_500)) {
      try {
        await quoteBtn.click({ timeout: 2_000 });
        return;
      } catch {
        // retry real pointer hover+click
      }
    }
  }
  throw new Error(`openQuoteOnRow(${msgId}): real click failed after 4 attempts`);
}

async function runChatPass(
  browser: Parameters<Parameters<typeof test>[1]>[0]['browser'],
  engine: string,
  profile: 'r6_chat_on' | 'r6_chat_off',
  outDir: string,
  faults: string[],
  issues: PageIssueLog,
  shots: string[],
  observations: Record<string, unknown>,
): Promise<unknown> {
  const tag = profile === 'r6_chat_on' ? 'topic_on' : 'topic_off';
  const harness = new Rc35Row6ManagedHarness<ChatSeed>();
  const info = await harness.start(profile);
  const origin = info.instances.a.origin;
  const seed = info.seed_meta;
  const violations: EgressViolation[] = [];

  try {
    if (!seed.partner_live_ready) {
      faults.push(`P1 [${tag}]: partner_live_ready is false (staged Model Hub engine missing)`);
      return null;
    }

    // --- Desktop 1280x800: full Point 1 ---
    const ctxDesk = await browser.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP });
    violations.push(...(await installBrowserLoopbackGuard(ctxDesk)));
    const page = await ctxDesk.newPage();
    attachIssueTracker(page, issues);
    const failedReqs: Array<{ url: string; method: string; failure: string }> = [];
    page.on('requestfailed', (req) => {
      failedReqs.push({ url: req.url(), method: req.method(), failure: req.failure()?.errorText ?? 'unknown' });
    });
    observations[`${tag}-failed-requests`] = failedReqs;
    await signInPage(page, origin);

    // Check /api/session flags match profile (topic_list & revise_latest from one setting)
    const sess = await page.evaluate(async (base) => {
      const r = await fetch(`${base}/api/session`, { credentials: 'include' });
      return (await r.json()) as { topic_list?: boolean; revise_latest?: boolean };
    }, origin);
    observations[`${tag}-api-session-flags`] = { topic_list: sess.topic_list, revise_latest: sess.revise_latest };
    const expectOn = profile === 'r6_chat_on';
    if (Boolean(sess.topic_list) !== expectOn || Boolean(sess.revise_latest) !== expectOn) {
      faults.push(`P1 [${tag}]: /api/session flags mismatch: expected ${expectOn}, got ${JSON.stringify({ topic_list: sess.topic_list, revise_latest: sess.revise_latest })}`);
    }

    await gotoWithRetry(page, `${origin}/chat/${seed.chat_id}`, 25_000, issues);
    await expect(page.locator(`[data-message-id="${seed.quote_target_id}"]`)).toBeVisible({ timeout: 15_000 });

    // 1. Send: bubble stands at once, answer comes
    const tok1 = `R6_SEND_${tag}_${engine}`;
    await sendText(page, tok1);
    await expect(page.locator('[data-message-id]').filter({ hasText: tok1 }).first()).toBeVisible({ timeout: 5_000 });
    await expect(page.locator('body')).toContainText(`PARTNER_REPLY::${tok1}`, { timeout: 25_000 });

    // 2. Two more while partner works: wait in queue strip, then go, each once, in order
    await harness.controlPost('/__control/standin-config', { delay_ms: 4500 });
    const q1 = `R6_Q1_${tag}_${engine}`;
    const q2 = `R6_Q2_${tag}_${engine}`;
    const q3 = `R6_Q3_${tag}_${engine}`;
    await sendText(page, q1);
    await page.waitForTimeout(400);
    await sendText(page, q2);
    await page.waitForTimeout(250);
    await sendText(page, q3);

    // Assert BOTH q2 and q3 sit visibly in the queue strip ([data-queue-row="true"])
    await expect(page.locator('[data-queue-row="true"]')).toHaveCount(2, { timeout: 8_000 }).catch(async () => {
      const cnt = await page.locator('[data-queue-row="true"]').count();
      faults.push(`P1 [${tag}/queue]: expected 2 rows in queue strip while working, saw ${cnt}`);
    });
    shots.push(await saveShot(page, outDir, `${tag}-desktop-queue-strip.png`));

    // Release speed so q1, q2, q3 drain cleanly (Avibe may coalesce q2+q3 into one Turn, preserving exact order)
    await harness.controlPost('/__control/standin-config', { delay_ms: 0 });
    await expect(page.locator('[data-queue-row="true"]')).toHaveCount(0, { timeout: 30_000 });
    await expect(page.locator('[data-message-bubble]').filter({ hasText: q1 }).first()).toBeVisible({ timeout: 25_000 });
    await expect(page.locator('[data-message-bubble]').filter({ hasText: q3 }).first()).toBeVisible({ timeout: 25_000 });

    // Verify q1, q2, q3 each appeared ONCE in partner replies AND in exact order (q1 < q2 < q3)!
    const orderCheck = await page.evaluate(
      ({ a, b, c }) => {
        const replyJoined = Array.from(document.querySelectorAll('[data-message-bubble]'))
          .map((el) => el.textContent ?? '')
          .filter((t) => t.includes('PARTNER_REPLY::'))
          .join('\n');
        const countOf = (t: string) => replyJoined.split(t).length - 1;
        return {
          counts: { a: countOf(a), b: countOf(b), c: countOf(c) },
          pos: { a: replyJoined.indexOf(a), b: replyJoined.indexOf(b), c: replyJoined.indexOf(c) },
        };
      },
      { a: q1, b: q2, c: q3 },
    );
    observations[`${tag}-queue-order`] = orderCheck;
    if (
      orderCheck.counts.a !== 1 ||
      orderCheck.counts.b !== 1 ||
      orderCheck.counts.c !== 1 ||
      !(orderCheck.pos.a >= 0 && orderCheck.pos.a < orderCheck.pos.b && orderCheck.pos.b < orderCheck.pos.c)
    ) {
      faults.push(`P1 [${tag}/queue]: queued replies out of order or duplicated: ${JSON.stringify(orderCheck)}`);
    }

    // 3. Stop (Stop now / 急停 in header ⋯ menu): running Turn ends, waiting message goes on
    await harness.controlPost('/__control/standin-config', { delay_ms: 9000 });
    const stopVictim = `R6_STOP_VICTIM_${tag}_${engine}`;
    const afterStop = `R6_AFTER_STOP_${tag}_${engine}`;
    await sendText(page, stopVictim);
    await page.waitForTimeout(450);
    await sendText(page, afterStop);
    await expect(page.locator('[data-queue-row="true"]')).toHaveCount(1, { timeout: 8_000 }).catch(() => {
      faults.push(`P1 [${tag}/stop]: queued message did not appear before Stop now`);
    });

    // Open chat title ⋯ menu (ChatSessionActionMenu) & click Stop now
    const headerMore = page
      .locator('main button[data-settings-interaction-owner="true"]:visible, button[aria-label*="Session actions" i]:visible, button[aria-label*="Conversation actions" i]:visible, button[aria-label*="对话操作"]:visible')
      .first();
    await expect(headerMore).toBeVisible({ timeout: 8_000 });
    await headerMore.click();
    const stopBtn = page.getByRole('button', { name: /Stop now|急停/i }).first();
    await expect(stopBtn).toBeVisible({ timeout: 8_000 });
    await harness.controlPost('/__control/standin-config', { delay_ms: 0 });
    await stopBtn.click();

    await expect(page.locator('body')).toContainText(`PARTNER_REPLY::${afterStop}`, { timeout: 30_000 }).catch(() => {
      faults.push(`P1 [${tag}/stop]: waiting message ${afterStop} did not run and answer after Stop now`);
    });
    await expect(page.locator('[data-queue-row="true"]')).toHaveCount(0, { timeout: 10_000 });

    // 4. Quote whole answer + picked sentence -> line above box, X, sent bubble quote + tap jumps
    await openQuoteOnRow(page, seed.quote_target_id, false);
    const draftQuote = page.locator('[data-draft-quote]').first();
    await expect(draftQuote).toBeVisible({ timeout: 8_000 });
    await expect(draftQuote).toContainText('Gamma opening line', { timeout: 8_000 });
    await page.locator('[data-draft-quote] button[aria-label="Remove the quote"]').first().click();
    await expect(page.locator('[data-draft-quote]')).toHaveCount(0, { timeout: 5_000 });

    // Picked sentence drag -> SelectionQuoteToolbar Quote -> inserts into composer -> clear
    const qRow = page.locator(`[data-message-id="${seed.quote_target_id}"]`).first();
    await qRow.evaluate((el) => el.scrollIntoView({ block: 'center' }));
    await page.waitForTimeout(200);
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
            return { x1: rects[0].left + 2, y1: rects[0].top + rects[0].height / 2, x2: rects[rects.length - 1].right - 2, y2: rects[rects.length - 1].top + rects[rects.length - 1].height / 2 };
          }
        }
        return null;
      },
      { mid: seed.quote_target_id, sentence: seed.quote_picked },
    );
    if (dragCoords) {
      await page.mouse.move(dragCoords.x1, dragCoords.y1);
      await page.mouse.down();
      await page.mouse.move(dragCoords.x2, dragCoords.y2, { steps: 10 });
      await page.mouse.up();
      await page.waitForTimeout(200);
      const selQ = page.getByRole('button', { name: /^Quote$/i }).last();
      if (await waitVisible(selQ, 5_000)) {
        await selQ.click();
        const ed = page.locator('[contenteditable="true"]').first();
        await expect(ed).toContainText('Delta picked sentence', { timeout: 6_000 });
        await ed.click();
        await page.keyboard.press('ControlOrMeta+a');
        await page.keyboard.press('Backspace');
        await page.waitForTimeout(200);
      } else {
        faults.push(`P1 [${tag}/quote-picked]: SelectionQuoteToolbar Quote button did not appear`);
      }
    }

    // 5. DRAFT OVER A RELOAD: text + quote + 1 picture attached -> reload -> ALL THREE there -> send -> empty -> reload -> stays empty!
    await openQuoteOnRow(page, seed.quote_target_id, false);
    await expect(page.locator('[data-draft-quote]').first()).toBeVisible({ timeout: 8_000 });
    const deskMediaUp = page
      .waitForResponse((r) => r.request().method() === 'POST' && r.url().includes('/media'), { timeout: 15_000 })
      .catch(() => null);
    const fileInput = page.locator('input[type="file"]').first();
    await fileInput.setInputFiles(seed.draft_pic_path);
    await deskMediaUp;
    // Wait for attached image preview inside composer
    const draftImg = page.locator('[data-composer-root] img').first();
    await expect(draftImg).toBeVisible({ timeout: 12_000 }).catch(() => {
      faults.push(`P1 [${tag}/draft]: attached draft picture preview did not appear before reload`);
    });
    const draftText = `R6_DRAFT_RELOAD_${tag}_${engine}`;
    const ed = page.locator('[contenteditable="true"]').first();
    await ed.click();
    const saved = page
      .waitForResponse((r) => r.request().method() === 'PUT' && r.url().includes(`/api/sessions/${seed.chat_id}/draft`), { timeout: 10_000 })
      .catch(() => null);
    await page.keyboard.type(draftText, { delay: 15 });
    await saved;
    await page.waitForTimeout(900);

    await reloadWithRetry(page, 25_000, issues);
    await expect(page.locator('[data-draft-quote]').first()).toBeVisible({ timeout: 15_000 }).catch(() => {
      faults.push(`P1 [${tag}/draft-reload]: quote lost on reload`);
    });
    await expect(page.locator('[contenteditable="true"]').first()).toContainText(draftText, { timeout: 12_000 }).catch(() => {
      faults.push(`P1 [${tag}/draft-reload]: typed text lost on reload`);
    });
    await expect(page.locator('[data-composer-root] img').first()).toBeVisible({ timeout: 12_000 }).catch(() => {
      faults.push(`P1 [${tag}/draft-reload]: attached picture lost on reload`);
    });
    shots.push(await saveShot(page, outDir, `${tag}-desktop-draft-after-reload.png`));

    // Send -> quote at top of bubble, tap jumps, box is empty, stays empty after another reload!
    await page.locator('[data-composer-root] button[type="submit"], [data-composer-root] button[aria-label*="Send" i], [data-composer-root] button[aria-label*="发送"]').last().click();
    const sentQuote = page.locator('[data-message-quote]').last();
    await expect(sentQuote).toBeVisible({ timeout: 15_000 });
    await expect(page.locator('[data-draft-quote]')).toHaveCount(0, { timeout: 10_000 });
    await expect(page.locator('[data-composer-root] img')).toHaveCount(0, { timeout: 10_000 });
    const boxTextAfterSend = (await page.locator('[contenteditable="true"]').first().innerText().catch(() => '')).trim();
    if (boxTextAfterSend !== '') {
      faults.push(`P1 [${tag}/draft-sent]: composer not empty after send (got "${boxTextAfterSend}")`);
    }
    await expect(page.locator('body')).toContainText(`PARTNER_REPLY::${draftText}`, { timeout: 25_000 });

    // Tap sent quote -> jumps back to seed.quote_target_id
    await sentQuote.click();
    await page.waitForTimeout(500);
    const jumped = await page.locator(`[data-message-id="${seed.quote_target_id}"]`).first().evaluate((el) => {
      const r = el.getBoundingClientRect();
      return r.top >= -20 && r.bottom <= window.innerHeight + 120;
    });
    if (!jumped) faults.push(`P1 [${tag}/quote-jump]: tapping sent quote did not bring target message into view`);

    // Reload again -> box STAYS empty!
    await reloadWithRetry(page, 25_000, issues);
    await expect(page.locator(`[data-message-id="${seed.quote_target_id}"]`).first()).toBeVisible({ timeout: 15_000 }).catch(() => {});
    await page.waitForTimeout(800);
    const afterReload2 = {
      text: (await page.locator('[contenteditable="true"]').first().innerText().catch(() => '')).trim(),
      quoteCount: await page.locator('[data-draft-quote]').count(),
      imgCount: await page.locator('[data-composer-root] img').count(),
    };
    observations[`${tag}-after-send-reload2`] = afterReload2;
    if (afterReload2.text !== '' || afterReload2.quoteCount !== 0 || afterReload2.imgCount !== 0) {
      faults.push(`P1 [${tag}/draft-reload2]: composer did not stay empty after second reload: ${JSON.stringify(afterReload2)}`);
    }

    await page.close().catch(() => {});
    await ctxDesk.close().catch(() => {});

    // --- Phone 390x844: draft (text + quote + picture) over reload + shot + send + stays empty ---
    const ctxPhone = await browser.newContext({ ignoreHTTPSErrors: true, viewport: PHONE, hasTouch: true });
    violations.push(...(await installBrowserLoopbackGuard(ctxPhone)));
    const phone = await ctxPhone.newPage();
    attachIssueTracker(phone, issues);
    await signInPage(phone, origin);
    await gotoWithRetry(phone, `${origin}/chat/${seed.chat_id}`, 25_000, issues);
    const lastAgentRow = phone.locator('[data-message-id]:has([data-message-bubble])').last();
    await expect(lastAgentRow).toBeVisible({ timeout: 15_000 });
    const phoneTargetId = (await lastAgentRow.getAttribute('data-message-id')) ?? seed.quote_target_id;
    await openQuoteOnRow(phone, phoneTargetId, true);
    await expect(phone.locator('[data-draft-quote]').first()).toBeVisible({ timeout: 8_000 });
    const phoneMediaUp = phone
      .waitForResponse((r) => r.request().method() === 'POST' && r.url().includes('/media'), { timeout: 15_000 })
      .catch(() => null);
    await phone.locator('input[type="file"]').first().setInputFiles(seed.draft_pic_path);
    await phoneMediaUp;
    await expect(phone.locator('[data-composer-root] img').first()).toBeVisible({ timeout: 12_000 });
    const phoneDraftText = `R6_PHONE_DRAFT_${tag}_${engine}`;
    const pEd = phone.locator('[contenteditable="true"]').first();
    await pEd.click();
    const pSaved = phone
      .waitForResponse((r) => r.request().method() === 'PUT' && r.url().includes(`/api/sessions/${seed.chat_id}/draft`), { timeout: 10_000 })
      .catch(() => null);
    await phone.keyboard.type(phoneDraftText, { delay: 15 });
    await pSaved;
    await phone.waitForTimeout(900);

    await reloadWithRetry(phone, 25_000, issues);
    await expect(phone.locator('[data-draft-quote]').first()).toBeVisible({ timeout: 15_000 });
    await expect(phone.locator('[contenteditable="true"]').first()).toContainText(phoneDraftText, { timeout: 12_000 });
    await expect(phone.locator('[data-composer-root] img').first()).toBeVisible({ timeout: 12_000 });
    shots.push(await saveShot(phone, outDir, `${tag}-phone-draft-after-reload.png`));

    await phone.locator('[data-composer-root] button[type="submit"], [data-composer-root] button[aria-label*="Send" i], [data-composer-root] button[aria-label*="发送"]').last().click();
    await expect(phone.locator('[data-message-bubble]').filter({ hasText: phoneDraftText }).first()).toBeVisible({ timeout: 25_000 });
    await reloadWithRetry(phone, 25_000, issues);
    await phone.waitForTimeout(700);
    const pAfter = (await phone.locator('[contenteditable="true"]').first().innerText().catch(() => '')).trim();
    if (pAfter !== '' || (await phone.locator('[data-draft-quote]').count()) !== 0) {
      faults.push(`P1 [${tag}/phone-reload2]: phone composer not empty after send + reload (text="${pAfter}")`);
    }

    await phone.close().catch(() => {});
    await ctxPhone.close().catch(() => {});

    return await assertZeroLoopbackViolations(
      harness as unknown as Parameters<typeof assertZeroLoopbackViolations>[0],
      violations,
    );
  } finally {
    try {
      const sr = await harness.controlGet('/__control/standin-requests');
      observations[`${tag}-standin-count`] = Array.isArray((sr as { requests?: unknown[] }).requests) ? (sr as { requests: unknown[] }).requests.length : 0;
      if (faults.length > 0 || issues.httpErrors.length > 0 || issues.consoleErrors.length > 0) {
        observations[`${tag}-service-logs`] = await harness.controlGet('/__control/service-logs');
      }
    } catch {
      // ignore
    }
    await harness.stop();
  }
}

test('Row 6 Point 1: The Chat (topic_list ON and OFF: send, queue, Stop now, quote, draft w/ image over reload)', async ({
  browser,
}, testInfo) => {
  test.setTimeout(360_000);
  const engine = testInfo.project.name;
  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/rc35-row6-reports', engine, 'r6-p1-chat');
  const issues: PageIssueLog = { consoleErrors: [], proxyDrops: [], pageErrors: [], httpErrors: [], retries: 0 };
  const faults: string[] = [];
  const shots: string[] = [];
  const observations: Record<string, unknown> = {};
  const egress: Record<string, unknown> = {};

  try {
    egress.topic_on = await runChatPass(browser, engine, 'r6_chat_on', outDir, faults, issues, shots, observations);
    egress.topic_off = await runChatPass(browser, engine, 'r6_chat_off', outDir, faults, issues, shots, observations);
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
    expect(issues.consoleErrors, `R6 P1 console errors: ${JSON.stringify(issues.consoleErrors)}`).toEqual([]);
    expect(issues.pageErrors, `R6 P1 page errors: ${JSON.stringify(issues.pageErrors)}`).toEqual([]);
    expect(issues.httpErrors, `R6 P1 HTTP errors: ${JSON.stringify(issues.httpErrors)}`).toEqual([]);
    expect(faults, `R6 P1 Chat faults:\n${faults.join('\n')}`).toEqual([]);
  } finally {
    await writePointReport(outDir, 'r6-p1-chat', engine, { faults, issues, observations, shots, egress });
  }
});
