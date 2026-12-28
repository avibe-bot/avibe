/**
 * rc35 Row 6 — Point 3: 通讯录 (letters off):
 *   - Partner list without Mail/Letters/Friends/Quiet or 我的实例 / "My instances" (#6746)
 *   - Partner topics on Vibey's card (#6761): order, Load more with none twice, 500 -> Retry
 *   - #6761 Race: leave Vibey's card while page 2 (Load more) is in flight and open Helper -> ZERO rows of Vibey there!
 *   - NEW (#6659): 新话题 / New topic on a card leads straight into /chat/<id> with that partner, no page between; Back lands on the card!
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
  saveShot,
  setUiLanguage,
  signInPage,
  waitVisible,
  writePointReport,
  type PageIssueLog,
} from './rc34Row7Client';
import { Rc35Row6ManagedHarness } from './rc35Row6Client';

type ContactsSeed = {
  helper_handle: string;
  helper_name: string;
  topics_oldest_to_newest: Array<{ id: string; title: string; unread: number }>;
  ended_topic: { id: string; title: string };
};

test('Row 6 Point 3: Contacts letters off, partner topics #6761 in-flight race, no My instances #6746, NEW New topic -> /chat/<id> + Back', async ({
  browser,
}, testInfo) => {
  const engine = testInfo.project.name;
  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/rc35-row6-reports', engine, 'r6-p3-contacts');
  const harness = new Rc35Row6ManagedHarness<ContactsSeed>();
  const info = await harness.start('r6_contacts');
  const origin = info.instances.a.origin;
  const seed = info.seed_meta;
  const [t1, t2, t3, t4, t5] = seed.topics_oldest_to_newest;

  const violations: EgressViolation[] = [];
  const issues: PageIssueLog = { consoleErrors: [], proxyDrops: [], pageErrors: [], httpErrors: [], retries: 0 };
  const faults: string[] = [];
  const shots: string[] = [];
  const observations: Record<string, unknown> = {};

  const checkSurface = async (page: Page, widthLabel: 'desktop' | 'phone', lang: 'en' | 'zh') => {
    await setUiLanguage(page, lang, harness as unknown as Parameters<typeof setUiLanguage>[2]);
    await gotoWithRetry(page, `${origin}/contacts`, 25_000, issues);
    await expect(page.locator('main')).toContainText(seed.helper_name, { timeout: 15_000 });

    const forbidden =
      lang === 'zh'
        ? ['收件箱', '写信', '信件', '好友', '添加好友', '邮址', '好友请求', '勿扰', '我的实例']
        : ['Mail', 'Letters', 'Friends', 'Add friend', 'Mail address', 'Requests', 'Quiet', 'My instances'];
    const mainText = await page.locator('main').innerText();
    for (const word of forbidden) {
      if (new RegExp(lang === 'zh' ? word : `\\b${word}\\b`, 'i').test(mainText)) {
        faults.push(`R6 P3 [${widthLabel}/${lang}]: forbidden word "${word}" visible on /contacts`);
      }
    }

    // Open Vibey card -> check page 1 [t5, t4(unread=1), t3], Load more -> [t5..t1] no duplicates
    await page.locator('main').getByText(lang === 'zh' ? '歪比' : 'Vibey').first().click();
    const sec = page.locator('[data-partner-topics]');
    await expect(sec).toBeVisible({ timeout: 12_000 });
    const p1Hrefs = await sec.locator('a[href*="/chat/"]').evaluateAll((els) =>
      els.map((el) => (el.getAttribute('href') ?? '').replace(/^.*\/chat\//, '').split('?')[0]),
    );
    if (JSON.stringify(p1Hrefs) !== JSON.stringify([t5.id, t4.id, t3.id])) {
      faults.push(`R6 P3 [${widthLabel}/${lang}]: page 1 expected [${t5.id},${t4.id},${t3.id}], got ${JSON.stringify(p1Hrefs)}`);
    }
    const moreBtn = sec.getByRole('button', { name: lang === 'zh' ? /加载更多|更多/ : /Load more/i }).first();
    await expect(moreBtn).toBeVisible({ timeout: 8_000 });
    await moreBtn.click();
    await expect(sec.locator('a[href*="/chat/"]')).toHaveCount(5, { timeout: 10_000 });
    const allIds = await sec.locator('a[href*="/chat/"]').evaluateAll((els) =>
      els.map((el) => (el.getAttribute('href') ?? '').replace(/^.*\/chat\//, '').split('?')[0]),
    );
    if (JSON.stringify(allIds) !== JSON.stringify([t5.id, t4.id, t3.id, t2.id, t1.id])) {
      faults.push(`R6 P3 [${widthLabel}/${lang}]: after Load more expected 5 unique rows, got ${JSON.stringify(allIds)}`);
    }
    shots.push(await saveShot(page, outDir, `${widthLabel}-${lang}-vibey-card.png`));

    if (widthLabel === 'desktop' && lang === 'zh') {
      // #6761 Race: leave Vibey card while page 2 Load more is in flight -> switch to Helper No Topics -> ZERO Vibey rows there!
      let releaseSecondPage: (() => void) | null = null;
      const secondPageHeld = new Promise<void>((resolve) => {
        releaseSecondPage = resolve;
      });
      let interceptedCursor = false;
      await page.route('**/api/topic-list/page**', async (route) => {
        const url = route.request().url();
        if (url.includes('partner=main') && url.includes('cursor=') && !interceptedCursor) {
          interceptedCursor = true;
          await secondPageHeld;
        }
        await route.continue();
      });
      await gotoWithRetry(page, `${origin}/contacts`, 25_000, issues);
      await page.locator('main').getByText('歪比').first().click();
      await expect(sec).toBeVisible({ timeout: 12_000 });
      const loadMoreZh = sec.getByRole('button', { name: /加载更多|更多/ }).first();
      await expect(loadMoreZh).toBeVisible({ timeout: 8_000 });
      await loadMoreZh.click();
      // Immediately leave Vibey and open Helper No Topics while page 2 is still in flight
      await page.locator('main').getByText(seed.helper_name).first().click();
      await page.waitForTimeout(250);
      releaseSecondPage?.();
      await page.waitForTimeout(900);
      const leakedCount = await page.locator('[data-partner-topics]').count();
      const leakedText = await page.locator('main').innerText();
      observations['race-intercepted-cursor'] = interceptedCursor;
      observations['race-helper-partner-topics-count'] = leakedCount;
      if (!interceptedCursor) {
        faults.push('R6 P3 [race]: did not intercept page-2 cursor GET for #6761 race test');
      }
      if (leakedCount > 0 || leakedText.includes('Partner Topic 01') || leakedText.includes('Partner Topic 05')) {
        faults.push(`R6 P3 [race/#6761]: Vibey topics leaked onto Helper card after in-flight Load more (count=${leakedCount})`);
      }
      await page.unroute('**/api/topic-list/page**').catch(() => {});

      // 500 then Retry on Vibey card
      let failOnce = true;
      await page.route('**/api/topic-list/page**', (route) => {
        if (failOnce && route.request().url().includes('partner=main')) {
          failOnce = false;
          return route.fulfill({
            status: 500,
            contentType: 'application/json',
            body: JSON.stringify({ ok: false, error: 'Injected smoke 500' }),
          });
        }
        return route.continue();
      });
      await gotoWithRetry(page, `${origin}/contacts`, 25_000, issues);
      await page.locator('main').getByText('歪比').first().click();
      const retryBtn = sec.getByRole('button', { name: /重试|Retry/i }).first();
      await expect(retryBtn).toBeVisible({ timeout: 10_000 });
      await retryBtn.click();
      await expect(sec.locator('a[href*="/chat/"]').first()).toBeVisible({ timeout: 12_000 });
      issues.httpErrors = issues.httpErrors.filter((e) => !(e.status === 500 && e.url.includes('/api/topic-list/page')));
      issues.consoleErrors = issues.consoleErrors.filter((c) => !c.includes('status of 500') && !c.includes('/api/topic-list/page'));
    }

    // NEW (#6659): 新话题 / New topic on Helper's card leads straight into /chat/<id> with that partner, no page between; Back lands on the card!
    await gotoWithRetry(page, `${origin}/contacts/${seed.helper_handle}`, 25_000, issues);
    await expect(page.locator('main')).toContainText(seed.helper_name, { timeout: 12_000 });
    const newTopicBtn = page.locator('main').getByRole('link', { name: lang === 'zh' ? '新话题' : 'New topic' }).first();
    const newTopicFallback = page.locator('main').getByRole('button', { name: lang === 'zh' ? '新话题' : 'New topic' }).first();
    const targetBtn = (await newTopicBtn.count()) > 0 ? newTopicBtn : newTopicFallback;
    await expect(targetBtn).toBeVisible({ timeout: 10_000 });
    await targetBtn.click();

    // Wait specifically for /chat/<id> (NOT /topics/new!) — MUST fail on rc34 where NewTopicPage stays at /topics/new!
    let landedChat = true;
    try {
      await page.waitForURL((u) => u.pathname.startsWith('/chat/') && !u.pathname.includes('__new_'), { timeout: 10_000 });
    } catch {
      landedChat = false;
    }
    const afterUrl = page.url();
    observations[`${widthLabel}-${lang}-new-topic-url`] = afterUrl;
    if (!landedChat || !new URL(afterUrl).pathname.startsWith('/chat/')) {
      faults.push(`R6 P3 [${widthLabel}/${lang}] [NEW #6659]: New topic did not land straight on /chat/<id> (url=${afterUrl})`);
    }
    if (!(await waitVisible(page.locator('[contenteditable="true"]').first(), 8_000))) {
      faults.push(`R6 P3 [${widthLabel}/${lang}] [NEW #6659]: chat composer not ready after New topic (${afterUrl})`);
    }
    shots.push(await saveShot(page, outDir, `${widthLabel}-${lang}-new-topic-chat.png`));

    // Back lands directly on Helper's partner card (no intermediate /topics/new!)
    await page.goBack({ timeout: 10_000 });
    await page.waitForURL((u) => u.pathname.startsWith('/contacts'), { timeout: 10_000 }).catch(() => {});
    const backUrl = page.url();
    observations[`${widthLabel}-${lang}-after-back-url`] = backUrl;
    if (!new URL(backUrl).pathname.startsWith('/contacts')) {
      faults.push(`R6 P3 [${widthLabel}/${lang}] [NEW #6659]: Back from new topic chat did not land on /contacts card (url=${backUrl})`);
    }
    await expect(page.locator('main')).toContainText(seed.helper_name, { timeout: 10_000 }).catch(() => {
      faults.push(`R6 P3 [${widthLabel}/${lang}]: partner card content missing after Back`);
    });
  };

  let egress: unknown = null;
  try {
    const ctxDesk = await browser.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP });
    violations.push(...(await installBrowserLoopbackGuard(ctxDesk)));
    const desk = await ctxDesk.newPage();
    attachIssueTracker(desk, issues);
    await signInPage(desk, origin);
    await checkSurface(desk, 'desktop', 'zh');
    await checkSurface(desk, 'desktop', 'en');
    await desk.close().catch(() => {});
    await ctxDesk.close().catch(() => {});

    const ctxPhone = await browser.newContext({ ignoreHTTPSErrors: true, viewport: PHONE, hasTouch: true });
    violations.push(...(await installBrowserLoopbackGuard(ctxPhone)));
    const phone = await ctxPhone.newPage();
    attachIssueTracker(phone, issues);
    await signInPage(phone, origin);
    await checkSurface(phone, 'phone', 'zh');
    await phone.close().catch(() => {});
    await ctxPhone.close().catch(() => {});

    egress = await assertZeroLoopbackViolations(
      harness as unknown as Parameters<typeof assertZeroLoopbackViolations>[0],
      violations,
    );
    expect(issues.consoleErrors, `R6 P3 console errors: ${JSON.stringify(issues.consoleErrors)}`).toEqual([]);
    expect(issues.pageErrors, `R6 P3 page errors: ${JSON.stringify(issues.pageErrors)}`).toEqual([]);
    expect(issues.httpErrors, `R6 P3 HTTP errors: ${JSON.stringify(issues.httpErrors)}`).toEqual([]);
    expect(faults, `R6 P3 Contacts faults:\n${faults.join('\n')}`).toEqual([]);
  } finally {
    await writePointReport(outDir, 'r6-p3-contacts', engine, { faults, issues, observations, shots, egress });
    await harness.stop();
  }
});
