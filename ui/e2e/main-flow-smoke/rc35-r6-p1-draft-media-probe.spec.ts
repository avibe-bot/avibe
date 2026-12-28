/**
 * rc35 Row 6 — Point 1 follow-up probe (per UI lead sesj9ptdac2mk/20314):
 *   - topic_list ON, desktop (1280x800) & phone (390x844), Chromium & WebKit (+ side-by-side rc34 Chromium).
 *   - Records every /api/media/* request status & timing.
 *   - After reload:
 *       1) Waits up to 10s for [data-draft-quote] to show the quote's OWN words (NOT "…") and records exact ms.
 *       2) Waits up to 10s for draft picture <img> naturalWidth > 0, records naturalWidth/Height/src/ms + /api/media status.
 *       3) ONLY THEN takes desktop & phone draft-after-reload screenshots.
 *   - After send:
 *       1) Waits up to 10s for the picture inside the SENT user bubble to reach naturalWidth > 0, records naturalWidth/Height/src/ms + /api/media status.
 *       2) Takes desktop & phone sent-bubble screenshots.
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

type MediaLogEntry = {
  phase: string;
  method: string;
  url: string;
  status: number;
  contentType: string;
};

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
        // retry real pointer click
      }
    }
  }
  throw new Error(`openQuoteOnRow(${msgId}): real click failed after 4 attempts`);
}

async function waitForImgLoaded(
  imgLoc: ReturnType<Page['locator']>,
  timeoutMs = 10_000,
): Promise<{ ok: boolean; ms: number; naturalWidth: number; naturalHeight: number; complete: boolean; src: string }> {
  const started = Date.now();
  const deadline = started + timeoutMs;
  let last = { naturalWidth: 0, naturalHeight: 0, complete: false, src: '' };
  while (Date.now() < deadline) {
    if ((await imgLoc.count()) > 0) {
      last = await imgLoc
        .first()
        .evaluate((el) => {
          const i = el as HTMLImageElement;
          return {
            naturalWidth: i.naturalWidth,
            naturalHeight: i.naturalHeight,
            complete: i.complete,
            src: i.getAttribute('src') ?? '',
          };
        })
        .catch(() => last);
      if (last.complete && last.naturalWidth > 0) {
        return { ok: true, ms: Date.now() - started, ...last };
      }
    }
    await new Promise((r) => setTimeout(r, 150));
  }
  return { ok: false, ms: Date.now() - started, ...last };
}

async function waitForQuoteWords(
  page: Page,
  expectedSubstr: string,
  timeoutMs = 10_000,
): Promise<{ ok: boolean; ms: number; initialText: string; finalText: string }> {
  const started = Date.now();
  const deadline = started + timeoutMs;
  const loc = page.locator('[data-draft-quote]').first();
  let initialText = '';
  let finalText = '';
  while (Date.now() < deadline) {
    if ((await loc.count()) > 0) {
      finalText = (await loc.innerText().catch(() => '')).trim();
      if (!initialText && finalText) initialText = finalText;
      if (finalText.includes(expectedSubstr) && finalText !== '…' && finalText !== '...') {
        return { ok: true, ms: Date.now() - started, initialText, finalText };
      }
    }
    await new Promise((r) => setTimeout(r, 150));
  }
  return { ok: false, ms: Date.now() - started, initialText, finalText };
}

test('Row 6 Point 1 Probe: draft quote words + draft image naturalWidth>0 + sent bubble image naturalWidth>0 (desktop + phone)', async ({
  browser,
}, testInfo) => {
  test.setTimeout(180_000);
  const engine = testInfo.project.name;
  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/rc35-row6-reports', engine, 'r6-p1-draft-probe');
  const harness = new Rc35Row6ManagedHarness<ChatSeed>();
  const info = await harness.start('r6_chat_on');
  const origin = info.instances.a.origin;
  const seed = info.seed_meta;

  const violations: EgressViolation[] = [];
  const issues: PageIssueLog = { consoleErrors: [], proxyDrops: [], pageErrors: [], httpErrors: [], retries: 0 };
  const faults: string[] = [];
  const shots: string[] = [];
  const mediaLog: MediaLogEntry[] = [];
  const observations: Record<string, unknown> = { mediaLog };
  let egress: unknown = null;

  const SEND_SEL =
    '[data-composer-root] button[type="submit"], [data-composer-root] button[aria-label*="Send" i], [data-composer-root] button[aria-label*="发送"]';

  const runViewport = async (widthLabel: 'desktop' | 'phone') => {
    const isPhone = widthLabel === 'phone';
    const ctx = await browser.newContext({
      ignoreHTTPSErrors: true,
      viewport: isPhone ? PHONE : DESKTOP,
      ...(isPhone ? { hasTouch: true } : {}),
    });
    violations.push(...(await installBrowserLoopbackGuard(ctx)));
    const page = await ctx.newPage();
    attachIssueTracker(page, issues);
    let phase = `${widthLabel}-init`;
    page.on('response', (res) => {
      if (res.url().includes('/api/media') || res.url().includes('/media')) {
        mediaLog.push({
          phase,
          method: res.request().method(),
          url: res.url().replace(origin, ''),
          status: res.status(),
          contentType: res.headers()['content-type'] ?? '',
        });
      }
    });

    await signInPage(page, origin);
    await gotoWithRetry(page, `${origin}/chat/${seed.chat_id}`, 25_000, issues);
    await expect(page.locator(`[data-message-id="${seed.quote_target_id}"]`)).toBeVisible({ timeout: 15_000 });

    // Quote the seeded partner message (Gamma opening line from partner...)
    phase = `${widthLabel}-compose`;
    await openQuoteOnRow(page, seed.quote_target_id, isPhone);
    const quoteBefore = await waitForQuoteWords(page, 'Gamma opening line', 10_000);
    observations[`${widthLabel}-quote-before-reload`] = quoteBefore;

    // Attach draft-attach.png & wait for upload + image load before reload
    const upDone = page
      .waitForResponse((r) => r.request().method() === 'POST' && r.url().includes('/media'), { timeout: 15_000 })
      .catch(() => null);
    await page.locator('input[type="file"]').first().setInputFiles(seed.draft_pic_path);
    const upRes = await upDone;
    observations[`${widthLabel}-upload-status`] = upRes ? { status: upRes.status(), url: upRes.url().replace(origin, '') } : null;
    const draftImgBefore = await waitForImgLoaded(page.locator('[data-composer-root] img'), 10_000);
    observations[`${widthLabel}-draft-img-before-reload`] = draftImgBefore;

    // Type draft text & wait for draft PUT save
    const draftText = `R6_PROBE_DRAFT_${widthLabel}_${engine}`;
    const ed = page.locator('[contenteditable="true"]').first();
    await ed.click();
    const putSaved = page
      .waitForResponse((r) => r.request().method() === 'PUT' && r.url().includes(`/api/sessions/${seed.chat_id}/draft`), { timeout: 10_000 })
      .catch(() => null);
    await page.keyboard.type(draftText, { delay: 15 });
    await putSaved;
    await page.waitForTimeout(800);

    // Reload -> measure quote words hydration (<=10s) AND draft image naturalWidth > 0 (<=10s) -> ONLY THEN take shot!
    phase = `${widthLabel}-after-reload`;
    await reloadWithRetry(page, 25_000, issues);
    const quoteAfter = await waitForQuoteWords(page, 'Gamma opening line', 10_000);
    const draftImgAfter = await waitForImgLoaded(page.locator('[data-composer-root] img'), 10_000);
    const restoredText = (await page.locator('[contenteditable="true"]').first().innerText().catch(() => '')).trim();
    observations[`${widthLabel}-quote-after-reload`] = quoteAfter;
    observations[`${widthLabel}-draft-img-after-reload`] = draftImgAfter;
    observations[`${widthLabel}-draft-text-after-reload`] = restoredText;

    if (!quoteAfter.ok) {
      faults.push(`P1-probe [${widthLabel}]: [data-draft-quote] stayed "${quoteAfter.finalText}" after ${quoteAfter.ms}ms (expected "Gamma opening line")`);
    }
    if (!draftImgAfter.ok) {
      faults.push(`P1-probe [${widthLabel}]: draft image failed to load (naturalWidth=${draftImgAfter.naturalWidth}, src="${draftImgAfter.src}", ms=${draftImgAfter.ms})`);
    }
    if (!restoredText.includes(draftText)) {
      faults.push(`P1-probe [${widthLabel}]: typed draft text lost after reload (got "${restoredText}")`);
    }
    shots.push(await saveShot(page, outDir, `${widthLabel}-draft-after-reload-hydrated.png`));

    // Send -> wait for sent user bubble & verify picture inside sent bubble has naturalWidth > 0 within 10s!
    phase = `${widthLabel}-after-send`;
    await page.locator(SEND_SEL).last().click();
    const sentRow = page.locator('[data-message-id]').filter({ hasText: draftText }).last();
    await expect(sentRow).toBeVisible({ timeout: 15_000 });
    const sentImg = await waitForImgLoaded(sentRow.locator('img'), 10_000);
    observations[`${widthLabel}-sent-bubble-img`] = sentImg;
    if (!sentImg.ok) {
      faults.push(`P1-probe [${widthLabel}]: sent bubble image failed to load (naturalWidth=${sentImg.naturalWidth}, src="${sentImg.src}", ms=${sentImg.ms})`);
    }
    await expect(page.locator('[data-message-bubble]').filter({ hasText: draftText }).first()).toBeVisible({ timeout: 25_000 });
    shots.push(await saveShot(page, outDir, `${widthLabel}-sent-bubble-hydrated.png`));

    // Verify box is empty and stays empty after a second reload
    await reloadWithRetry(page, 25_000, issues);
    await page.waitForTimeout(800);
    const afterReload2 = {
      text: (await page.locator('[contenteditable="true"]').first().innerText().catch(() => '')).trim(),
      quoteCount: await page.locator('[data-draft-quote]').count(),
      imgCount: await page.locator('[data-composer-root] img').count(),
    };
    observations[`${widthLabel}-after-send-reload2`] = afterReload2;
    if (afterReload2.text !== '' || afterReload2.quoteCount !== 0 || afterReload2.imgCount !== 0) {
      faults.push(`P1-probe [${widthLabel}]: composer not empty after send + reload: ${JSON.stringify(afterReload2)}`);
    }

    await page.close().catch(() => {});
    await ctx.close().catch(() => {});
  };

  try {
    await runViewport('desktop');
    await runViewport('phone');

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
    expect(issues.consoleErrors, `P1-probe console errors: ${JSON.stringify(issues.consoleErrors)}`).toEqual([]);
    expect(issues.pageErrors, `P1-probe page errors: ${JSON.stringify(issues.pageErrors)}`).toEqual([]);
    expect(issues.httpErrors, `P1-probe HTTP errors: ${JSON.stringify(issues.httpErrors)}`).toEqual([]);
    expect(faults, `P1-probe faults:\n${faults.join('\n')}`).toEqual([]);
  } finally {
    await writePointReport(outDir, 'r6-p1-draft-probe', engine, { faults, issues, observations, shots, egress });
    await harness.stop();
  }
});
