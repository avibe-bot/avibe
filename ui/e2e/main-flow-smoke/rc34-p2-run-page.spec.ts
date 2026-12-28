/**
 * rc34 Row 7 — Point 2: The Run Page (/harness?tab=runs&run=<id>).
 *
 * Verifies desktop (1280x800) & phone (390x844), in both English and Chinese:
 *   (a) Run that spoke a word in its chat -> Result = "In its chat" / 「在对话里」 (NEW on rc34);
 *       tapping it opens that chat AT that message (?msg=<id>).
 *   (b) Run that said nothing -> Result = "It said nothing" / 「没有说话」 (NEW on rc34), NO link.
 *   (c) Legacy Run with result_text -> displays result_text, neither of (a)/(b).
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
  setUiLanguage,
  signInPage,
  writePointReport,
  type PageIssueLog,
} from './rc34Row7Client';

type RunSeed = {
  chat_run: string;
  said_msg_id: string;
  runs: { word: string; nothing: string; legacy: string };
};

test('Row 7 Point 2: Run page Result states (EN + ZH, desktop + phone)', async ({ browser }, testInfo) => {
  const engine = testInfo.project.name;
  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/rc34-row7-reports', engine, 'p2-run-page');
  const harness = new Rc34Row7ManagedHarness<RunSeed>();
  const info = await harness.start('general');
  const origin = info.instances.a.origin;
  const seed = info.seed_meta;

  const violations: EgressViolation[] = [];
  const issues: PageIssueLog = { consoleErrors: [], proxyDrops: [], pageErrors: [], httpErrors: [] };
  const faults: string[] = [];
  const shots: string[] = [];
  const observations: Record<string, unknown> = {};

  const checkRuns = async (page: Page, widthLabel: 'desktop' | 'phone', lang: 'en' | 'zh') => {
    const inChatLabel = lang === 'zh' ? '在对话里' : 'In its chat';
    const saidNothingLabel = lang === 'zh' ? '没有说话' : 'It said nothing';
    await setUiLanguage(page, lang, harness);

    // (a) Said a word -> "In its chat" / 「在对话里」, click opens chat at ?msg=<id>
    await gotoWithRetry(page, `${origin}/harness?tab=runs&run=${seed.runs.word}`);
    const inChatLink = page.locator('main').getByRole('link', { name: inChatLabel }).first();
    const inChatBtn = page.locator('main').getByRole('button', { name: inChatLabel }).first();
    const inChatFound = await expect
      .poll(async () => (await inChatLink.isVisible().catch(() => false)) || (await inChatBtn.isVisible().catch(() => false)), {
        timeout: 12_000,
      })
      .toBe(true)
      .then(() => true)
      .catch(() => false);
    shots.push(await saveShot(page, outDir, `${widthLabel}-${lang}-run-a-in-chat.png`));
    const inChatTarget = (await inChatLink.count()) > 0 ? inChatLink : inChatBtn;
    if (!inChatFound) {
      faults.push(`P2(a) [${widthLabel}/${lang}] [NEW on rc34]: "${inChatLabel}" not visible for run_said_word`);
    } else {
      await inChatTarget.click();
      await page.waitForURL((u) => u.pathname.includes(`/chat/${seed.chat_run}`), { timeout: 10_000 }).catch(() => {});
      const landedUrl = page.url();
      observations[`${widthLabel}-${lang}-run-a-landed`] = landedUrl;
      if (!landedUrl.includes(`/chat/${seed.chat_run}`) || !landedUrl.includes(`msg=${seed.said_msg_id}`)) {
        faults.push(`P2(a) [${widthLabel}/${lang}]: clicking "${inChatLabel}" did not land on /chat/${seed.chat_run}?msg=${seed.said_msg_id} (got ${landedUrl})`);
      } else {
        await expect(page.locator('body')).toContainText('Spoken answer from run A', { timeout: 10_000 }).catch(() => {
          faults.push(`P2(a) [${widthLabel}/${lang}]: target message text not visible after opening from Run page`);
        });
      }
      shots.push(await saveShot(page, outDir, `${widthLabel}-${lang}-run-a-opened-chat.png`));
    }

    // (b) Said nothing -> "It said nothing" / 「没有说话」, NO link
    await gotoWithRetry(page, `${origin}/harness?tab=runs&run=${seed.runs.nothing}`);
    const saidNothingFound = await expect(page.locator('main')).toContainText(saidNothingLabel, { timeout: 12_000 }).then(() => true).catch(() => false);
    shots.push(await saveShot(page, outDir, `${widthLabel}-${lang}-run-b-said-nothing.png`));
    if (!saidNothingFound) {
      faults.push(`P2(b) [${widthLabel}/${lang}] [NEW on rc34]: "${saidNothingLabel}" not visible for run_said_nothing`);
    } else {
      const linkCount = await page.locator('main').getByRole('link', { name: saidNothingLabel }).count();
      if (linkCount > 0) {
        faults.push(`P2(b) [${widthLabel}/${lang}]: "${saidNothingLabel}" must not be a link`);
      }
    }

    // (c) Legacy result_text -> shows text, neither (a) nor (b)
    await gotoWithRetry(page, `${origin}/harness?tab=runs&run=${seed.runs.legacy}`);
    const legacyFound = await expect(page.locator('main')).toContainText('Legacy summary output from run C', { timeout: 12_000 }).then(() => true).catch(() => false);
    shots.push(await saveShot(page, outDir, `${widthLabel}-${lang}-run-c-legacy.png`));
    const bodyC = await page.locator('main').innerText();
    if (!legacyFound) {
      faults.push(`P2(c) [${widthLabel}/${lang}]: legacy result_text missing on run_legacy_text`);
    }
    if (bodyC.includes(inChatLabel) || bodyC.includes(saidNothingLabel)) {
      faults.push(`P2(c) [${widthLabel}/${lang}]: legacy run unexpectedly showed "${inChatLabel}" or "${saidNothingLabel}"`);
    }
  };

  let egress: unknown = null;
  try {
    const ctxDesk = await browser.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP });
    violations.push(...(await installBrowserLoopbackGuard(ctxDesk)));
    const desk = await ctxDesk.newPage();
    attachIssueTracker(desk, issues);
    await signInPage(desk, origin);
    await checkRuns(desk, 'desktop', 'en');
    await checkRuns(desk, 'desktop', 'zh');
    await desk.close().catch(() => {});
    await ctxDesk.close().catch(() => {});

    const ctxPhone = await browser.newContext({ ignoreHTTPSErrors: true, viewport: PHONE, hasTouch: true });
    violations.push(...(await installBrowserLoopbackGuard(ctxPhone)));
    const phone = await ctxPhone.newPage();
    attachIssueTracker(phone, issues);
    await signInPage(phone, origin);
    await checkRuns(phone, 'phone', 'en');
    await checkRuns(phone, 'phone', 'zh');
    await phone.close().catch(() => {});
    await ctxPhone.close().catch(() => {});

    egress = await assertZeroLoopbackViolations(
      harness as unknown as Parameters<typeof assertZeroLoopbackViolations>[0],
      violations,
    );
    expect(issues.consoleErrors, `P2 console errors: ${JSON.stringify(issues.consoleErrors)}`).toEqual([]);
    expect(issues.pageErrors, `P2 page errors: ${JSON.stringify(issues.pageErrors)}`).toEqual([]);
    expect(issues.httpErrors, `P2 HTTP errors: ${JSON.stringify(issues.httpErrors)}`).toEqual([]);
    expect(faults, `P2 Run page faults:\n${faults.join('\n')}`).toEqual([]);
  } finally {
    await writePointReport(outDir, 'p2-run-page', engine, { faults, issues, observations, shots, egress });
    await harness.stop();
  }
});
