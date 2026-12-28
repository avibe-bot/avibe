/**
 * rc34 Row 7 — Point 7 (#6741, 9c11500664 — NEW on master / new rc34; RED on rc33 & eff3e1cb83):
 * Partner's Contacts card shows the open topics with that partner ([data-partner-topics] under "What it's doing").
 *
 * Verifies on Chromium & WebKit (desktop 1280x800 & phone 390x844):
 *   - Partner with 5 open topics (> 1 page of 3) + 1 ended topic:
 *     * [data-partner-topics] renders 3 rows newest words first (pt_5, pt_4, pt_3), 2 lines, NO face;
 *     * unread badge on pt_4 equals topic list's unread count (1); ended topic is NOT shown;
 *     * clicking [data-partner-topics-more] ("Load more") adds pt_2, pt_1 in place (5 total, none twice);
 *     * tapping a topic opens /chat/<id> and Back returns to the partner card;
 *     * a live new reply in oldest pt_1 moves its row to the top WITHOUT a reload!
 *   - Partner with 0 topics (Helper No Topics): NO [data-partner-topics] section at all.
 *   - HTTP 500 on GET /api/topic-list/page?partner=main*: section says "Couldn't load the list." once with Retry;
 *     clicking Retry restores the rows.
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
  waitVisible,
  writePointReport,
  type PageIssueLog,
} from './rc34Row7Client';

type PartnerTopicsSeed = {
  helper_handle: string;
  helper_name: string;
  topics_oldest_to_newest: Array<{ id: string; title: string; unread: number }>;
  ended_topic: { id: string; title: string };
};

test('Row 7 Point 7 (#6741): Partner card topics pagination, no face, unread parity, live reorder, empty partner, 500+Retry', async ({
  browser,
}, testInfo) => {
  const engine = testInfo.project.name;
  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/rc34-row7-reports', engine, 'p7-partner-topics');
  const harness = new Rc34Row7ManagedHarness<PartnerTopicsSeed>();
  const info = await harness.start('partner_topics');
  const origin = info.instances.a.origin;
  const seed = info.seed_meta;
  const [t1, t2, t3, t4, t5] = seed.topics_oldest_to_newest;

  const violations: EgressViolation[] = [];
  const issues: PageIssueLog = { consoleErrors: [], proxyDrops: [], pageErrors: [], httpErrors: [] };
  const faults: string[] = [];
  const shots: string[] = [];
  const observations: Record<string, unknown> = {};

  const checkPartnerCard = async (page: Page, widthLabel: 'desktop' | 'phone') => {
    await gotoWithRetry(page, `${origin}/contacts`);
    await expect(page.locator('main')).toContainText('Vibey', { timeout: 15_000 });
    await page.locator('main').getByText('Vibey').first().click();
    await page.waitForTimeout(500);

    const section = page.locator('[data-partner-topics]');
    if (!(await waitVisible(section, 15_000))) {
      faults.push(`P7 [${widthLabel}] [NEW from #6741]: [data-partner-topics] section not visible on Vibey card`);
      shots.push(await saveShot(page, outDir, `${widthLabel}-vibey-no-section.png`));
      return;
    }
    shots.push(await saveShot(page, outDir, `${widthLabel}-vibey-topics-page1.png`));

    // Verify 3 rows newest-first (t5, t4, t3), no face, unread badge on t4, ended topic absent
    const page1Links = await section.locator('a[href*="/chat/"]').evaluateAll((els) =>
      els.map((el) => ({
        href: el.getAttribute('href') ?? '',
        text: (el.textContent ?? '').trim(),
        hasFace: Boolean(el.querySelector('img, [data-bot-avatar], [data-topic-face]')),
      })),
    );
    observations[`${widthLabel}-page1`] = page1Links;
    const expectedPage1 = [t5.id, t4.id, t3.id];
    const actualPage1Ids = page1Links.map((l) => l.href.split('/chat/')[1]?.split('?')[0] ?? '');
    if (JSON.stringify(actualPage1Ids) !== JSON.stringify(expectedPage1)) {
      faults.push(`P7 [${widthLabel}]: expected page 1 order ${JSON.stringify(expectedPage1)}, got ${JSON.stringify(actualPage1Ids)}`);
    }
    if (page1Links.some((l) => l.hasFace)) {
      faults.push(`P7 [${widthLabel}]: partner topic row unexpectedly rendered a face/avatar (${JSON.stringify(page1Links)})`);
    }
    const secText1 = await section.innerText();
    if (secText1.includes(seed.ended_topic.title)) {
      faults.push(`P7 [${widthLabel}]: ended topic "${seed.ended_topic.title}" appeared in [data-partner-topics]`);
    }
    const t4Row = section.locator(`a[href*="/chat/${t4.id}"]`).first();
    if (!(await t4Row.innerText()).includes('1')) {
      faults.push(`P7 [${widthLabel}]: unread count 1 missing on ${t4.title}`);
    }

    // Click Load more -> adds t2, t1 in place, 5 total, no duplicates
    const moreBtn = section.locator('[data-partner-topics-more]');
    if (!(await waitVisible(moreBtn, 8_000))) {
      faults.push(`P7 [${widthLabel}]: [data-partner-topics-more] (Load more) button not visible`);
    } else {
      await moreBtn.click();
      await expect(section.locator('a[href*="/chat/"]')).toHaveCount(5, { timeout: 10_000 }).catch(() => {});
      const allIds = await section.locator('a[href*="/chat/"]').evaluateAll((els) =>
        els.map((el) => (el.getAttribute('href') ?? '').split('/chat/')[1]?.split('?')[0] ?? ''),
      );
      observations[`${widthLabel}-after-load-more`] = allIds;
      const expectedAll = [t5.id, t4.id, t3.id, t2.id, t1.id];
      if (JSON.stringify(allIds) !== JSON.stringify(expectedAll)) {
        faults.push(`P7 [${widthLabel}]: after Load more expected ${JSON.stringify(expectedAll)}, got ${JSON.stringify(allIds)}`);
      }
      if ((await moreBtn.count()) > 0) {
        faults.push(`P7 [${widthLabel}]: Load more button still visible after loading all 5 topics`);
      }
      shots.push(await saveShot(page, outDir, `${widthLabel}-vibey-topics-all5.png`));
    }

    // Tap t3 -> opens /chat/<t3>, Back returns to partner card
    await section.locator(`a[href*="/chat/${t3.id}"]`).first().click();
    await page.waitForURL((u) => u.pathname.includes(`/chat/${t3.id}`), { timeout: 10_000 }).catch(() => {});
    if (!page.url().includes(`/chat/${t3.id}`)) {
      faults.push(`P7 [${widthLabel}]: tapping topic did not open /chat/${t3.id} (${page.url()})`);
    }
    await page.goBack();
    await expect(page.locator('[data-partner-topics]')).toBeVisible({ timeout: 10_000 }).catch(() => {
      faults.push(`P7 [${widthLabel}]: Back from opened topic did not return to partner card`);
    });

    // Desktop-only: live partner speak in oldest t1 via loopback PartnerAnthropicStandin ->
    // real Turn of main -> real `vibe send <t1.id>` -> t1 moves to #1 on BOTH partner card & sidebar WITHOUT reload!
    if (widthLabel === 'desktop') {
      console.log(`[P7 ${engine}] desktop live-move start (partner_live_ready=${Boolean(seed.partner_live_ready)})`);
      if (seed.partner_live_ready) {
        const postRes = await harness.controlPost<{ ok?: boolean; status?: number }>('/__control/post-message', {
          session_id: t1.id,
          text: `SMOKE_PROBE_P7_LIVE_PARTNER_${engine}`,
        });
        observations['desktop-live-post-status'] = postRes.status;
        if (!postRes.ok || (postRes.status ?? 500) >= 400) {
          faults.push(`P7 [desktop]: POST /api/sessions/${t1.id}/messages failed (${JSON.stringify(postRes)})`);
        }
        await expect
          .poll(
            async () => {
              const firstHref = await page.locator('[data-partner-topics] a[href*="/chat/"]').first().getAttribute('href').catch(() => '');
              return firstHref?.includes(`/chat/${t1.id}`) ?? false;
            },
            { timeout: 30_000 },
          )
          .toBe(true)
          .catch(() => {
            faults.push(`P7 [desktop]: real live partner reply in ${t1.title} did not move its row to #1 without reload`);
          });
        // Verify unread badge on newly-moved t1 row (partner spoke while we are on /contacts!)
        const t1Row = page.locator(`[data-partner-topics] a[href*="/chat/${t1.id}"]`).first();
        await expect(t1Row).toContainText('1', { timeout: 10_000 }).catch(() => {
          faults.push(`P7 [desktop]: moved ${t1.title} row did not show unread badge 1 after live partner reply`);
        });
        shots.push(await saveShot(page, outDir, 'desktop-vibey-topics-after-live-reply.png'));
      } else {
        observations['desktop-live-reorder-skipped'] = 'AVIBE_STAGED_MODEL_HUB_ENGINE_DIR not set; partner standin inactive';
      }
      const cardOrder = await page.locator('[data-partner-topics] a[href*="/chat/"]').evaluateAll((els) =>
        els.map((el) => (el.getAttribute('href') ?? '').replace(/^.*\/chat\//, '').split('?')[0]),
      );
      const sidebarOrder = await page.locator('aside a[href*="/chat/top"]').evaluateAll((els) =>
        els.map((el) => (el.getAttribute('href') ?? '').replace(/^.*\/chat\//, '').split('?')[0]),
      );
      observations['desktop-card-vs-sidebar-order'] = { cardOrder, sidebarOrder };
      if (sidebarOrder.length >= cardOrder.length && cardOrder.length > 0) {
        const sidebarPrefix = sidebarOrder.slice(0, cardOrder.length);
        if (JSON.stringify(cardOrder) !== JSON.stringify(sidebarPrefix)) {
          faults.push(`P7 [desktop]: partner card order ${JSON.stringify(cardOrder)} disagrees with sidebar order ${JSON.stringify(sidebarPrefix)}`);
        }
      }

      // Partner with NO topics -> NO [data-partner-topics] section at all
      await page.locator('main').getByText(seed.helper_name).first().click();
      await page.waitForTimeout(800);
      if ((await page.locator('[data-partner-topics]').count()) > 0) {
        faults.push(`P7 [desktop]: partner "${seed.helper_name}" with 0 topics unexpectedly rendered [data-partner-topics]`);
      }
      shots.push(await saveShot(page, outDir, 'desktop-helper-no-topics.png'));

      // HTTP 500 on GET /api/topic-list/page?partner=main* -> "Couldn't load the list." once with Retry -> Retry restores rows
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
      // Navigate fresh to /contacts so cache is cold and triggers fresh GET
      await gotoWithRetry(page, `${origin}/contacts`);
      await expect(page.locator('main')).toContainText('Vibey', { timeout: 15_000 });
      await page.locator('main').getByText('Vibey').first().click();
      const errSec = page.locator('[data-partner-topics]');
      await expect(errSec).toContainText("Couldn't load the list.", { timeout: 10_000 }).catch(() => {
        faults.push(`P7 [desktop/500]: [data-partner-topics] did not show "Couldn't load the list." on 500`);
      });
      const retryBtn = errSec.getByRole('button', { name: /Retry/i }).first();
      await expect(retryBtn).toBeVisible({ timeout: 5_000 }).catch(() => {
        faults.push('P7 [desktop/500]: Retry button not visible in [data-partner-topics]');
      });
      shots.push(await saveShot(page, outDir, 'desktop-vibey-topics-500.png'));
      console.log(`[P7 ${engine}] desktop 500 captured; clicking Retry (failOnce=${failOnce}, no page.unroute)`);
      if (await waitVisible(retryBtn, 5_000)) {
        await retryBtn.click({ timeout: 10_000 });
        await expect(errSec.locator('a[href*="/chat/"]').first()).toBeVisible({ timeout: 12_000 }).catch(() => {
          faults.push('P7 [desktop/500]: Retry did not restore partner topic rows');
        });
        shots.push(await saveShot(page, outDir, 'desktop-vibey-topics-recovered.png'));
        console.log(`[P7 ${engine}] desktop Retry recovered cleanly`);
      }
      // Drop the intentional 500 from httpErrors & consoleErrors
      issues.httpErrors = issues.httpErrors.filter((e) => !(e.status === 500 && e.url.includes('/api/topic-list/page')));
      issues.consoleErrors = issues.consoleErrors.filter((c) => !c.includes('status of 500') && !c.includes('/api/topic-list/page'));
    }
  };

  let egress: unknown = null;
  try {
    // Run phone FIRST (read-only order check [t5,t4,t3] -> Load more -> Back) before desktop mutates order via live reply
    const ctxPhone = await browser.newContext({ ignoreHTTPSErrors: true, viewport: PHONE, hasTouch: true });
    violations.push(...(await installBrowserLoopbackGuard(ctxPhone)));
    const phone = await ctxPhone.newPage();
    attachIssueTracker(phone, issues);
    await signInPage(phone, origin);
    await checkPartnerCard(phone, 'phone');
    await phone.close().catch(() => {});
    await ctxPhone.close().catch(() => {});

    const ctxDesk = await browser.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP });
    violations.push(...(await installBrowserLoopbackGuard(ctxDesk)));
    const desk = await ctxDesk.newPage();
    attachIssueTracker(desk, issues);
    await signInPage(desk, origin);
    await checkPartnerCard(desk, 'desktop');
    await desk.close().catch(() => {});
    await ctxDesk.close().catch(() => {});

    // Also verify with topics switched OFF (partner_topics_off -> /api/session topic_list: false):
    // card renders as ever, NO [data-partner-topics] section, and ZERO GET /api/topic-list/page requests!
    const offHarness = new Rc34Row7ManagedHarness<PartnerTopicsSeed>();
    try {
      const offInfo = await offHarness.start('partner_topics_off');
      const offOrigin = offInfo.instances.a.origin;
      const ctxOff = await browser.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP });
      const offViol = await installBrowserLoopbackGuard(ctxOff);
      const offPage = await ctxOff.newPage();
      attachIssueTracker(offPage, issues);
      const partnerTopicGets: string[] = [];
      offPage.on('request', (req) => {
        if (req.url().includes('/api/topic-list/page')) partnerTopicGets.push(req.url());
      });
      await signInPage(offPage, offOrigin);
      const sessJson = await offPage.evaluate(async (base) => {
        const r = await fetch(`${base}/api/session`, { credentials: 'include' });
        return (await r.json()) as { topic_list?: boolean };
      }, offOrigin);
      observations['topics-off-api-session'] = sessJson;
      await gotoWithRetry(offPage, `${offOrigin}/contacts`);
      await expect(offPage.locator('main')).toContainText('Vibey', { timeout: 15_000 });
      await offPage.locator('main').getByText('Vibey').first().click();
      await offPage.waitForTimeout(1_200);
      observations['topics-off-section-count'] = await offPage.locator('[data-partner-topics]').count();
      observations['topics-off-requests'] = partnerTopicGets;
      if ((await offPage.locator('[data-partner-topics]').count()) > 0) {
        faults.push('P7 [topics-off]: [data-partner-topics] rendered even though topic_list is false');
      }
      if (partnerTopicGets.length > 0) {
        faults.push(`P7 [topics-off]: unexpected GET /api/topic-list/page request(s) when topic_list is false: ${JSON.stringify(partnerTopicGets)}`);
      }
      shots.push(await saveShot(offPage, outDir, 'desktop-topics-off-vibey-card.png'));
      await offPage.close().catch(() => {});
      await ctxOff.close().catch(() => {});
      await assertZeroLoopbackViolations(
        offHarness as unknown as Parameters<typeof assertZeroLoopbackViolations>[0],
        offViol,
      );
    } finally {
      await offHarness.stop();
    }

    egress = await assertZeroLoopbackViolations(
      harness as unknown as Parameters<typeof assertZeroLoopbackViolations>[0],
      violations,
    );
    expect(issues.consoleErrors, `P7 console errors: ${JSON.stringify(issues.consoleErrors)}`).toEqual([]);
    expect(issues.pageErrors, `P7 page errors: ${JSON.stringify(issues.pageErrors)}`).toEqual([]);
    expect(issues.httpErrors, `P7 HTTP errors: ${JSON.stringify(issues.httpErrors)}`).toEqual([]);
    expect(faults, `P7 Partner topics faults:\n${faults.join('\n')}`).toEqual([]);
  } finally {
    await writePointReport(outDir, 'p7-partner-topics', engine, { faults, issues, observations, shots, egress });
    await harness.stop();
  }
});
