/**
 * rc34 Row 7 — Point 6: Files in a Chat opened and saved (rebuilt FileCard #6694 — same on rc33).
 *
 * Verifies on Chromium & WebKit at desktop (1280x800) and phone (390x844):
 *   - Chat answer with 4 real files served through /api/media/<token>:
 *     1. sample-notes.txt: name & size shown, eye (Preview) opens text in viewer ("Hello from rc34..."), Download bytes sha256 match.
 *     2. sample-photo.png: thumbnail renders via /thumb (200 OK), click opens lightbox large view, Download bytes sha256 match.
 *     3. sample-tone.wav: name & size shown, inline <audio controls> player present, Download bytes sha256 match.
 *     4. sample-bundle.zip: name & size shown, NO eye (Preview) button, Download bytes sha256 match.
 */

import { createHash } from 'node:crypto';
import { readFile } from 'node:fs/promises';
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
  Rc34Row7ManagedHarness,
  saveShot,
  signInPage,
  writePointReport,
  type PageIssueLog,
} from './rc34Row7Client';

type FileEntry = { name: string; size: number; sha256: string };
type FilesSeed = {
  files: {
    chat_id: string;
    rewritten_has_media: boolean;
    txt: FileEntry;
    png: FileEntry;
    wav: FileEntry;
    zip: FileEntry;
  };
};

test('Row 7 Point 6: Chat file cards (txt preview, png thumb+lightbox, wav audio, zip no-eye, Download sha256)', async ({
  browser,
}, testInfo) => {
  const engine = testInfo.project.name;
  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/rc34-row7-reports', engine, 'p6-chat-files');
  const harness = new Rc34Row7ManagedHarness<FilesSeed>();
  const info = await harness.start('general');
  const origin = info.instances.a.origin;
  const files = info.seed_meta.files;

  const violations: EgressViolation[] = [];
  const issues: PageIssueLog = { consoleErrors: [], proxyDrops: [], pageErrors: [], httpErrors: [] };
  const faults: string[] = [];
  const shots: string[] = [];
  const observations: Record<string, unknown> = {};

  if (!files.rewritten_has_media) {
    faults.push('P6 seed: rewrite_agent_media did not produce /api/media/ URLs');
  }

  const cardByName = (page: Page, cardName: string) =>
    page.locator('main').getByText(cardName, { exact: true }).first().locator('xpath=ancestor::span[contains(@class,"border")][1]');

  const checkCardDownload = async (page: Page, cardName: string, expectedSha: string, label: string) => {
    const card = cardByName(page, cardName);
    const dlLink = card.locator('a[aria-label="Download"], a[download]').first();
    if (!(await dlLink.isVisible({ timeout: 8_000 }).catch(() => false))) {
      faults.push(`P6 [${label}]: Download link not visible for ${cardName}`);
      return;
    }
    const href = await dlLink.getAttribute('href');
    if (!href) {
      faults.push(`P6 [${label}]: Download link missing href for ${cardName}`);
      return;
    }
    // Verify via real browser Download event when supported, plus exact bytes fetch through cookies
    let downloadedSha: string | null = null;
    try {
      const [download] = await Promise.all([
        page.waitForEvent('download', { timeout: 8_000 }),
        dlLink.click(),
      ]);
      const p = await download.path();
      if (p) {
        const bytes = await readFile(p);
        downloadedSha = createHash('sha256').update(bytes).digest('hex');
      }
    } catch {
      // Fallback: fetch the exact Download href using the page's authenticated session
      const b64 = await page.evaluate(async (url) => {
        const res = await fetch(url, { credentials: 'include' });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const buf = new Uint8Array(await res.arrayBuffer());
        let s = '';
        for (let i = 0; i < buf.length; i += 1) s += String.fromCharCode(buf[i]);
        return btoa(s);
      }, new URL(href, origin).toString());
      downloadedSha = createHash('sha256').update(Buffer.from(b64, 'base64')).digest('hex');
    }
    observations[`${label}-${cardName}-sha`] = { expected: expectedSha, actual: downloadedSha };
    if (downloadedSha !== expectedSha) {
      faults.push(`P6 [${label}]: ${cardName} sha256 mismatch (expected ${expectedSha}, got ${downloadedSha})`);
    }
  };

  const runWidth = async (widthLabel: 'desktop' | 'phone', viewport: { width: number; height: number }, hasTouch: boolean) => {
    const ctx = await browser.newContext({ ignoreHTTPSErrors: true, viewport, hasTouch, acceptDownloads: true });
    violations.push(...(await installBrowserLoopbackGuard(ctx)));
    const page = await ctx.newPage();
    attachIssueTracker(page, issues);

    const thumbResponses: Array<{ url: string; status: number }> = [];
    page.on('response', (res) => {
      if (res.url().includes('/api/media/') && res.url().includes('/thumb')) {
        thumbResponses.push({ url: res.url(), status: res.status() });
      }
    });

    try {
      await signInPage(page, origin);
      await gotoWithRetry(page, `${origin}/chat/${files.chat_id}`);
      await expect(page.locator('body')).toContainText(files.txt.name, { timeout: 15_000 });
      await expect(page.locator('body')).toContainText(files.wav.name, { timeout: 15_000 });
      await expect(page.locator('body')).toContainText(files.zip.name, { timeout: 15_000 });
      await page.waitForLoadState('networkidle', { timeout: 6_000 }).catch(() => {});
      await page.waitForTimeout(500);
      shots.push(await saveShot(page, outDir, `${widthLabel}-chat-files.png`, true));

      // Check size metadata appears on cards (bytes / B / KB)
      const mainText = await page.locator('main').innerText();
      if (!/\b\d+(\.\d+)?\s*(B|KB|MB)\b/i.test(mainText)) {
        faults.push(`P6 [${widthLabel}]: no file size string visible on file cards`);
      }

      // 1. Text file: Eye (Preview) opens text in viewer
      const txtCard = cardByName(page, files.txt.name);
      const txtEye = txtCard.locator('button[aria-label="Preview"], a[aria-label="Preview"]').first();
      if (!(await txtEye.isVisible({ timeout: 5_000 }).catch(() => false))) {
        faults.push(`P6 [${widthLabel}]: text file card missing Preview (eye) button`);
      } else {
        await txtEye.click();
        await expect(page.locator('[role="dialog"]')).toContainText('Hello from rc34 real-service file card verification!', {
          timeout: 10_000,
        }).catch(() => {
          faults.push(`P6 [${widthLabel}]: clicking eye on sample-notes.txt did not show text in viewer dialog`);
        });
        shots.push(await saveShot(page, outDir, `${widthLabel}-txt-preview.png`));
        await page.keyboard.press('Escape');
        await page.waitForTimeout(250);
      }

      // 2. Image: small thumbnail comes via /thumb (200 OK), click opens large lightbox
      observations[`${widthLabel}-thumbResponses`] = thumbResponses;
      const img = page.locator('main img[src*="/api/media/"]').first();
      if (!(await img.isVisible({ timeout: 8_000 }).catch(() => false))) {
        faults.push(`P6 [${widthLabel}]: inline image thumbnail not visible`);
      } else {
        const naturalWidth = await img.evaluate((el) => (el as HTMLImageElement).naturalWidth);
        if (naturalWidth <= 0) {
          faults.push(`P6 [${widthLabel}]: inline image did not load (naturalWidth=${naturalWidth})`);
        }
        if (!thumbResponses.some((r) => r.status === 200)) {
          faults.push(`P6 [${widthLabel}]: /thumb request did not return 200 OK (${JSON.stringify(thumbResponses)})`);
        }
        await img.click();
        const lightbox = page.locator('[role="dialog"]').first();
        await expect(lightbox).toBeVisible({ timeout: 8_000 }).catch(() => {
          faults.push(`P6 [${widthLabel}]: clicking image thumbnail did not open lightbox`);
        });
        shots.push(await saveShot(page, outDir, `${widthLabel}-image-lightbox.png`));
        await page.keyboard.press('Escape');
        await page.waitForTimeout(250);
      }

      // 3. Audio: <audio controls> player present
      const audioEl = page.locator('main audio[controls]').first();
      if (!(await audioEl.isVisible({ timeout: 5_000 }).catch(() => false))) {
        faults.push(`P6 [${widthLabel}]: inline <audio controls> player missing for sample-tone.wav`);
      }

      // 4. Zip: NO eye (Preview) button
      const zipCard = cardByName(page, files.zip.name);
      const zipEyeCount = await zipCard.locator('button[aria-label="Preview"], a[aria-label="Preview"]').count();
      if (zipEyeCount > 0) {
        faults.push(`P6 [${widthLabel}]: sample-bundle.zip unexpectedly rendered Preview (eye) button (count=${zipEyeCount})`);
      }

      // 5. Download sha256 verification (txt, wav, zip; and png via image/download)
      await checkCardDownload(page, files.txt.name, files.txt.sha256, widthLabel);
      await checkCardDownload(page, files.wav.name, files.wav.sha256, widthLabel);
      await checkCardDownload(page, files.zip.name, files.zip.sha256, widthLabel);

      // Verify PNG full bytes via its /api/media/<token> URL
      const pngSrc = await img.getAttribute('src');
      if (pngSrc) {
        const fullPngUrl = new URL(pngSrc.replace('/thumb', ''), origin).toString();
        const pngB64 = await page.evaluate(async (url) => {
          const res = await fetch(url, { credentials: 'include' });
          if (!res.ok) throw new Error(`HTTP ${res.status}`);
          const buf = new Uint8Array(await res.arrayBuffer());
          let s = '';
          for (let i = 0; i < buf.length; i += 1) s += String.fromCharCode(buf[i]);
          return btoa(s);
        }, fullPngUrl);
        const pngSha = createHash('sha256').update(Buffer.from(pngB64, 'base64')).digest('hex');
        observations[`${widthLabel}-png-sha`] = { expected: files.png.sha256, actual: pngSha };
        if (pngSha !== files.png.sha256) {
          faults.push(`P6 [${widthLabel}]: sample-photo.png sha256 mismatch (expected ${files.png.sha256}, got ${pngSha})`);
        }
      }
    } finally {
      await page.close().catch(() => {});
      await ctx.close().catch(() => {});
    }
  };

  let egress: unknown = null;
  try {
    await runWidth('desktop', DESKTOP, false);
    await runWidth('phone', PHONE, true);
    egress = await assertZeroLoopbackViolations(
      harness as unknown as Parameters<typeof assertZeroLoopbackViolations>[0],
      violations,
    );
    expect(issues.consoleErrors, `P6 console errors: ${JSON.stringify(issues.consoleErrors)}`).toEqual([]);
    expect(issues.pageErrors, `P6 page errors: ${JSON.stringify(issues.pageErrors)}`).toEqual([]);
    expect(issues.httpErrors, `P6 HTTP errors: ${JSON.stringify(issues.httpErrors)}`).toEqual([]);
    expect(faults, `P6 Chat files faults:\n${faults.join('\n')}`).toEqual([]);
  } finally {
    await writePointReport(outDir, 'p6-chat-files', engine, { faults, issues, observations, shots, egress });
    await harness.stop();
  }
});
