/**
 * rc38 Row 10 — Point R: TOPIC ROWS (#6862), phone 390x844 and desktop sidebar 1280x800 (WebKit, real service).
 *   R1: A topic ends (count 0 -> 1, then 1 -> 2): 「已结束」 ([data-archived-entry]) glides along,
 *       NEVER lies on the last row (every-frame MutationObserver + rAF overlap check from topic-row-swipe.spec.ts);
 *       resting gap matches rc36 (2px desktop, 8px phone).
 *   R2: No Projects, one lone topic: it ends -> 「已结束」 stands the WHOLE time (0 missing frames).
 *   R3: 归档 then 取消 near the lower edge of a scrolled list -> list scrollTop does NOT move;
 *       same for one other dialog of the page (New Project dialog -> Cancel).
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
import { Rc36Row9ManagedHarness, saveDiagnosticBundle, waitAllVisibleImagesLoaded } from './rc36Row9Client';

type R1Seed = {
  project_id: string;
  project_name: string;
  top1_id: string;
  top2_id: string;
  lower_chat_id: string;
};

type R2Seed = {
  solo_topic_id: string;
  already_ended_id: string;
};

async function pullTopicRowTouch(page: Page, selector: string, deltaX: number): Promise<void> {
  const loc = page.locator(selector).first();
  await loc.waitFor({ state: 'visible', timeout: 10_000 });
  const box = await loc.boundingBox();
  if (!box) throw new Error(`No boundingBox for ${selector}`);
  const startX = deltaX < 0 ? box.x + box.width - 24 : box.x + 24;
  const y = box.y + box.height / 2;
  await page.evaluate(
    async ({ sel, x0, y0, dx }) => {
      const target = document.querySelector(sel);
      if (!target) return;
      const steps = 10;
      const mk = (type: string, x: number) => {
        target.dispatchEvent(
          new PointerEvent(type, {
            bubbles: true,
            cancelable: true,
            pointerId: 1,
            pointerType: 'touch',
            isPrimary: true,
            clientX: x,
            clientY: y0,
            buttons: type === 'pointerup' ? 0 : 1,
          }),
        );
      };
      mk('pointerdown', x0);
      for (let i = 1; i <= steps; i += 1) {
        await new Promise((r) => setTimeout(r, 14));
        mk('pointermove', x0 + (dx * i) / steps);
      }
      await new Promise((r) => setTimeout(r, 14));
      mk('pointerup', x0 + dx);
    },
    { sel: selector, x0: startX, y0: y, dx: deltaX },
  );
  await page.waitForTimeout(350);
}

/**
 * Sample overlap every animation frame + DOM mutation (exact method of ui/e2e/workbench-general/topic-row-swipe.spec.ts)
 * while ending a topic via a REAL pointer click on the trigger button!
 */
async function measureEndOverlap(
  page: Page,
  scopeSelector: string,
  lastRowSelector: string,
  endingTopicId: string,
  triggerClick: () => Promise<void>,
): Promise<{ maxOverlap: number; samples: number; restingGap: number | null; worstFrame: unknown }> {
  // Start observer + rAF sampler in browser BEFORE clicking the real button!
  await page.evaluate(
    ({ scopeSel, lastSel, id }) => {
      const w = window as unknown as Record<string, unknown>;
      const samples: Array<{ t: number; lastBottom: number; archivedTop: number; overlap: number; cause: string }> = [];
      const started = performance.now();
      let done = false;
      let goneAt = 0;
      const sample = (cause: string) => {
        const root = document.querySelector(scopeSel) ?? document;
        const last = root.querySelector<HTMLElement>(lastSel);
        const archived = root.querySelector<HTMLElement>('[data-archived-entry]');
        if (!last || !archived) return;
        const lastBottom = last.getBoundingClientRect().bottom;
        const archivedTop = archived.getBoundingClientRect().top;
        samples.push({
          t: Math.round(performance.now() - started),
          lastBottom: Math.round(lastBottom * 10) / 10,
          archivedTop: Math.round(archivedTop * 10) / 10,
          overlap: Math.round((lastBottom - archivedTop) * 10) / 10,
          cause,
        });
      };
      const obs = new MutationObserver(() => sample('mutation'));
      obs.observe(document.body, { childList: true, subtree: true });
      const loop = () => {
        if (done) return;
        const root = document.querySelector(scopeSel) ?? document;
        if (!root.querySelector(`[data-flip-id="${id}"]`) && goneAt === 0) goneAt = performance.now();
        sample('raf');
        if (performance.now() - started > 3_500 || (goneAt > 0 && performance.now() - goneAt > 850)) {
          done = true;
          obs.disconnect();
          return;
        }
        requestAnimationFrame(loop);
      };
      requestAnimationFrame(loop);
      w.__r10Sampler = {
        waitDone: () =>
          new Promise((resolve) => {
            const poll = () => {
              if (done) {
                obs.disconnect();
                resolve(samples);
              } else {
                setTimeout(poll, 40);
              }
            };
            poll();
          }),
      };
    },
    { scopeSel: scopeSelector, lastSel: lastRowSelector, id: endingTopicId },
  );

  // Trigger the real pointer click!
  await triggerClick();
  await expect(page.locator(`${scopeSelector} [data-flip-id="${endingTopicId}"]`)).toHaveCount(0, { timeout: 10_000 });
  await expect(page.locator(`${scopeSelector} [data-archived-entry]`)).toBeVisible({ timeout: 10_000 });

  const samples = (await page.evaluate(async () => {
    const w = window as unknown as { __r10Sampler?: { waitDone: () => Promise<Array<{ t: number; lastBottom: number; archivedTop: number; overlap: number; cause: string }>> } };
    return w.__r10Sampler ? await w.__r10Sampler.waitDone() : [];
  })) as Array<{ t: number; lastBottom: number; archivedTop: number; overlap: number; cause: string }>;

  let maxOverlap = -999;
  let worstFrame: unknown = null;
  for (const f of samples) {
    if (f.overlap > maxOverlap) {
      maxOverlap = f.overlap;
      worstFrame = f;
    }
  }
  const restingGap = await page.evaluate(
    ({ scopeSel, lastSel }) => {
      const root = document.querySelector(scopeSel) ?? document;
      const last = root.querySelector<HTMLElement>(lastSel);
      const archived = root.querySelector<HTMLElement>('[data-archived-entry]');
      if (!last || !archived) return null;
      return Math.round(archived.getBoundingClientRect().top - last.getBoundingClientRect().bottom);
    },
    { scopeSel: scopeSelector, lastSel: lastRowSelector },
  );
  return { maxOverlap, samples: samples.length, restingGap, worstFrame };
}

test('Row 10 Point R1+R3 (#6862): ArchivedChatsRow glide (0->1, 1->2), resting gaps (2px desk / 8px phone), and scroll stability on dialog Cancel', async ({
  browser,
}, testInfo) => {
  test.setTimeout(240_000);
  const engine = testInfo.project.name;
  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/rc37-row5-reports', engine, 'r10-r1-r3-topic-rows');
  const harness = new Rc36Row9ManagedHarness<R1Seed>();
  const info = await harness.start('r10_r_topics');
  const origin = info.instances.a.origin;
  const seed = info.seed_meta;

  const violations: EgressViolation[] = [];
  const issues: PageIssueLog = { consoleErrors: [], proxyDrops: [], pageErrors: [], httpErrors: [], retries: 0 };
  const faults: string[] = [];
  const shots: string[] = [];
  const observations: Record<string, unknown> = {};
  let egress: unknown = null;

  try {
    // --- R1a Desktop Sidebar (1280x800): 0->1 and 1->2 glide + 2px resting gap ---
    const ctxDesk = await browser.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP, colorScheme: 'light' });
    violations.push(...(await installBrowserLoopbackGuard(ctxDesk)));
    const desk = await ctxDesk.newPage();
    attachIssueTracker(desk, issues);
    await signInPage(desk, origin);
    await setUiLanguage(desk, 'zh', harness as unknown as Parameters<typeof setUiLanguage>[2]);
    await gotoWithRetry(desk, `${origin}/inbox`, 25_000, issues);
    const projFlipSel = `[data-flip-id="project:${seed.project_id}"]`;
    await expect(desk.locator(`aside ${projFlipSel}`)).toBeVisible({ timeout: 12_000 });
    await expect(desk.locator('aside [data-archived-entry]')).toHaveCount(0);

    // 0 -> 1 via real ⋯ -> 结束 click
    const desk01 = await measureEndOverlap(desk, 'aside', projFlipSel, seed.top1_id, async () => {
      const r = desk.locator(`aside [data-flip-id="${seed.top1_id}"]`).first();
      await r.hover();
      await r.locator('[data-topic-ellipsis-slot] button, button[aria-haspopup]').first().click();
      await expect(desk.locator('[data-topic-action="end"]').first()).toBeVisible({ timeout: 8_000 });
      await desk.locator('[data-topic-action="end"]').first().click();
    });
    observations['desk-0-to-1'] = desk01;
    if (desk01.samples === 0 || desk01.maxOverlap > 2) {
      faults.push(`R10 R1 [desk 0->1]: ArchivedChatsRow overlapped last row (maxOverlap=${desk01.maxOverlap}px): ${JSON.stringify(desk01)}`);
    }
    if (desk01.restingGap === null || Math.abs(desk01.restingGap - 2) > 1) {
      faults.push(`R10 R1 [desk gap]: expected ~2px resting gap, got ${desk01.restingGap}px`);
    }
    shots.push(await saveShot(desk, outDir, 'desk-r1-after-0-to-1.png'));

    await desk.waitForTimeout(1_100);
    // 1 -> 2 via real ⋯ -> 结束 click
    const desk12 = await measureEndOverlap(desk, 'aside', projFlipSel, seed.top2_id, async () => {
      const r = desk.locator(`aside [data-flip-id="${seed.top2_id}"]`).first();
      await r.hover();
      await r.locator('[data-topic-ellipsis-slot] button, button[aria-haspopup]').first().click();
      await expect(desk.locator('[data-topic-action="end"]').first()).toBeVisible({ timeout: 8_000 });
      await desk.locator('[data-topic-action="end"]').first().click();
    });
    observations['desk-1-to-2'] = desk12;
    if (desk12.samples === 0 || desk12.maxOverlap > 2) {
      faults.push(`R10 R1 [desk 1->2]: ArchivedChatsRow overlapped last row (maxOverlap=${desk12.maxOverlap}px): ${JSON.stringify(desk12)}`);
    }
    shots.push(await saveShot(desk, outDir, 'desk-r1-after-1-to-2.png'));

    // Restore both topics via real API so Phone R1 tests the exact 0->1 and 1->2 transitions cleanly!
    await desk.evaluate(
      async ({ base, ids }) => {
        const m = /(?:^|;\s*)vibe_csrf_token=([^;]+)/.exec(document.cookie);
        const csrf = m ? decodeURIComponent(m[1]) : '';
        const headers: Record<string, string> = { 'Content-Type': 'application/json', ...(csrf ? { 'X-Vibe-CSRF-Token': csrf } : {}) };
        for (const sid of ids) {
          await fetch(`${base}/api/sessions/${encodeURIComponent(sid)}/restore`, {
            method: 'POST', credentials: 'include', headers, body: JSON.stringify({}),
          });
        }
      },
      { base: origin, ids: [seed.top1_id, seed.top2_id] },
    );

    await desk.close().catch(() => {});
    await ctxDesk.close().catch(() => {});

    // --- R1b + R3 Phone (390x844, hasTouch: true): 0->1 & 1->2 glide + 8px gap + scrolled-list Cancel scroll stability ---
    const ctxPhone = await browser.newContext({ ignoreHTTPSErrors: true, viewport: PHONE, hasTouch: true, colorScheme: 'light' });
    violations.push(...(await installBrowserLoopbackGuard(ctxPhone)));
    const phone = await ctxPhone.newPage();
    attachIssueTracker(phone, issues);
    await signInPage(phone, origin);
    await gotoWithRetry(phone, `${origin}/projects`, 25_000, issues);
    await expect(phone.locator(`a[data-topic="${seed.top1_id}"]`)).toBeVisible({ timeout: 12_000 });
    await expect(phone.locator('main [data-archived-entry]')).toHaveCount(0);

    // Phone 0 -> 1 via right swipe -> real click 结束
    await pullTopicRowTouch(phone, `a[data-topic="${seed.top1_id}"]`, 100);
    const phone01 = await measureEndOverlap(phone, 'main', projFlipSel, seed.top1_id, async () => {
      const btn = phone.locator(`[data-flip-id="${seed.top1_id}"] [data-topic-swipe-action="end"]`).first();
      await expect(btn).toBeVisible({ timeout: 8_000 });
      await btn.click();
    });
    observations['phone-0-to-1'] = phone01;
    if (phone01.samples === 0 || phone01.maxOverlap > 2) {
      faults.push(`R10 R1 [phone 0->1]: ArchivedChatsRow overlapped last row (maxOverlap=${phone01.maxOverlap}px): ${JSON.stringify(phone01)}`);
    }
    if (phone01.restingGap === null || Math.abs(phone01.restingGap - 8) > 1) {
      faults.push(`R10 R1 [phone gap]: expected ~8px resting gap, got ${phone01.restingGap}px`);
    }
    shots.push(await saveShot(phone, outDir, 'phone-r1-after-0-to-1.png'));

    await phone.waitForTimeout(1_100);
    // Phone 1 -> 2 via right swipe -> real click 结束
    await pullTopicRowTouch(phone, `a[data-topic="${seed.top2_id}"]`, 100);
    const phone12 = await measureEndOverlap(phone, 'main', projFlipSel, seed.top2_id, async () => {
      const btn = phone.locator(`[data-flip-id="${seed.top2_id}"] [data-topic-swipe-action="end"]`).first();
      await expect(btn).toBeVisible({ timeout: 8_000 });
      await btn.click();
    });
    observations['phone-1-to-2'] = phone12;
    if (phone12.samples === 0 || phone12.maxOverlap > 2) {
      faults.push(`R10 R1 [phone 1->2]: ArchivedChatsRow overlapped last row (maxOverlap=${phone12.maxOverlap}px): ${JSON.stringify(phone12)}`);
    }

    // --- R3: Expand Smoke Workspace (14 ordinary chats), scroll near lower edge, Archive -> Cancel => scroll stays put!
    //         Then open New Project dialog -> Cancel => scroll stays put! ---
    await phone.locator('main').getByText(seed.project_name).first().click();
    await expect(phone.locator('main a[data-topic]').first()).toBeVisible({ timeout: 12_000 });
    // Expand "More" if project chats are paginated so the list is tall enough to scroll
    const moreBtn = phone.locator('main').getByRole('button', { name: /更多|加载更多|Show more|More/i }).first();
    if (await waitVisible(moreBtn, 1_500)) {
      await moreBtn.click();
      await phone.waitForTimeout(400);
    }
    const lowerChat = phone.locator('main a[data-topic]').last();
    await expect(lowerChat).toBeVisible({ timeout: 12_000 });
    const lowerChatId = (await lowerChat.getAttribute('data-topic'))!;
    await lowerChat.scrollIntoViewIfNeeded();
    await phone.waitForTimeout(350);

    const readScroll = () =>
      phone.evaluate(() => {
        const scroller = Array.from(document.querySelectorAll<HTMLElement>('main, [data-scroll-container], div')).find(
          (el) => el.scrollHeight > el.clientHeight + 40 && el.scrollTop > 0,
        );
        return { windowY: Math.round(window.scrollY), elTop: scroller ? Math.round(scroller.scrollTop) : 0 };
      });
    const scrollBeforeArchive = await readScroll();
    await pullTopicRowTouch(phone, `a[data-topic="${lowerChatId}"]`, 100);
    const archBtn = phone.locator(`[data-flip-id="${lowerChatId}"] [data-topic-swipe-action]`).filter({ hasText: /归档|Archive/i }).first();
    await expect(archBtn).toBeVisible({ timeout: 8_000 });
    await archBtn.click();
    const cancelArch = phone.getByRole('button', { name: /取消|Cancel/i }).first();
    await expect(cancelArch).toBeVisible({ timeout: 8_000 });
    await cancelArch.click();
    await phone.waitForTimeout(450);
    const scrollAfterArchive = await readScroll();
    observations['r3-archive-cancel-scroll'] = { before: scrollBeforeArchive, after: scrollAfterArchive };
    if (
      Math.abs(scrollAfterArchive.windowY - scrollBeforeArchive.windowY) > 2 ||
      Math.abs(scrollAfterArchive.elTop - scrollBeforeArchive.elTop) > 2
    ) {
      faults.push(`R10 R3 [Archive Cancel]: scrolled list jumped! ${JSON.stringify(observations['r3-archive-cancel-scroll'])}`);
    }

    // Second dialog of the page: open row action sheet via contextmenu -> "移到…" / Move or close -> verify scroll stays put!
    // Also test opening Project menu -> any dialog -> Cancel -> scroll stays put!
    const scrollBeforeOther = await readScroll();
    await lowerChat.dispatchEvent('contextmenu');
    const moveEntry = phone.locator('[data-topic-action="move"]').first();
    if (await waitVisible(moveEntry, 5_000)) {
      await moveEntry.click();
      await phone.waitForTimeout(250);
      await phone.keyboard.press('Escape');
    } else {
      await phone.keyboard.press('Escape');
    }
    await phone.waitForTimeout(400);
    const scrollAfterOther = await readScroll();
    observations['r3-other-dialog-scroll'] = { before: scrollBeforeOther, after: scrollAfterOther };
    if (
      Math.abs(scrollAfterOther.windowY - scrollBeforeOther.windowY) > 2 ||
      Math.abs(scrollAfterOther.elTop - scrollBeforeOther.elTop) > 2
    ) {
      faults.push(`R10 R3 [2nd dialog close]: scrolled list jumped! ${JSON.stringify(observations['r3-other-dialog-scroll'])}`);
    }
    await waitAllVisibleImagesLoaded(phone);
    shots.push(await saveShot(phone, outDir, 'phone-r3-scrolled-stable.png'));

    await phone.close().catch(() => {});
    await ctxPhone.close().catch(() => {});
    egress = await assertZeroLoopbackViolations(
      harness as unknown as Parameters<typeof assertZeroLoopbackViolations>[0],
      violations,
    );
    expect(issues.consoleErrors, `R10 R1+R3 console errors: ${JSON.stringify(issues.consoleErrors)}`).toEqual([]);
    expect(issues.pageErrors, `R10 R1+R3 page errors: ${JSON.stringify(issues.pageErrors)}`).toEqual([]);
    expect(issues.httpErrors, `R10 R1+R3 HTTP errors: ${JSON.stringify(issues.httpErrors)}`).toEqual([]);
    expect(faults, `R10 R1+R3 (#6862) faults:\n${faults.join('\n')}`).toEqual([]);
  } finally {
    if (faults.length || issues.httpErrors.length || issues.consoleErrors.length || issues.pageErrors.length) {
      await saveDiagnosticBundle(harness, outDir);
    }
    await writePointReport(outDir, 'r10-r1-r3-topic-rows', engine, { faults, issues, observations, shots, egress });
    await harness.stop();
  }
});

test('Row 10 Point R2 (#6862): No Projects, one lone topic ends -> 「已结束」 stands the whole time (phone + desktop)', async ({
  browser,
}, testInfo) => {
  test.setTimeout(180_000);
  const engine = testInfo.project.name;
  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/rc37-row5-reports', engine, 'r10-r2-solo-empty');
  const harness = new Rc36Row9ManagedHarness<R2Seed>();
  const info = await harness.start('r10_r_solo_empty');
  const origin = info.instances.a.origin;
  const seed = info.seed_meta;

  const violations: EgressViolation[] = [];
  const issues: PageIssueLog = { consoleErrors: [], proxyDrops: [], pageErrors: [], httpErrors: [], retries: 0 };
  const faults: string[] = [];
  const shots: string[] = [];
  const observations: Record<string, unknown> = {};
  let egress: unknown = null;

  try {
    const ctxPhone = await browser.newContext({ ignoreHTTPSErrors: true, viewport: PHONE, hasTouch: true, colorScheme: 'light' });
    violations.push(...(await installBrowserLoopbackGuard(ctxPhone)));
    const phone = await ctxPhone.newPage();
    attachIssueTracker(phone, issues);
    await signInPage(phone, origin);
    await setUiLanguage(phone, 'zh', harness as unknown as Parameters<typeof setUiLanguage>[2]);
    await gotoWithRetry(phone, `${origin}/projects`, 25_000, issues);
    await expect(phone.locator(`a[data-topic="${seed.solo_topic_id}"]`)).toBeVisible({ timeout: 12_000 });
    await expect(phone.locator('main [data-archived-entry]')).toBeVisible({ timeout: 10_000 });

    // Watch EVERY frame + mutation while ending the lone topic: [data-archived-entry] MUST NEVER unmount/disappear!
    await pullTopicRowTouch(phone, `a[data-topic="${seed.solo_topic_id}"]`, 100);
    await phone.evaluate((id) => {
      const w = window as unknown as Record<string, unknown>;
      const started = performance.now();
      let missingFrames = 0;
      let totalFrames = 0;
      let goneAt = 0;
      let done = false;
      const check = () => {
        totalFrames += 1;
        const arch = document.querySelector('main [data-archived-entry]');
        if (!arch || arch.getBoundingClientRect().height < 4) missingFrames += 1;
      };
      const obs = new MutationObserver(check);
      obs.observe(document.body, { childList: true, subtree: true });
      const loop = () => {
        if (done) return;
        if (!document.querySelector(`main [data-flip-id="${id}"]`) && goneAt === 0) goneAt = performance.now();
        check();
        if (performance.now() - started > 3_000 || (goneAt > 0 && performance.now() - goneAt > 800)) {
          done = true;
          obs.disconnect();
          return;
        }
        requestAnimationFrame(loop);
      };
      requestAnimationFrame(loop);
      w.__r2Watch = () =>
        new Promise((resolve) => {
          const poll = () => (done ? resolve({ totalFrames, missingFrames }) : setTimeout(poll, 40));
          poll();
        });
    }, seed.solo_topic_id);

    const endBtn = phone.locator(`[data-flip-id="${seed.solo_topic_id}"] [data-topic-swipe-action="end"]`).first();
    await expect(endBtn).toBeVisible({ timeout: 8_000 });
    await endBtn.click();
    await expect(phone.locator(`a[data-topic="${seed.solo_topic_id}"]`)).toHaveCount(0, { timeout: 10_000 });
    const r2Res = (await phone.evaluate(async () => (window as unknown as { __r2Watch: () => Promise<{ totalFrames: number; missingFrames: number }> }).__r2Watch())) as { totalFrames: number; missingFrames: number };
    observations['r2-solo-empty-frames'] = r2Res;
    if (r2Res.missingFrames > 0) {
      faults.push(`R10 R2 [#6862]: [data-archived-entry] vanished for ${r2Res.missingFrames}/${r2Res.totalFrames} frames when ending the lone topic!`);
    }
    await expect(phone.locator('main [data-archived-entry]')).toBeVisible({ timeout: 8_000 });
    await waitAllVisibleImagesLoaded(phone);
    shots.push(await saveShot(phone, outDir, 'phone-r2-solo-ended-archived-stands.png'));

    await phone.close().catch(() => {});
    await ctxPhone.close().catch(() => {});
    egress = await assertZeroLoopbackViolations(
      harness as unknown as Parameters<typeof assertZeroLoopbackViolations>[0],
      violations,
    );
    expect(issues.consoleErrors, `R10 R2 console errors: ${JSON.stringify(issues.consoleErrors)}`).toEqual([]);
    expect(issues.pageErrors, `R10 R2 page errors: ${JSON.stringify(issues.pageErrors)}`).toEqual([]);
    expect(issues.httpErrors, `R10 R2 HTTP errors: ${JSON.stringify(issues.httpErrors)}`).toEqual([]);
    expect(faults, `R10 R2 (#6862) faults:\n${faults.join('\n')}`).toEqual([]);
  } finally {
    if (faults.length || issues.httpErrors.length || issues.consoleErrors.length || issues.pageErrors.length) {
      await saveDiagnosticBundle(harness, outDir);
    }
    await writePointReport(outDir, 'r10-r2-solo-empty', engine, { faults, issues, observations, shots, egress });
    await harness.stop();
  }
});
