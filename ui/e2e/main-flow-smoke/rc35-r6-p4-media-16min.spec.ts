/**
 * rc35 Row 6 — Point 4: A picture and a file in an answer, AND after 16 minutes (no picture traffic between):
 *   T=0:
 *     - Picture (4000x3000) shows small and opens large lightbox (desktop 1280 & phone 390).
 *     - File card (r6-notes.txt) shows name + size, eye viewer opens, Download matches exact sha256.
 *     - (b) Partner (`main`) reads a 4000x3000 picture sent by the user -> loopback Row6AnthropicStandin
 *       records the downscaled image block (media_type, b64_len, sha256, 0 omitted notes).
 *   WAIT 16 MINUTES (965s > 900s DOWNSCALE_CACHE_IDLE_TTL_SECONDS in core/agent_core/ai/image_limits.py:43)
 *   with ZERO picture traffic in between!
 *   T=16m:
 *     - (a) Page NOT reloaded: picture opens large again; reload -> opens large again (desktop & phone).
 *     - (b) Partner looks at the same 4000x3000 picture again -> compare what standin received at T=0 vs T=16m:
 *       an image BOTH times, same media_type and b64_len (and sha256), NO "omitted" note!
 */

import { createHash } from 'node:crypto';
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

type Media16Seed = {
  media_chat_id: string;
  partner_chat_id: string;
  partner_live_ready?: boolean;
  huge_png_path: string;
  huge_png_size: number;
  notes_name: string;
  notes_sha256: string;
};

type StandinReq = {
  seq: number;
  ts: number;
  is_tool_result: boolean;
  last_user_text: string;
  images: Array<{ media_type: string; b64_len: number; sha256: string }>;
  omitted_notes: string[];
};

async function openAndVerifyLightbox(page: Page, label: string, faults: string[]): Promise<void> {
  const thumb = page.locator('img[src*="/api/media/"]').first();
  await expect(thumb).toBeVisible({ timeout: 15_000 });
  const loaded = await expect
    .poll(() => thumb.evaluate((el) => (el as HTMLImageElement).complete && (el as HTMLImageElement).naturalWidth > 0), { timeout: 15_000 })
    .toBe(true)
    .then(() => true)
    .catch(() => false);
  if (!loaded) faults.push(`R6 P4 [${label}]: thumbnail image not loaded`);
  await thumb.click();
  const dialog = page.locator('[role="dialog"]').last();
  if (!(await waitVisible(dialog, 10_000))) {
    faults.push(`R6 P4 [${label}]: clicking picture did not open large lightbox dialog`);
    return;
  }
  const bigImg = dialog.locator('img').first();
  await expect(bigImg).toBeVisible({ timeout: 12_000 });
  const bigOk = await expect
    .poll(() => bigImg.evaluate((el) => (el as HTMLImageElement).complete && (el as HTMLImageElement).naturalWidth > 0), { timeout: 15_000 })
    .toBe(true)
    .then(() => true)
    .catch(() => false);
  if (!bigOk) faults.push(`R6 P4 [${label}]: lightbox large image did not finish loading`);
}

async function closeLightbox(page: Page): Promise<void> {
  await page.keyboard.press('Escape');
  await page.waitForTimeout(300);
  if (await page.locator('[role="dialog"]').count()) {
    const closeBtn = page.locator('[role="dialog"] button[aria-label*="Close" i], [role="dialog"] button:has(svg.lucide-x)').first();
    if (await waitVisible(closeBtn, 2_000)) await closeBtn.click();
  }
  await expect(page.locator('[role="dialog"]')).toHaveCount(0, { timeout: 6_000 }).catch(() => {});
}

test('Row 6 Point 4: Picture & file at T=0, then after 16 minutes (a) browser lightbox w/ and w/o reload & (b) 4000x3000 partner image parity', async ({
  browser,
}, testInfo) => {
  test.setTimeout(1_380_000); // 23 min (16 min real idle wait + T=0 + T=16m checks)
  const engine = testInfo.project.name;
  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/rc35-row6-reports', engine, 'r6-p4-media-16min');
  const harness = new Rc35Row6ManagedHarness<Media16Seed>();
  const info = await harness.start('r6_media16');
  const origin = info.instances.a.origin;
  const seed = info.seed_meta;

  const violations: EgressViolation[] = [];
  const issues: PageIssueLog = { consoleErrors: [], proxyDrops: [], pageErrors: [], httpErrors: [], retries: 0 };
  const faults: string[] = [];
  const shots: string[] = [];
  const observations: Record<string, unknown> = { huge_png_size: seed.huge_png_size };
  let egress: unknown = null;

  try {
    // Open desktop & phone views of the seeded picture + file chat (kept open during 16m wait!)
    const ctxDesk = await browser.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP });
    violations.push(...(await installBrowserLoopbackGuard(ctxDesk)));
    const desk = await ctxDesk.newPage();
    attachIssueTracker(desk, issues);
    await signInPage(desk, origin);
    await gotoWithRetry(desk, `${origin}/chat/${seed.media_chat_id}`, 25_000, issues);
    await expect(desk.locator('body')).toContainText(seed.notes_name, { timeout: 15_000 });
    shots.push(await saveShot(desk, outDir, 'desktop-t0-chat.png'));

    // T=0 desktop: picture opens large, file card eye + Download sha256
    await openAndVerifyLightbox(desk, 'desktop-t0', faults);
    shots.push(await saveShot(desk, outDir, 'desktop-t0-lightbox.png'));
    await closeLightbox(desk);

    const fileCard = desk.locator('span.rounded-\\[10px\\], div.rounded-\\[10px\\]').filter({ hasText: seed.notes_name }).first();
    await expect(fileCard).toBeVisible({ timeout: 10_000 });
    const cardText = await fileCard.innerText();
    if (!/\d+\s*B|\d+(\.\d+)?\s*KB/i.test(cardText)) {
      faults.push(`R6 P4 [desktop-t0]: file card missing size (text=${JSON.stringify(cardText)})`);
    }
    const eyeBtn = fileCard.locator('button[aria-label*="Preview" i], button[title*="Preview" i], button:has(svg.lucide-eye)').first();
    await expect(eyeBtn).toBeVisible({ timeout: 8_000 });
    await eyeBtn.click();
    await expect(desk.locator('[role="dialog"]').last()).toContainText('sha256 download parity check', { timeout: 10_000 });
    await closeLightbox(desk);

    const dlLink = fileCard.locator('a[href*="/api/media/"]').first();
    await expect(dlLink).toBeVisible({ timeout: 8_000 });
    const dlHref = await dlLink.getAttribute('href');
    if (dlHref) {
      const dlData = await desk.evaluate(async (href) => {
        const r = await fetch(href, { credentials: 'include' });
        const buf = new Uint8Array(await r.arrayBuffer());
        return { status: r.status, bytes: Array.from(buf) };
      }, dlHref);
      const gotSha = createHash('sha256').update(Buffer.from(dlData.bytes)).digest('hex');
      observations['t0-download-sha256'] = { expected: seed.notes_sha256, got: gotSha, status: dlData.status };
      if (dlData.status !== 200 || gotSha !== seed.notes_sha256) {
        faults.push(`R6 P4 [desktop-t0]: Download sha256 mismatch (status=${dlData.status}, got=${gotSha}, expected=${seed.notes_sha256})`);
      }
    }

    // T=0 phone 390x844 (kept open during 16m wait too!)
    const ctxPhone = await browser.newContext({ ignoreHTTPSErrors: true, viewport: PHONE, hasTouch: true });
    violations.push(...(await installBrowserLoopbackGuard(ctxPhone)));
    const phone = await ctxPhone.newPage();
    attachIssueTracker(phone, issues);
    await signInPage(phone, origin);
    await gotoWithRetry(phone, `${origin}/chat/${seed.media_chat_id}`, 25_000, issues);
    await expect(phone.locator('body')).toContainText(seed.notes_name, { timeout: 15_000 });
    shots.push(await saveShot(phone, outDir, 'phone-t0-chat.png'));
    await openAndVerifyLightbox(phone, 'phone-t0', faults);
    await closeLightbox(phone);

    // T=0 (b): Partner reads the 4000x3000 picture sent by the user in ses_main!
    const partnerPage = await ctxDesk.newPage();
    attachIssueTracker(partnerPage, issues);
    let turn1Image: { media_type: string; b64_len: number; sha256: string } | null = null;
    if (seed.partner_live_ready) {
      await gotoWithRetry(partnerPage, `${origin}/chat/${seed.partner_chat_id}`, 25_000, issues);
      await expect(partnerPage.locator('[contenteditable="true"]').first()).toBeVisible({ timeout: 15_000 });
      const uploadDone = partnerPage
        .waitForResponse((r) => r.request().method() === 'POST' && r.url().includes('/media'), { timeout: 20_000 })
        .catch(() => null);
      await partnerPage.locator('input[type="file"]').first().setInputFiles(seed.huge_png_path);
      await uploadDone;
      await expect(partnerPage.locator('[data-composer-root] img').first()).toBeVisible({ timeout: 20_000 });
      await partnerPage.waitForTimeout(400);
      const ed = partnerPage.locator('[contenteditable="true"]').first();
      await ed.click();
      const t1Token = `R6_IMG_T0_${engine}`;
      await partnerPage.keyboard.type(`Read this 4000x3000 image ${t1Token}`, { delay: 10 });
      await partnerPage.locator('[data-composer-root] button[type="submit"], [data-composer-root] button[aria-label*="Send" i], [data-composer-root] button[aria-label*="发送"]').last().click();
      await expect(partnerPage.locator('body')).toContainText(`PARTNER_REPLY::${t1Token}`, { timeout: 40_000 });

      const reqsT0 = await harness.controlGet<{ requests: StandinReq[] }>('/__control/standin-requests');
      const withImg0 = reqsT0.requests.filter((r) => r.images.length > 0);
      observations['t0-standin-image-requests'] = withImg0;
      if (withImg0.length === 0) {
        faults.push('R6 P4(b) [T=0]: standin did not receive any image block for the 4000x3000 picture');
      } else {
        turn1Image = withImg0[withImg0.length - 1].images[0];
        if (withImg0[withImg0.length - 1].omitted_notes.length > 0) {
          faults.push(`R6 P4(b) [T=0]: standin saw omitted note: ${JSON.stringify(withImg0[withImg0.length - 1].omitted_notes)}`);
        }
      }
    } else {
      observations['p4b-status'] = 'NOT TRIED (partner_live_ready=false)';
    }

    // WAIT 16 MINUTES (965s > 900s cache TTL) with ZERO picture traffic in between!
    const waitTotalSec = 965;
    console.log(`[R6 P4 ${engine}] Starting real ${waitTotalSec}s (16m05s) idle wait with zero picture traffic...`);
    const waitStart = Date.now();
    for (let elapsed = 0; elapsed < waitTotalSec; elapsed += 120) {
      const stepSec = Math.min(120, waitTotalSec - elapsed);
      await new Promise((r) => setTimeout(r, stepSec * 1_000));
      console.log(`[R6 P4 ${engine}] idle wait elapsed=${Math.round((Date.now() - waitStart) / 1000)}s / ${waitTotalSec}s`);
    }
    observations['idle-wait-actual-seconds'] = Math.round((Date.now() - waitStart) / 1000);

    // T=16m (a): Page NOT reloaded -> picture opens large again; THEN reload -> opens large again! (desktop & phone)
    await openAndVerifyLightbox(desk, 'desktop-t16m-no-reload', faults);
    shots.push(await saveShot(desk, outDir, 'desktop-t16m-lightbox-no-reload.png'));
    await closeLightbox(desk);

    await reloadWithRetry(desk, 25_000, issues);
    await openAndVerifyLightbox(desk, 'desktop-t16m-after-reload', faults);
    shots.push(await saveShot(desk, outDir, 'desktop-t16m-lightbox-after-reload.png'));
    await closeLightbox(desk);

    await openAndVerifyLightbox(phone, 'phone-t16m-no-reload', faults);
    shots.push(await saveShot(phone, outDir, 'phone-t16m-lightbox-no-reload.png'));
    await closeLightbox(phone);

    await reloadWithRetry(phone, 25_000, issues);
    await openAndVerifyLightbox(phone, 'phone-t16m-after-reload', faults);
    await closeLightbox(phone);

    // T=16m (b): Partner looks at the SAME 4000x3000 picture again -> compare standin's received image block!
    if (seed.partner_live_ready && turn1Image) {
      const beforeSeq = (await harness.controlGet<{ requests: StandinReq[] }>('/__control/standin-requests')).requests.length;
      const ed2 = partnerPage.locator('[contenteditable="true"]').first();
      await ed2.click();
      const t2Token = `R6_IMG_T16M_${engine}`;
      await partnerPage.keyboard.type(`Look at the same 4000x3000 picture again ${t2Token}`, { delay: 10 });
      await partnerPage.locator('[data-composer-root] button[type="submit"], [data-composer-root] button[aria-label*="Send" i], [data-composer-root] button[aria-label*="发送"]').last().click();
      await expect(partnerPage.locator('body')).toContainText(`PARTNER_REPLY::${t2Token}`, { timeout: 40_000 });

      const reqsT16 = await harness.controlGet<{ requests: StandinReq[] }>('/__control/standin-requests');
      const newReqs = reqsT16.requests.slice(beforeSeq);
      const withImg16 = newReqs.filter((r) => r.images.length > 0);
      observations['t16m-standin-image-requests'] = withImg16;
      if (withImg16.length === 0) {
        faults.push('R6 P4(b) [T=16m]: standin did NOT receive an image block after 16m cache expiry!');
      } else {
        const turn2Image = withImg16[withImg16.length - 1].images[0];
        observations['p4b-comparison'] = { before: turn1Image, after: turn2Image };
        if (withImg16[withImg16.length - 1].omitted_notes.length > 0) {
          faults.push(`R6 P4(b) [T=16m]: standin saw omitted note after 16m: ${JSON.stringify(withImg16[withImg16.length - 1].omitted_notes)}`);
        }
        if (turn1Image.media_type !== turn2Image.media_type || turn1Image.b64_len !== turn2Image.b64_len || turn1Image.sha256 !== turn2Image.sha256) {
          faults.push(`R6 P4(b) [T=16m]: image changed after 16m expiry: before=${JSON.stringify(turn1Image)} after=${JSON.stringify(turn2Image)}`);
        }
      }
    }

    await partnerPage.close().catch(() => {});
    await desk.close().catch(() => {});
    await ctxDesk.close().catch(() => {});
    await phone.close().catch(() => {});
    await ctxPhone.close().catch(() => {});

    egress = await assertZeroLoopbackViolations(
      harness as unknown as Parameters<typeof assertZeroLoopbackViolations>[0],
      violations,
    );
    expect(issues.consoleErrors, `R6 P4 console errors: ${JSON.stringify(issues.consoleErrors)}`).toEqual([]);
    expect(issues.pageErrors, `R6 P4 page errors: ${JSON.stringify(issues.pageErrors)}`).toEqual([]);
    expect(issues.httpErrors, `R6 P4 HTTP errors: ${JSON.stringify(issues.httpErrors)}`).toEqual([]);
    expect(faults, `R6 P4 Media 16m faults:\n${faults.join('\n')}`).toEqual([]);
  } finally {
    await writePointReport(outDir, 'r6-p4-media-16min', engine, { faults, issues, observations, shots, egress });
    await harness.stop();
  }
});
