/**
 * rc34 Row 7 — Point 1: 通讯录 (Contacts) without Letters (default letters_released=false).
 *
 * Verifies desktop (1280x800) & phone (390x844), in both English and Chinese:
 *   - /contacts: partners in one list; NO heading "Bots on this Avibe"/"本机伙伴" and NO "My friends"/"我的好友";
 *     [data-contacts-kind="here"] IS present, [data-contacts-kind="friends"] is NOT;
 *     NO [data-contacts-door="mail"], NO Add/添加, NO requests; Timers & waits / 定时和等待 below.
 *   - Partner card opens; ⋯ ([data-partner-menu], NEW on rc34) holds Settings/设置; NO Mail/邮件 button;
 *     New topic/新话题 (NEW on rc34) opens new topic with that partner; Back returns to list on phone.
 *   - Direct /contacts?view=mail and /contacts?view=quiet: no crash, no endless Loading, captures picture & visible text.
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
  waitVisible,
  signInPage,
  writePointReport,
  type PageIssueLog,
} from './rc34Row7Client';

type GeneralSeed = {
  helper_handle: string;
  helper_name: string;
};

test('Row 7 Point 1: Contacts without letters (EN + ZH, desktop + phone)', async ({ browser }, testInfo) => {
  const engine = testInfo.project.name;
  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/rc34-row7-reports', engine, 'p1-contacts');
  const harness = new Rc34Row7ManagedHarness<GeneralSeed>();
  const info = await harness.start('general');
  const origin = info.instances.a.origin;
  const seed = info.seed_meta;

  const violations: EgressViolation[] = [];
  const issues: PageIssueLog = { consoleErrors: [], proxyDrops: [], pageErrors: [], httpErrors: [] };
  const faults: string[] = [];
  const shots: string[] = [];
  const viewNotes: Record<string, string> = {};

  const checkContacts = async (page: Page, widthLabel: 'desktop' | 'phone', lang: 'en' | 'zh') => {
    const copy = lang === 'zh'
      ? {
          hereHeading: '本机伙伴',
          friendsHeading: '我的好友',
          add: '添加',
          waits: '定时和等待',
          settings: '设置',
          mail: '邮件',
          newTopic: '新话题',
          loading: '加载中',
        }
      : {
          hereHeading: 'Bots on this Avibe',
          friendsHeading: 'My friends',
          add: 'Add',
          waits: 'Timers & waits',
          settings: 'Settings',
          mail: 'Mail',
          newTopic: 'New topic',
          loading: 'Loading',
        };

    await setUiLanguage(page, lang, harness);
    await gotoWithRetry(page, `${origin}/contacts`);
    await expect(page.locator('body')).toContainText(seed.helper_name, { timeout: 15_000 });
    await page.waitForTimeout(400);
    shots.push(await saveShot(page, outDir, `${widthLabel}-${lang}-contacts-list.png`));

    const bodyText = await page.locator('main').innerText();
    if (bodyText.includes(copy.hereHeading)) {
      faults.push(`P1 [${widthLabel}/${lang}]: unexpected heading "${copy.hereHeading}" visible when letters_released=false`);
    }
    if (bodyText.includes(copy.friendsHeading)) {
      faults.push(`P1 [${widthLabel}/${lang}]: unexpected heading "${copy.friendsHeading}" visible`);
    }
    if ((await page.locator('[data-contacts-kind="here"]').count()) === 0) {
      faults.push(`P1 [${widthLabel}/${lang}] [NEW on rc34]: [data-contacts-kind="here"] missing`);
    }
    if ((await page.locator('[data-contacts-kind="friends"]').count()) > 0) {
      faults.push(`P1 [${widthLabel}/${lang}]: [data-contacts-kind="friends"] should not exist`);
    }
    if ((await page.locator('[data-contacts-door="mail"]').count()) > 0) {
      faults.push(`P1 [${widthLabel}/${lang}]: [data-contacts-door="mail"] should not exist`);
    }
    if ((await page.locator('main').getByRole('button', { name: copy.add, exact: true }).count()) > 0) {
      faults.push(`P1 [${widthLabel}/${lang}]: unexpected "${copy.add}" button on /contacts`);
    }
    if (!bodyText.includes(copy.waits)) {
      faults.push(`P1 [${widthLabel}/${lang}]: "${copy.waits}" missing below partner list`);
    }

    // Open Helper Partner card
    await page.locator('main').getByText(seed.helper_name).first().click();
    await page.waitForTimeout(400);
    shots.push(await saveShot(page, outDir, `${widthLabel}-${lang}-partner-card.png`));

    // NEW on rc34: ⋯ menu ([data-partner-menu]) holds Settings/设置 (on rc33 Settings is a plain button)
    const menuBtn = page.locator('[data-partner-menu]').first();
    if (!(await waitVisible(menuBtn, 10_000))) {
      faults.push(`P1 [${widthLabel}/${lang}] [NEW on rc34]: partner card ⋯ menu ([data-partner-menu]) not visible`);
    } else {
      await menuBtn.click();
      const settingsItem = page.getByText(copy.settings, { exact: false }).last();
      if (!(await waitVisible(settingsItem, 8_000))) {
        faults.push(`P1 [${widthLabel}/${lang}]: Settings ("${copy.settings}") not found inside ⋯ menu`);
      }
      shots.push(await saveShot(page, outDir, `${widthLabel}-${lang}-partner-menu-open.png`));
      await page.keyboard.press('Escape');
      await page.waitForTimeout(150);
    }

    // No Mail / 邮件 button on partner card
    if ((await page.locator('main').getByRole('button', { name: copy.mail, exact: true }).count()) > 0) {
      faults.push(`P1 [${widthLabel}/${lang}]: unexpected "${copy.mail}" button on partner card`);
    }

    // NEW on rc34: New topic / 新话题 opens a new topic with that partner
    const newTopicEl = page.locator('main').getByRole('link', { name: copy.newTopic }).first();
    const newTopicBtn = page.locator('main').getByRole('button', { name: copy.newTopic }).first();
    const newTopicTarget = (await newTopicEl.count()) > 0 ? newTopicEl : newTopicBtn;
    if (!(await waitVisible(newTopicTarget, 10_000))) {
      faults.push(`P1 [${widthLabel}/${lang}] [NEW on rc34]: "${copy.newTopic}" action not visible on partner card`);
    } else {
      await newTopicTarget.click();
      await page.waitForURL((u) => u.pathname !== '/contacts', { timeout: 10_000 }).catch(() => {});
      const afterNewTopicUrl = page.url();
      viewNotes[`${widthLabel}-${lang}-new-topic-url`] = afterNewTopicUrl;
      if (!afterNewTopicUrl.includes('/chat/') && !afterNewTopicUrl.includes('topic') && !afterNewTopicUrl.includes('/new')) {
        faults.push(`P1 [${widthLabel}/${lang}]: clicking "${copy.newTopic}" did not navigate to chat (${afterNewTopicUrl})`);
      }
      // #6659: NewTopicPage is gone; clicking New topic opens ChatPage directly with composer ready
      if (!(await waitVisible(page.locator('[contenteditable="true"]').first(), 10_000))) {
        faults.push(`P1 [${widthLabel}/${lang}] [#6659]: clicking "${copy.newTopic}" did not open chat composer directly (${afterNewTopicUrl})`);
      }
      shots.push(await saveShot(page, outDir, `${widthLabel}-${lang}-new-topic.png`));
    }

    // Phone Back check: open partner card on /contacts, tap Back -> returns to /contacts list
    if (widthLabel === 'phone') {
      await gotoWithRetry(page, `${origin}/contacts`);
      await expect(page.locator('main')).toContainText(seed.helper_name, { timeout: 15_000 });
      await page.locator('main').getByText(seed.helper_name).first().click();
      await page.waitForTimeout(300);
      const backBtn = page.locator('main button').filter({ hasText: lang === 'zh' ? /通讯录|返回/ : /Contacts|Back/i }).first();
      if (!(await waitVisible(backBtn, 8_000))) {
        faults.push(`P1 [phone/${lang}]: Back button missing on phone partner card`);
      } else {
        await backBtn.click();
        await expect(page.locator('main')).toContainText(copy.waits, { timeout: 10_000 });
      }
    }

    // Direct /contacts?view=mail and /contacts?view=quiet: no crash, no endless Loading
    if (lang === 'en' || widthLabel === 'desktop') {
      for (const viewParam of ['mail', 'quiet'] as const) {
        await gotoWithRetry(page, `${origin}/contacts?view=${viewParam}`);
        await page.waitForTimeout(1_500);
        const text = (await page.locator('main').innerText().catch(() => '')).trim();
        viewNotes[`${widthLabel}-${lang}-view-${viewParam}`] = text.replace(/\s+/g, ' ').slice(0, 220);
        if (!text) {
          faults.push(`P1 [${widthLabel}/${lang}]: /contacts?view=${viewParam} rendered blank`);
        }
        if (text === copy.loading || text.includes(`${copy.loading}…`)) {
          faults.push(`P1 [${widthLabel}/${lang}]: /contacts?view=${viewParam} stuck on Loading`);
        }
        shots.push(await saveShot(page, outDir, `${widthLabel}-${lang}-view-${viewParam}.png`));
      }
    }
  };

  let egress: unknown = null;
  try {
    const ctxDesk = await browser.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP });
    violations.push(...(await installBrowserLoopbackGuard(ctxDesk)));
    const desk = await ctxDesk.newPage();
    attachIssueTracker(desk, issues);
    await signInPage(desk, origin);
    await checkContacts(desk, 'desktop', 'en');
    await checkContacts(desk, 'desktop', 'zh');
    await desk.close().catch(() => {});
    await ctxDesk.close().catch(() => {});

    const ctxPhone = await browser.newContext({ ignoreHTTPSErrors: true, viewport: PHONE, hasTouch: true });
    violations.push(...(await installBrowserLoopbackGuard(ctxPhone)));
    const phone = await ctxPhone.newPage();
    attachIssueTracker(phone, issues);
    await signInPage(phone, origin);
    await checkContacts(phone, 'phone', 'en');
    await checkContacts(phone, 'phone', 'zh');
    await phone.close().catch(() => {});
    await ctxPhone.close().catch(() => {});

    egress = await assertZeroLoopbackViolations(
      harness as unknown as Parameters<typeof assertZeroLoopbackViolations>[0],
      violations,
    );
    expect(issues.consoleErrors, `P1 console errors: ${JSON.stringify(issues.consoleErrors)}`).toEqual([]);
    expect(issues.pageErrors, `P1 page errors: ${JSON.stringify(issues.pageErrors)}`).toEqual([]);
    expect(issues.httpErrors, `P1 HTTP errors: ${JSON.stringify(issues.httpErrors)}`).toEqual([]);
    expect(faults, `P1 Contacts faults:\n${faults.join('\n')}`).toEqual([]);
  } finally {
    await writePointReport(outDir, 'p1-contacts', engine, { faults, issues, viewNotes, shots, egress });
    await harness.stop();
  }
});
