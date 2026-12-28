/**
 * rc34 Row 7 — Point 5: The `#` List in the Composer (#6732 — NEW: TopicFace icons on rows).
 *
 * Verifies on Chromium & WebKit at desktop (1280x800) and phone (390x844):
 *   - Type `#ZZ` in the composer -> mention picker opens with:
 *     (a) partner topic ("ZZ Alpha Partner Topic") showing the partner's TopicFace/BotAvatar (NEW on rc34),
 *     (b) ordinary chat ("ZZ Alpha Ordinary Chat") showing its backend's TopicFace icon (NEW on rc34),
 *     (c) long title ("ZZ Alpha Extremely Long...") truncated cleanly with zero horizontal overflow at 390px.
 *   - Select one with Enter and another with click/tap -> chips inserted -> send ->
 *     sent message renders clickable mention link that navigates to the mentioned chat!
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
  Rc34Row7ManagedHarness,
  saveShot,
  signInPage,
  writePointReport,
  type PageIssueLog,
} from './rc34Row7Client';

type MentionSeed = {
  mentions: {
    composer_chat: string;
    partner_topic: string;
    ordinary_chat: string;
    long_chat: string;
    long_title: string;
  };
};

test('Row 7 Point 5: # mention list faces, 390px truncation, Enter & tap selection, clickable sent mention', async ({
  browser,
}, testInfo) => {
  const engine = testInfo.project.name;
  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/rc34-row7-reports', engine, 'p5-hash-mentions');
  const harness = new Rc34Row7ManagedHarness<MentionSeed>();
  const info = await harness.start('general');
  const origin = info.instances.a.origin;
  const seed = info.seed_meta.mentions;

  const violations: EgressViolation[] = [];
  const issues: PageIssueLog = { consoleErrors: [], proxyDrops: [], pageErrors: [], httpErrors: [] };
  const faults: string[] = [];
  const shots: string[] = [];
  const observations: Record<string, unknown> = {};

  const inspectPickerRows = async (page: Page) =>
    await page.evaluate(() => {
      const picker = document.querySelector('[data-mention-picker]') as HTMLElement | null;
      if (!picker) return { found: false, pickerRect: null, items: [], vw: window.innerWidth };
      const pr = picker.getBoundingClientRect();
      const items = Array.from(picker.querySelectorAll('[role="menuitem"]')).map((item) => {
        const ir = item.getBoundingClientRect();
        // Check for TopicFace / BotAvatar / SVG / img inside the item (not a plain `#` text glyph)
        const hasSvgOrImg = Boolean(item.querySelector('svg, img, [data-bot-avatar], [data-topic-face]'));
        const text = (item.textContent ?? '').trim();
        const truncatedEl = Array.from(item.querySelectorAll('*')).find((el) => {
          const s = window.getComputedStyle(el);
          return s.textOverflow === 'ellipsis' && s.overflow === 'hidden';
        });
        return {
          text,
          hasSvgOrImg,
          hasEllipsisStyle: Boolean(truncatedEl),
          rightEdge: Math.round(ir.right),
          overflowsPicker: ir.right > pr.right + 2,
          overflowsViewport: ir.right > window.innerWidth + 2,
        };
      });
      return {
        found: true,
        vw: window.innerWidth,
        pickerRect: { left: Math.round(pr.left), right: Math.round(pr.right), width: Math.round(pr.width) },
        pickerOverflowsViewport: pr.right > window.innerWidth + 2,
        items,
      };
    });

  const runWidth = async (widthLabel: 'desktop' | 'phone', viewport: { width: number; height: number }, hasTouch: boolean) => {
    const ctx = await browser.newContext({ ignoreHTTPSErrors: true, viewport, hasTouch });
    violations.push(...(await installBrowserLoopbackGuard(ctx)));
    const page = await ctx.newPage();
    attachIssueTracker(page, issues);

    try {
      await signInPage(page, origin);
      await gotoWithRetry(page, `${origin}/chat/${seed.composer_chat}`);
      await expect(page.locator('body')).toContainText('Ready for hash mentions', { timeout: 15_000 });

      const editor = page.locator('[contenteditable="true"]').first();
      await expect(editor).toBeVisible({ timeout: 15_000 });
      await editor.click();
      await page.keyboard.type('#ZZ', { delay: 40 });

      const picker = page.locator('[data-mention-picker]');
      await expect(picker).toBeVisible({ timeout: 10_000 });
      await expect(picker.locator('[role="menuitem"]')).toHaveCount(3, { timeout: 10_000 }).catch(() => {});
      await page.waitForTimeout(300);
      shots.push(await saveShot(page, outDir, `${widthLabel}-hash-picker.png`));

      const snap = await inspectPickerRows(page);
      observations[`${widthLabel}-picker`] = snap;
      if (!snap.found || snap.items.length < 3) {
        faults.push(`P5 [${widthLabel}]: expected 3 #ZZ rows in mention picker, got ${JSON.stringify(snap)}`);
      } else {
        const partnerItem = snap.items.find((i) => i.text.includes('ZZ Alpha Partner Topic'));
        const ordinaryItem = snap.items.find((i) => i.text.includes('ZZ Alpha Ordinary Chat'));
        const longItem = snap.items.find((i) => i.text.includes('ZZ Alpha Extremely Long'));
        if (!partnerItem || !ordinaryItem || !longItem) {
          faults.push(`P5 [${widthLabel}]: missing expected rows in picker: ${JSON.stringify(snap.items)}`);
        } else {
          // NEW on rc34 (#6732): TopicFace / BotAvatar icons drawn on both partner topic & ordinary chat rows
          if (!partnerItem.hasSvgOrImg) {
            faults.push(`P5 [${widthLabel}] [NEW on rc34]: partner topic row missing TopicFace/avatar (${JSON.stringify(partnerItem)})`);
          }
          if (!ordinaryItem.hasSvgOrImg) {
            faults.push(`P5 [${widthLabel}] [NEW on rc34]: ordinary chat row missing backend TopicFace (${JSON.stringify(ordinaryItem)})`);
          }
          if (widthLabel === 'phone' && (snap.pickerOverflowsViewport || longItem.overflowsViewport || longItem.overflowsPicker)) {
            faults.push(`P5 [phone]: long title overflows 390px screen or picker (${JSON.stringify({ picker: snap.pickerRect, longItem })})`);
          }
        }
      }

      // 1. Select first item via Enter
      await page.keyboard.press('Enter');
      await expect(picker).toBeHidden({ timeout: 5_000 }).catch(() => {});
      await page.keyboard.type(' and ');

      // 2. Open picker again with #ZZ and select the Ordinary Chat row via click/tap
      await page.keyboard.type('#ZZ', { delay: 40 });
      await expect(picker).toBeVisible({ timeout: 10_000 });
      const ordMenuItem = picker.locator('[role="menuitem"]').filter({ hasText: 'ZZ Alpha Ordinary Chat' }).first();
      await expect(ordMenuItem).toBeVisible({ timeout: 5_000 });
      await ordMenuItem.click();
      await expect(picker).toBeHidden({ timeout: 5_000 }).catch(() => {});
      shots.push(await saveShot(page, outDir, `${widthLabel}-chips-in-composer.png`));

      // Send the message (only on desktop so we don't collide duplicate runs; or send on both!)
      const sendBtn = page.locator('button[type="submit"], button[aria-label*="Send" i]').last();
      await sendBtn.click();

      // Verify sent message shows clickable mention link for ZZ Alpha Ordinary Chat -> clicking opens that chat!
      const sentMentionLink = page.locator('main a').filter({ hasText: /ZZ Alpha Ordinary Chat/ }).first();
      await expect(sentMentionLink).toBeVisible({ timeout: 15_000 });
      shots.push(await saveShot(page, outDir, `${widthLabel}-sent-mention-link.png`));

      await sentMentionLink.click();
      await page.waitForURL((u) => u.pathname.includes(`/chat/${seed.ordinary_chat}`), { timeout: 10_000 }).catch(() => {});
      observations[`${widthLabel}-clicked-mention-url`] = page.url();
      if (!page.url().includes(`/chat/${seed.ordinary_chat}`)) {
        faults.push(`P5 [${widthLabel}]: clicking sent mention did not open /chat/${seed.ordinary_chat} (got ${page.url()})`);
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
    expect(issues.consoleErrors, `P5 console errors: ${JSON.stringify(issues.consoleErrors)}`).toEqual([]);
    expect(issues.pageErrors, `P5 page errors: ${JSON.stringify(issues.pageErrors)}`).toEqual([]);
    expect(issues.httpErrors, `P5 HTTP errors: ${JSON.stringify(issues.httpErrors)}`).toEqual([]);
    expect(faults, `P5 # mentions faults:\n${faults.join('\n')}`).toEqual([]);
  } finally {
    await writePointReport(outDir, 'p5-hash-mentions', engine, { faults, issues, observations, shots, egress });
    await harness.stop();
  }
});
