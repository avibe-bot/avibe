/**
 * rc49 (be5adc4c14) List B Pages — Chromium + WebKit, Desktop (1440x900) + Phone (390x844, hasTouch: true):
 *   1. #7057 Partner voices: tap, stop, choose, persist across reopen, AND concurrent choice from a second
 *      device (Desktop + Phone VoiceSheet open simultaneously -> both converge to the server's winner).
 *   2. #7050 Message sent just as a Turn ends: stands in its place once and NEVER shows as undelivered
 *      (`[data-unconfirmed-row="true"]` count 0), on both Desktop and Phone.
 *   3. #7051 + #7040 + #7043/#7054 Contacts Partner Card & Note:
 *      - Named wait (`[data-partner-next]`) stands FIRST in 'Waiting for' strictly ahead of scheduled Tasks,
 *        expands in place with agent IDs stripped.
 *      - Matters in hand stand as rows without IDs (5 shown + All 7, empty-line row has no expand button,
 *        phone number preserved).
 *      - Adding an ordinary contact with a Note persists on its card and is partner-readable via `vibe who --q`.
 *   4. #7038 Chat selection toolbar at both edges (top behind header, bottom behind composer).
 *   5. #7047 + #7039 Desktop sidebar at narrow width (880x800): long remote instance name stays readable
 *      (`>= 40px`, truncated cleanly, no hover title) beside `Direct` / `Relay` tag (`whitespace-nowrap`)
 *      and yielding version chip.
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
  signInPage,
  writePointReport,
  type PageIssueLog,
} from './rc34Row7Client';
import { Rc36Row9ManagedHarness, saveDiagnosticBundle, waitAllVisibleImagesLoaded } from './rc36Row9Client';

interface Rc49Seed {
  helper_session_id: string;
  matters_count: number;
  messages_count: number;
  partner_live_ready?: boolean;
  runtime_info: {
    vibe_file: string;
    ui_dist: string;
    wheel_run: boolean;
    wheel_sha256: string;
    version: string;
  };
}

async function setStandinDelay(controlUrl: string, delayMs: number) {
  const res = await fetch(`${controlUrl}/__control/standin-config`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ delay_ms: delayMs }),
  });
  if (!res.ok) throw new Error(`standin-config failed: ${res.status}`);
}

async function openSpaPath(page: Page, targetPath: string) {
  await page.evaluate((p) => {
    window.history.pushState({}, '', p);
    window.dispatchEvent(new PopStateEvent('popstate'));
  }, targetPath);
  await expect
    .poll(() => page.evaluate(() => window.location.pathname), { timeout: 15_000 })
    .toBe(targetPath);
}

async function clearAndType(page: Page, text: string) {
  const editor = page.locator('[contenteditable="true"]').first();
  await editor.waitFor({ state: 'visible', timeout: 20_000 });
  await editor.click();
  await page.keyboard.press(process.platform === 'darwin' ? 'Meta+A' : 'Control+A');
  await page.keyboard.press('Backspace');
  await page.waitForTimeout(80);
  if (text) await editor.pressSequentially(text, { delay: 12 });
  return editor;
}

async function waitTurnIdle(page: Page, baseUrl: string, timeoutMs = 40_000) {
  const deadline = Date.now() + timeoutMs;
  let sawUnconfirmed = false;
  while (Date.now() < deadline) {
    if ((await page.locator('[data-unconfirmed-row="true"]').count()) > 0) {
      sawUnconfirmed = true;
    }
    const busy = await page.evaluate(async (origin) => {
      try {
        const r = await fetch(`${origin}/api/sessions/ses_main/turn-state`, { credentials: 'include' });
        if (!r.ok) return true;
        const j = await r.json();
        return j.foreground !== 'idle' || Boolean(j.in_flight);
      } catch {
        return true;
      }
    }, baseUrl);
    if (!busy) return { sawUnconfirmed };
    await page.waitForTimeout(250);
  }
  throw new Error('Timed out waiting for ses_main turn-state to settle to idle');
}

async function verifyToolbarAtEdge(
  page: Page,
  marker: string,
  edge: 'top' | 'bottom',
  isTouch: boolean,
) {
  const setup = await page.evaluate(
    ({ markerText, edgeKind, touch }) => {
      const bubbles = Array.from(document.querySelectorAll<HTMLElement>('[data-message-bubble]'));
      const bubble = bubbles.find((b) => (b.textContent || '').includes(markerText));
      if (!bubble) throw new Error(`Message bubble containing ${markerText} not found (bubbles=${bubbles.length})`);

      let scroller: HTMLElement | null = bubble.parentElement;
      while (scroller && scroller !== document.body) {
        const cs = getComputedStyle(scroller);
        if ((cs.overflowY === 'auto' || cs.overflowY === 'scroll') && scroller.scrollHeight > scroller.clientHeight + 20) {
          break;
        }
        scroller = scroller.parentElement;
      }
      if (!scroller || scroller === document.body) {
        throw new Error('Could not find scrollable chat transcript container');
      }

      window.getSelection()?.removeAllRanges();
      const roomBefore = scroller.getBoundingClientRect();
      const bBefore = bubble.getBoundingClientRect();
      if (edgeKind === 'top') {
        const desiredTop = roomBefore.top - 45;
        scroller.scrollTop += bBefore.top - desiredTop;
      } else {
        const desiredBottom = roomBefore.bottom + 45;
        scroller.scrollTop += bBefore.bottom - desiredBottom;
      }

      const room = scroller.getBoundingClientRect();
      const msgRect = bubble.getBoundingClientRect();

      const walker = document.createTreeWalker(bubble, NodeFilter.SHOW_TEXT);
      const textNodes: Text[] = [];
      let n = walker.nextNode();
      while (n) {
        if ((n.textContent || '').trim().length > 5) textNodes.push(n as Text);
        n = walker.nextNode();
      }
      if (textNodes.length === 0) throw new Error(`No text nodes in bubble ${markerText}`);
      const firstNode = textNodes[0];
      const lastNode = textNodes[textNodes.length - 1];
      const range = document.createRange();
      range.setStart(firstNode, 0);
      range.setEnd(lastNode, lastNode.textContent?.length || 1);

      const sel = window.getSelection();
      if (!sel) throw new Error('window.getSelection() returned null');
      sel.removeAllRanges();
      sel.addRange(range);

      document.dispatchEvent(new Event('selectionchange'));
      if (touch) {
        // On touch, selectionchange drives SelectionQuoteToolbar cleanly without synthetic Event('touchend') lacking e.touches.
      } else {
        bubble.dispatchEvent(
          new MouseEvent('mouseup', {
            bubbles: true,
            clientX: Math.round(msgRect.left + Math.min(msgRect.width / 2, 120)),
            clientY: Math.round(edgeKind === 'top' ? room.top + 30 : room.bottom - 30),
          }),
        );
      }

      return {
        room: { top: Math.round(room.top), bottom: Math.round(room.bottom) },
        msgRect: { top: Math.round(msgRect.top), bottom: Math.round(msgRect.bottom) },
      };
    },
    { markerText: marker, edgeKind: edge, touch: isTouch },
  );

  if (edge === 'top') {
    expect(setup.msgRect.top, 'Top-edge message must start behind header (< room.top)').toBeLessThan(setup.room.top);
    expect(setup.msgRect.bottom, 'Top-edge message must extend into visible chat').toBeGreaterThan(setup.room.top + 10);
  } else {
    expect(setup.msgRect.bottom, 'Bottom-edge message must extend behind composer (> room.bottom)').toBeGreaterThan(setup.room.bottom);
    expect(setup.msgRect.top, 'Bottom-edge message must start in visible chat').toBeLessThan(setup.room.bottom - 10);
  }

  const toolbar = page.locator('[role="toolbar"]').first();
  await expect(toolbar).toBeVisible({ timeout: 10_000 });
  await page.waitForTimeout(150);

  const toolbarRect = await toolbar.evaluate((el) => {
    const r = el.getBoundingClientRect();
    return {
      top: Math.round(r.top),
      bottom: Math.round(r.bottom),
      left: Math.round(r.left),
      right: Math.round(r.right),
      width: Math.round(r.width),
      height: Math.round(r.height),
    };
  });

  // #7038 contract: where words run past an edge, the toolbar stays inside the visible chat at that end,
  // and always stays inside the viewport.
  if (edge === 'top') {
    expect(toolbarRect.top, `Top-edge toolbar (${toolbarRect.top}) must stay >= room.top (${setup.room.top})`).toBeGreaterThanOrEqual(setup.room.top - 1);
    expect(toolbarRect.bottom).toBeLessThanOrEqual(setup.room.bottom + 1);
  } else {
    expect(toolbarRect.bottom, `Bottom-edge toolbar (${toolbarRect.bottom}) must stay <= room.bottom (${setup.room.bottom})`).toBeLessThanOrEqual(setup.room.bottom + 1);
    expect(toolbarRect.top, `Bottom-edge toolbar (${toolbarRect.top}) must stay inside viewport (>= 8)`).toBeGreaterThanOrEqual(8);
  }

  return { ...setup, toolbarRect };
}


interface ShotObserverResult {
  marker: string;
  offsetMs: number;
  queueBatchSeen: number;
  zeroAfterSeen: number;
  dupSeen: number;
  undeliveredSeen: number;
  unconfirmedEndedSeen: number;
  maxCount: number;
  takeInMs: number;
  finalCount: number;
}

async function installTurnEndObserver(page: Page, markers: string[]) {
  await page.evaluate((ms) => {
    const w = window as unknown as Record<string, unknown>;
    const prev = w.__rc49Obs as { stop?: () => void } | undefined;
    prev?.stop?.();

    const state: Record<
      string,
      {
        startedAt: number;
        firstSeenAt: number | null;
        settledAt: number | null;
        queueBatchSeen: number;
        zeroAfterSeen: number;
        dupSeen: number;
        undeliveredSeen: number;
        unconfirmedEndedSeen: number;
        maxCount: number;
        lastCount: number;
      }
    > = {};
    const now = performance.now();
    for (const m of ms) {
      state[m] = {
        startedAt: now,
        firstSeenAt: null,
        settledAt: null,
        queueBatchSeen: 0,
        zeroAfterSeen: 0,
        dupSeen: 0,
        undeliveredSeen: 0,
        unconfirmedEndedSeen: 0,
        maxCount: 0,
        lastCount: 0,
      };
    }

    const countOccurrences = (marker: string): number => {
      const main = document.querySelector('main');
      if (!main) return 0;
      // Count text nodes containing marker OUTSIDE the contenteditable composer!
      const walker = document.createTreeWalker(main, NodeFilter.SHOW_TEXT);
      let count = 0;
      let node = walker.nextNode();
      while (node) {
        const txt = node.textContent || '';
        if (txt.includes(marker)) {
          const el = node.parentElement;
          if (el && !el.closest('[contenteditable="true"]')) {
            count += 1;
          }
        }
        node = walker.nextNode();
      }
      return count;
    };

    const sample = () => {
      const hasQueueBatch = Boolean(document.querySelector('[data-queue-batch]'));
      const hasUndelivered = Boolean(document.querySelector('[data-undelivered]'));
      const hasUnconfirmed = Boolean(document.querySelector('[data-unconfirmed-row="true"]'));
      const t = performance.now();
      for (const m of ms) {
        const st = state[m];
        const c = countOccurrences(m);
        st.lastCount = c;
        if (c > st.maxCount) st.maxCount = c;
        if (c >= 1 && st.firstSeenAt === null) st.firstSeenAt = t;
        if (hasQueueBatch) st.queueBatchSeen += 1;
        if (st.firstSeenAt !== null) {
          if (c === 0) st.zeroAfterSeen += 1;
          if (c > 1) st.dupSeen += 1;
        }
        if (hasUndelivered) st.undeliveredSeen += 1;
        if (hasUnconfirmed) st.unconfirmedEndedSeen += 1;
        if (c === 1 && !hasUndelivered && !hasUnconfirmed && st.firstSeenAt !== null && st.settledAt === null) {
          st.settledAt = t;
        }
      }
    };

    const observer = new MutationObserver(() => sample());
    observer.observe(document.body, { childList: true, subtree: true, characterData: true, attributes: true });
    sample();
    w.__rc49Obs = {
      sample,
      read: () => {
        sample();
        return state;
      },
      stop: () => observer.disconnect(),
    };
  }, markers);
}

async function readAndStopTurnEndObserver(page: Page) {
  return page.evaluate(() => {
    const w = window as unknown as Record<string, unknown>;
    const obs = w.__rc49Obs as { read: () => Record<string, any>; stop: () => void } | undefined;
    if (!obs) return {};
    const out = obs.read();
    obs.stop();
    return out;
  });
}

async function getStandinEofSeq(controlUrl: string): Promise<number> {
  const r = await fetch(`${controlUrl}/__control/standin-eof`);
  const j = (await r.json()) as { seq: number };
  return j.seq;
}

async function waitStandinEofAtLeast(controlUrl: string, targetSeq: number, timeoutMs = 15_000): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if ((await getStandinEofSeq(controlUrl)) >= targetSeq) return;
    await new Promise((r) => setTimeout(r, 12));
  }
}

async function runAimedTurnEndShots(
  page: Page,
  baseUrl: string,
  controlUrl: string,
  label: string,
  offsetsMs: number[],
): Promise<ShotObserverResult[]> {
  const results: ShotObserverResult[] = [];
  for (let i = 0; i < offsetsMs.length; i += 1) {
    const offsetMs = offsetsMs[i];
    const t1Msg = `RC49_${label}_T1_${i}`;
    const marker = `RC49_${label}_END_${i}`;
    const prevEof = await getStandinEofSeq(controlUrl);
    await setStandinDelay(controlUrl, 260);
    await clearAndType(page, t1Msg);
    await page.keyboard.press('Enter');

    // Wait for Call #1 EOF (partner answer) while pre-typing `marker` into composer so Enter has ~5ms latency!
    await waitStandinEofAtLeast(controlUrl, prevEof + 1, 15_000);
    await clearAndType(page, marker);
    await installTurnEndObserver(page, [marker]);

    if (offsetMs < 0) {
      // Aim just BEFORE Call #2 (closing slip) finishes
      await page.waitForTimeout(Math.max(20, 220 + offsetMs));
    } else {
      // Wait for Call #2 EOF (`prevEof + 2`, when `loop.py` sets `self._open = False`!) then wait `offsetMs`!
      await waitStandinEofAtLeast(controlUrl, prevEof + 2, 15_000);
      if (offsetMs > 0) await page.waitForTimeout(offsetMs);
    }

    await setStandinDelay(controlUrl, 0);
    await page.keyboard.press('Enter');
    await waitTurnIdle(page, baseUrl, 35_000);
    const snap = await readAndStopTurnEndObserver(page);
    const st = snap[marker];
    const finalCount = await page.locator('main').getByText(marker, { exact: false }).count();
    results.push({
      marker,
      offsetMs,
      queueBatchSeen: st?.queueBatchSeen ?? 0,
      zeroAfterSeen: st?.zeroAfterSeen ?? 0,
      dupSeen: st?.dupSeen ?? 0,
      undeliveredSeen: st?.undeliveredSeen ?? 0,
      unconfirmedEndedSeen: st?.unconfirmedEndedSeen ?? 0,
      maxCount: st?.maxCount ?? 0,
      takeInMs: st && st.firstSeenAt !== null && st.settledAt !== null ? Math.round(st.settledAt - st.firstSeenAt) : 0,
      finalCount,
    });
  }
  return results;
}

async function runBackToBackPairAtTurnEnd(
  page: Page,
  baseUrl: string,
  controlUrl: string,
  label: string,
) {
  const m1 = `RC49_${label}_B2B_A`;
  const m2 = `RC49_${label}_B2B_B`;
  const prevEof = await getStandinEofSeq(controlUrl);
  await setStandinDelay(controlUrl, 300);
  await clearAndType(page, `RC49_${label}_B2B_T1`);
  await page.keyboard.press('Enter');
  await waitStandinEofAtLeast(controlUrl, prevEof + 1, 15_000);
  await clearAndType(page, m1);
  await installTurnEndObserver(page, [m1, m2]);
  await waitStandinEofAtLeast(controlUrl, prevEof + 2, 15_000);
  await page.waitForTimeout(15);
  await setStandinDelay(controlUrl, 0);
  await page.keyboard.press('Enter');
  await clearAndType(page, m2);
  await page.keyboard.press('Enter');
  await waitTurnIdle(page, baseUrl, 40_000);
  const snap = await readAndStopTurnEndObserver(page);
  const c1 = await page.locator('main').getByText(m1, { exact: false }).count();
  const c2 = await page.locator('main').getByText(m2, { exact: false }).count();
  return {
    m1: { ...snap[m1], finalCount: c1 },
    m2: { ...snap[m2], finalCount: c2 },
  };
}

test('rc49 List B Pages (#7057 voices, #7050 turn-end send, #7051 waiting-for, #7047 sidebar long name, #7040/#7043/#7038)', async ({
  browser,
}, testInfo) => {
  test.setTimeout(600_000);
  const engine = testInfo.project.name;
  const pointDir = path.resolve(
    process.cwd(),
    'e2e/.artifacts/rc49-pages-reports',
    engine,
    'rc49-pages',
  );
  const harness = new Rc36Row9ManagedHarness<Rc49Seed>();
  const faults: string[] = [];
  const observations: Record<string, unknown> = {};
  const shots: string[] = [];
  const issues: PageIssueLog = {
    consoleErrors: [],
    proxyDrops: [],
    pageErrors: [],
    httpErrors: [],
    retries: 0,
    draftConflict409s: [],
  };
  let egressSummary: unknown = null;
  let desk: Page | null = null;
  let phone: Page | null = null;
  let sidebarPage: Page | null = null;
  let controlUrl = '';

  try {
    const ready = await harness.start('rc49_pages');
    const seed = ready.seed_meta;
    observations['runtime_info'] = seed.runtime_info;
    observations['partner_live_ready'] = Boolean(seed.partner_live_ready);
    if (process.env.AVIBE_WHEEL_RUN === '1') {
      expect(seed.runtime_info.wheel_run).toBe(true);
      expect(seed.runtime_info.vibe_file).toContain('site-packages');
      expect(seed.runtime_info.ui_dist).toContain('site-packages');
      expect(seed.runtime_info.version).toBe('3.2.15rc49');
    }

    const baseUrl = ready.instances.a.origin;
    controlUrl = ready.control_url;
    const egress: EgressViolation[] = [];
    const allowedHosts = new Set([
      new URL(baseUrl).hostname,
      new URL(ready.idp_origin).hostname,
      '127.0.0.1',
      'localhost',
    ]);

    // =========================================================================
    // Create BOTH Desktop (1440x900) and Phone (390x844, touch) contexts so we can
    // exercise #7057 concurrent 2-device voice choice live!
    // =========================================================================
    const deskCtx = await browser.newContext({
      ignoreHTTPSErrors: true,
      viewport: DESKTOP,
      colorScheme: 'dark',
    });
    await deskCtx.addInitScript(() => {
      try {
        window.localStorage.setItem('vibe-remote-theme', 'dark');
      } catch {
        // ignore
      }
    });
    egress.push(...(await installBrowserLoopbackGuard(deskCtx, allowedHosts)));
    const loginDesk = await deskCtx.newPage();
    await signInPage(loginDesk, baseUrl);
    await loginDesk.close();
    desk = await deskCtx.newPage();
    attachIssueTracker(desk, issues);
    await desk.route('**/*', (route) => route.continue());

    const phoneCtx = await browser.newContext({
      ignoreHTTPSErrors: true,
      viewport: PHONE,
      hasTouch: true,
      isMobile: true,
      colorScheme: 'dark',
    });
    await phoneCtx.addInitScript(() => {
      try {
        window.localStorage.setItem('vibe-remote-theme', 'dark');
      } catch {
        // ignore
      }
    });
    egress.push(...(await installBrowserLoopbackGuard(phoneCtx, allowedHosts)));
    const loginPhone = await phoneCtx.newPage();
    await signInPage(loginPhone, baseUrl);
    await loginPhone.close();
    phone = await phoneCtx.newPage();
    attachIssueTracker(phone, issues);
    await phone.route('**/*', (route) => route.continue());

    // =========================================================================
    // 1. #7057 PARTNER VOICES: tap, stop, choose, persist, AND 2nd device simultaneous choice!
    // =========================================================================
    await gotoWithRetry(desk, `${baseUrl}/agents`, issues);
    const deskAgentVibey = desk.locator('main button, main a', { hasText: /Vibey/i }).first();
    await expect(deskAgentVibey).toBeVisible({ timeout: 25_000 });
    await deskAgentVibey.click();

    const deskVoiceRow = desk.locator('[data-partner-voice]').first();
    await expect(deskVoiceRow).toBeVisible({ timeout: 15_000 });
    await deskVoiceRow.click();

    const deskSheet = desk.locator('[data-voice-sheet]').first();
    await expect(deskSheet).toBeVisible({ timeout: 10_000 });
    await expect(deskSheet.locator('[role="radio"]')).toHaveCount(4, { timeout: 10_000 });
    await expect(deskSheet.locator('[data-voice="longanlingxin_v3.1"]')).toHaveAttribute('aria-checked', 'true');

    // Tap non-default voice (longanhuan_v3.1) -> chooses + saves (PATCH /api/bots/main 200)
    const deskHuanBtn = deskSheet.locator('[data-voice="longanhuan_v3.1"]');
    const patchVoicePromise = desk.waitForResponse(
      (res) => res.url().includes('/api/bots/main') && res.request().method() === 'PATCH',
      { timeout: 15_000 },
    );
    await deskHuanBtn.click();
    const patchVoiceRes = await patchVoicePromise;
    expect(patchVoiceRes.status()).toBe(200);
    await expect(deskHuanBtn).toHaveAttribute('aria-checked', 'true', { timeout: 10_000 });
    const deskStateAfterTap = await deskHuanBtn.getAttribute('data-voice-state');
    await waitAllVisibleImagesLoaded(desk);
    shots.push(await saveShot(desk, pointDir, 'desk-rc49-voice-sheet.png'));

    // If speaking, tap same voice again -> stops cleanly (`data-voice-state="rest"`), remains checked!
    let deskStoppedCleanly: boolean | null = null;
    if (deskStateAfterTap === 'speaking') {
      await deskHuanBtn.click();
      await expect(deskHuanBtn).toHaveAttribute('data-voice-state', 'rest', { timeout: 5_000 });
      await expect(deskHuanBtn).toHaveAttribute('aria-checked', 'true');
      deskStoppedCleanly = true;
    }

    // Close & reopen Desktop sheet -> choice persisted!
    await desk.keyboard.press('Escape');
    await expect(deskSheet).toHaveCount(0, { timeout: 10_000 });
    await deskVoiceRow.click();
    await expect(deskSheet).toBeVisible({ timeout: 10_000 });
    await expect(deskSheet.locator('[data-voice="longanhuan_v3.1"]')).toHaveAttribute('aria-checked', 'true', { timeout: 10_000 });

    // Open Phone on `/agents` -> Vibey -> VoiceSheet (second device simultaneously open!)
    await gotoWithRetry(phone, `${baseUrl}/agents`, issues);
    const phoneAgentVibey = phone.locator('main button, main a', { hasText: /Vibey/i }).first();
    await expect(phoneAgentVibey).toBeVisible({ timeout: 25_000 });
    await phoneAgentVibey.tap();
    const phoneVoiceRow = phone.locator('[data-partner-voice]').first();
    await expect(phoneVoiceRow).toBeVisible({ timeout: 15_000 });
    await phoneVoiceRow.tap();
    const phoneSheet = phone.locator('[data-voice-sheet]').first();
    await expect(phoneSheet).toBeVisible({ timeout: 10_000 });
    await expect(phoneSheet.locator('[data-voice="longanhuan_v3.1"]')).toHaveAttribute('aria-checked', 'true', { timeout: 10_000 });
    await phone.waitForTimeout(450); // let 440ms bottom sheet settle
    await waitAllVisibleImagesLoaded(phone);
    shots.push(await saveShot(phone, pointDir, 'phone-rc49-voice-sheet.png'));

    // CONCURRENT TWO-DEVICE CHOICE: Desktop picks xunanchuan_v3.1 AT THE SAME MOMENT Phone picks longanfengyue_v3.1!
    const deskNanchuan = deskSheet.locator('[data-voice="xunanchuan_v3.1"]');
    const phoneFengyue = phoneSheet.locator('[data-voice="longanfengyue_v3.1"]');
    const deskPatch2 = desk.waitForResponse((r) => r.url().includes('/api/bots/main') && r.request().method() === 'PATCH', { timeout: 15_000 });
    const phonePatch2 = phone.waitForResponse((r) => r.url().includes('/api/bots/main') && r.request().method() === 'PATCH', { timeout: 15_000 });
    await Promise.all([deskNanchuan.click(), phoneFengyue.tap()]);
    const [rDesk2, rPhone2] = await Promise.all([deskPatch2, phonePatch2]);
    expect(rDesk2.status()).toBe(200);
    expect(rPhone2.status()).toBe(200);

    // Wait for BOTH devices to settle to the EXACT SAME checked voice matching GET /api/bots on the server!
    let convergedVoice = '';
    await expect
      .poll(
        async () => {
          const dChecked = await deskSheet.locator('[role="radio"][aria-checked="true"]').getAttribute('data-voice');
          const pChecked = await phoneSheet.locator('[role="radio"][aria-checked="true"]').getAttribute('data-voice');
          const srv = await desk!.evaluate(async (origin) => {
            const res = await fetch(`${origin}/api/bots`, { credentials: 'include' });
            const j = await res.json();
            const main = (j.bots || []).find((b: { handle: string }) => b.handle === 'main');
            return main?.voice || '';
          }, baseUrl);
          if (dChecked && dChecked === pChecked && dChecked === srv && (dChecked === 'xunanchuan_v3.1' || dChecked === 'longanfengyue_v3.1')) {
            convergedVoice = dChecked;
            return true;
          }
          return false;
        },
        { timeout: 15_000, message: 'Desktop and Phone VoiceSheet must converge to identical server voice after simultaneous choice' },
      )
      .toBe(true);

    // Stop playback on Phone if speaking & close both sheets cleanly
    const phoneWinnerBtn = phoneSheet.locator(`[data-voice="${convergedVoice}"]`);
    const phoneStateAfterTap = await phoneWinnerBtn.getAttribute('data-voice-state');
    let phoneStoppedCleanly: boolean | null = null;
    if (phoneStateAfterTap === 'speaking') {
      await phoneWinnerBtn.tap();
      await expect(phoneWinnerBtn).toHaveAttribute('data-voice-state', 'rest', { timeout: 5_000 });
      phoneStoppedCleanly = true;
    }
    await desk.keyboard.press('Escape');
    await expect(deskSheet).toHaveCount(0, { timeout: 10_000 });
    await phone.keyboard.press('Escape');
    await expect(phoneSheet).toHaveCount(0, { timeout: 10_000 });

    observations['partner_voices_7057'] = {
      deskPatchStatus: patchVoiceRes.status(),
      deskStateAfterTap,
      deskStoppedCleanly,
      phoneStateAfterTap,
      phoneStoppedCleanly,
      concurrentDevicesConvergedVoice: convergedVoice,
    };

    // =========================================================================
    // 2. #7051 "Waiting for" on Partner Card + #7040 Matters + #7043/#7054 Contacts Note (Desktop + Phone)
    // =========================================================================
    await desk.locator('aside a[href="/contacts"]').first().click();
    await expect.poll(() => desk!.evaluate(() => window.location.pathname), { timeout: 15_000 }).toBe('/contacts');
    const deskVibeyRow = desk.locator('main a, main button', { hasText: /Vibey/i }).first();
    await expect(deskVibeyRow).toBeVisible({ timeout: 25_000 });
    await deskVibeyRow.click();

    // #7040 Matters
    const deskMatters = desk.locator('[data-partner-matters]').first();
    await expect(deskMatters).toBeVisible({ timeout: 15_000 });
    await expect(deskMatters.locator('[data-partner-matter]')).toHaveCount(5, { timeout: 10_000 });
    const deskMattersText = await deskMatters.innerText();
    for (const forbidden of ['sesabc1234567', 'be5adc4c14', '52673119068', 'trn_abc12345']) {
      expect(deskMattersText).not.toContain(forbidden);
    }
    expect(deskMattersText).toContain('+1-415-555-0192');
    await expect(deskMatters.locator('[data-partner-matter]').filter({ hasText: 'quiet matter' }).locator('button[aria-expanded]')).toHaveCount(0);
    await deskMatters.locator('[data-partner-matters-all]').click();
    await expect(deskMatters.locator('[data-partner-matter]')).toHaveCount(7, { timeout: 10_000 });

    // #7051 Named wait stands FIRST in 'Waiting for' strictly ahead of scheduled Task row!
    const deskNextRow = desk.locator('[data-partner-next]').first();
    await expect(deskNextRow).toBeVisible({ timeout: 15_000 });
    await expect(deskNextRow).toContainText('after helper wheel');
    const waitOrderCheck = await desk.evaluate(() => {
      const nextEl = document.querySelector('[data-partner-next]');
      if (!nextEl) return { foundNext: false, foundTask: false, nextBeforeTask: false };
      const sec = nextEl.closest('section');
      if (!sec) return { foundNext: true, foundTask: false, nextBeforeTask: false };
      const txt = sec.innerText;
      const nextIdx = txt.indexOf('after helper wheel');
      const taskIdx = txt.indexOf('RC49 Daily Scheduled Check');
      return {
        foundNext: nextIdx >= 0,
        foundTask: taskIdx >= 0,
        nextBeforeTask: nextIdx >= 0 && taskIdx >= 0 && nextIdx < taskIdx,
      };
    });
    expect(waitOrderCheck, `Named wait must stand FIRST before scheduled Task: ${JSON.stringify(waitOrderCheck)}`).toMatchObject({
      foundNext: true,
      foundTask: true,
      nextBeforeTask: true,
    });
    const deskNextBtn = deskNextRow.locator('button[aria-expanded]').first();
    await deskNextBtn.click();
    await expect(deskNextBtn).toHaveAttribute('aria-expanded', 'true');
    const expandedNextText = await deskNextRow.innerText();
    expect(expandedNextText).toContain('once wheel is ready');
    expect(expandedNextText).not.toContain('sesabc1234567');
    expect(expandedNextText).not.toContain('be5adc4c14');

    await waitAllVisibleImagesLoaded(desk);
    shots.push(await saveShot(desk, pointDir, 'desk-rc49-partner-card-waits.png'));

    // #7043 + #7054 Contacts Note while adding somebody + partner reads via `vibe who --q`
    const addContactBtn = desk.locator('main').getByRole('button', { name: /^Add$|^添加$/i }).first();
    await expect(addContactBtn).toBeVisible({ timeout: 15_000 });
    await addContactBtn.click();
    const addDlg = desk.locator('[role="dialog"][data-state="open"]').first();
    await expect(addDlg).toBeVisible({ timeout: 10_000 });
    const inputs = addDlg.locator('input');
    await expect(inputs).toHaveCount(3, { timeout: 10_000 });
    await inputs.nth(0).fill('alice.rc49@example.test');
    await inputs.nth(1).fill('Alice RC49');
    await inputs.nth(2).fill('RC49_NOTE_PROOF: prefers morning calls');
    const addFriendPromise = desk.waitForResponse(
      (r) => r.url().includes('/api/mail/friends/add') && r.request().method() === 'POST',
      { timeout: 20_000 },
    );
    await addDlg.getByRole('button', { name: /Add to Contacts|Add|加进通讯录|添加/i }).last().click();
    const addFriendRes = await addFriendPromise;
    expect(addFriendRes.status()).toBe(200);
    await expect(addDlg).toHaveCount(0, { timeout: 10_000 });

    const aliceRow = desk.locator('main a, main button', { hasText: /Alice RC49/i }).first();
    await expect(aliceRow).toBeVisible({ timeout: 15_000 });
    await aliceRow.click();
    await expect(desk.getByText('RC49_NOTE_PROOF: prefers morning calls').first()).toBeVisible({ timeout: 15_000 });

    const whoRes = await fetch(`${controlUrl}/__control/vibe-who-q?q=RC49_NOTE_PROOF`);
    expect(whoRes.status).toBe(200);
    const whoJson = (await whoRes.json()) as { ok: boolean; code: number; stdout: string };
    expect(whoJson.ok).toBe(true);
    expect(whoJson.stdout).toContain('alice.rc49@example.test');
    expect(whoJson.stdout).toContain('RC49_NOTE_PROOF: prefers morning calls');

    // Repeat #7051 Waiting for + #7040 Matters on Phone!
    await openSpaPath(phone, '/contacts');
    const phoneVibeyRow = phone.locator('main a, main button', { hasText: /Vibey/i }).first();
    await expect(phoneVibeyRow).toBeVisible({ timeout: 25_000 });
    await phoneVibeyRow.tap();
    const phoneNextRow = phone.locator('[data-partner-next]').first();
    await expect(phoneNextRow).toBeVisible({ timeout: 15_000 });
    await phoneNextRow.scrollIntoViewIfNeeded();
    await phoneNextRow.locator('button[aria-expanded]').first().tap();
    await expect(phoneNextRow.locator('button[aria-expanded]').first()).toHaveAttribute('aria-expanded', 'true');
    const phoneWaitOrder = await phone.evaluate(() => {
      const nextEl = document.querySelector('[data-partner-next]');
      const sec = nextEl?.closest('section');
      if (!sec) return false;
      const txt = sec.innerText;
      return txt.indexOf('after helper wheel') >= 0 && txt.indexOf('RC49 Daily Scheduled Check') > txt.indexOf('after helper wheel');
    });
    expect(phoneWaitOrder, 'Phone Waiting for must list named wait before Task').toBe(true);
    await waitAllVisibleImagesLoaded(phone);
    shots.push(await saveShot(phone, pointDir, 'phone-rc49-partner-card-waits.png'));

    observations['partner_card_7051_7040_7043'] = {
      waitOrderDesktop: waitOrderCheck,
      waitOrderPhone: phoneWaitOrder,
      noteAddedStatus: addFriendRes.status(),
      whoQueryMatchedNote: true,
    };

    // =========================================================================
    // 3. #7038 CHAT SELECTION TOOLBAR AT BOTH EDGES + #7050 MESSAGE SENT AT TURN END (Desktop + Phone)
    // =========================================================================
    await openSpaPath(desk, '/chat/ses_main');
    await expect(desk.locator('[data-message-bubble]').first()).toBeVisible({ timeout: 25_000 });
    await expect
      .poll(() => desk!.locator('[data-message-bubble]').count(), { timeout: 15_000 })
      .toBeGreaterThanOrEqual(8);

    const deskTopEdge = await verifyToolbarAtEdge(desk, 'RC49_TOP_EDGE_MSG', 'top', false);
    await waitAllVisibleImagesLoaded(desk);
    shots.push(await saveShot(desk, pointDir, 'desk-rc49-toolbar-top-edge.png'));

    const deskBottomEdge = await verifyToolbarAtEdge(desk, 'RC49_BOTTOM_EDGE_MSG', 'bottom', false);
    await waitAllVisibleImagesLoaded(desk);
    shots.push(await saveShot(desk, pointDir, 'desk-rc49-toolbar-bottom-edge.png'));

    // #7050 (UI lead 38061): 10 aimed Turn-end shots + 1 back-to-back pair on Desktop with continuous MutationObserver!
    await desk.evaluate(() => window.getSelection()?.removeAllRanges());
    const deskShots = await runAimedTurnEndShots(desk, baseUrl, controlUrl, 'DESK', [-80, -25, 0, 5, 15, 25, 40, 60, 90, 140]);
    const deskB2B = await runBackToBackPairAtTurnEnd(desk, baseUrl, controlUrl, 'DESK');
    await waitAllVisibleImagesLoaded(desk);
    shots.push(await saveShot(desk, pointDir, 'desk-rc49-turn-end-delivered.png'));

    for (const sh of deskShots) {
      expect(sh.queueBatchSeen, `Desktop shot ${sh.marker} must never show [data-queue-batch]`).toBe(0);
      expect(sh.zeroAfterSeen, `Desktop shot ${sh.marker} must never vanish (0 times) after press`).toBe(0);
      expect(sh.dupSeen, `Desktop shot ${sh.marker} must never appear twice`).toBe(0);
      expect(sh.unconfirmedEndedSeen, `Desktop shot ${sh.marker} must never end unconfirmed`).toBe(0);
      expect(sh.finalCount, `Desktop shot ${sh.marker} must stand once in transcript`).toBe(1);
    }
    expect(deskB2B.m1.queueBatchSeen).toBe(0);
    expect(deskB2B.m2.queueBatchSeen).toBe(0);
    expect(deskB2B.m1.finalCount).toBe(1);
    expect(deskB2B.m2.finalCount).toBe(1);

    // Positive counter-check for [data-queue-batch]: prove our EXACT SAME MutationObserver catches the queue card
    // when a message truly must wait (Helper bot has no model -> real WAITING FOR A MODEL queue)!
    await openSpaPath(desk, `/chat/${seed.helper_session_id}`);
    await expect(desk.locator('[contenteditable="true"]').first()).toBeVisible({ timeout: 20_000 });
    // Message #1 fails with model_supply_refusal ("Select a model") -> puts Helper's queue on hold
    await clearAndType(desk, 'RC49_HELPER_HOLD_1');
    await desk.keyboard.press('Enter');
    await expect(desk.getByText(/Select a model|Interrupted|选择模型/i).first()).toBeVisible({ timeout: 15_000 });
    // Message #2 MUST wait on the held queue -> renders [data-queue-batch="true"] for our exact MutationObserver!
    await installTurnEndObserver(desk, ['RC49_QUEUE_COUNTERCHECK']);
    await clearAndType(desk, 'RC49_QUEUE_COUNTERCHECK');
    await desk.keyboard.press('Enter');
    await expect(desk.locator('[data-queue-batch]').first()).toBeVisible({ timeout: 15_000 });
    const counterSnap = await readAndStopTurnEndObserver(desk);
    const counterQueueBatchSeen = counterSnap['RC49_QUEUE_COUNTERCHECK']?.queueBatchSeen ?? 0;
    expect(counterQueueBatchSeen, 'Positive counter-check: MutationObserver must observe [data-queue-batch]').toBeGreaterThanOrEqual(1);
    await waitAllVisibleImagesLoaded(desk);
    shots.push(await saveShot(desk, pointDir, 'desk-rc49-queue-countercheck.png'));

    // Repeat #7038 toolbar edges + #7050 Turn-end send on Phone!
    await openSpaPath(phone, '/chat/ses_main');
    await expect(phone.locator('[data-message-bubble]').first()).toBeVisible({ timeout: 25_000 });
    await expect
      .poll(() => phone!.locator('[data-message-bubble]').count(), { timeout: 15_000 })
      .toBeGreaterThanOrEqual(8);

    const phoneTopEdge = await verifyToolbarAtEdge(phone, 'RC49_TOP_EDGE_MSG', 'top', true);
    const phoneBottomEdge = await verifyToolbarAtEdge(phone, 'RC49_BOTTOM_EDGE_MSG', 'bottom', true);
    await phone.evaluate(() => window.getSelection()?.removeAllRanges());

    // #7050 (UI lead 38061): 10 more aimed Turn-end shots (total 20) + 1 back-to-back pair (total 2) on Phone!
    const phoneShots = await runAimedTurnEndShots(phone, baseUrl, controlUrl, 'PHONE', [-60, -15, 0, 8, 18, 30, 48, 70, 105, 160]);
    const phoneB2B = await runBackToBackPairAtTurnEnd(phone, baseUrl, controlUrl, 'PHONE');
    await waitAllVisibleImagesLoaded(phone);
    shots.push(await saveShot(phone, pointDir, 'phone-rc49-turn-end-delivered.png'));

    for (const sh of phoneShots) {
      expect(sh.queueBatchSeen, `Phone shot ${sh.marker} must never show [data-queue-batch]`).toBe(0);
      expect(sh.zeroAfterSeen, `Phone shot ${sh.marker} must never vanish (0 times) after press`).toBe(0);
      expect(sh.dupSeen, `Phone shot ${sh.marker} must never appear twice`).toBe(0);
      expect(sh.unconfirmedEndedSeen, `Phone shot ${sh.marker} must never end unconfirmed`).toBe(0);
      expect(sh.finalCount, `Phone shot ${sh.marker} must stand once in transcript`).toBe(1);
    }
    expect(phoneB2B.m1.queueBatchSeen).toBe(0);
    expect(phoneB2B.m2.queueBatchSeen).toBe(0);
    expect(phoneB2B.m1.finalCount).toBe(1);
    expect(phoneB2B.m2.finalCount).toBe(1);

    // Check real SQLite delivery_history_json for genuine `run_closed` refusals (UI lead 38061: >= 3)!
    const deliveryStats = (await (await fetch(`${controlUrl}/__control/rc49-delivery-stats`)).json()) as {
      ok: boolean;
      total_deliveries: number;
      run_closed_count: number;
      run_closed_ids: string[];
    };
    const all20 = [...deskShots, ...phoneShots];
    observations['turn_end_7050'] = {
      aimedShotsTotal: all20.length,
      queueBatchTotal: all20.reduce((a, b) => a + b.queueBatchSeen, 0),
      zeroOrDupTotal: all20.reduce((a, b) => a + b.zeroAfterSeen + b.dupSeen, 0),
      undeliveredTotal: all20.reduce((a, b) => a + b.undeliveredSeen, 0),
      unconfirmedEndedTotal: all20.reduce((a, b) => a + b.unconfirmedEndedSeen, 0),
      maxTakeInMs: Math.max(0, ...all20.map((s) => s.takeInMs)),
      backToBackPairs: { desk: deskB2B, phone: phoneB2B },
      counterCheckQueueBatchSeen: counterQueueBatchSeen,
      deliveryStats,
    };
    expect(
      deliveryStats.run_closed_count,
      `UI lead 38061 requires >= 3 genuine run_closed refusals in delivery history, got ${JSON.stringify(deliveryStats)}`,
    ).toBeGreaterThanOrEqual(3);
    observations['toolbar_7038'] = {
      deskTop: deskTopEdge,
      deskBottom: deskBottomEdge,
      phoneTop: phoneTopEdge,
      phoneBottom: phoneBottomEdge,
    };

    await phoneCtx.close();
    phone = null;
    await deskCtx.close();
    desk = null;

    // =========================================================================
    // 4. #7047 + #7039 DESKTOP SIDEBAR: Long Remote Name Readable Beside Path Tag (880x800)
    // =========================================================================
    const longInstanceName = 'milly-research-and-product-planning-workstation';
    const sidebarCtx = await browser.newContext({
      ignoreHTTPSErrors: true,
      viewport: { width: 880, height: 800 },
      colorScheme: 'dark',
    });
    await sidebarCtx.addInitScript(
      ({ instName, originUrl }) => {
        try {
          window.localStorage.setItem('vibe-remote-theme', 'dark');
        } catch {
          // ignore
        }
        const w = window as unknown as Record<string, unknown>;
        w.__AVIBE_DESKTOP_SHELL__ = true;
        w.__AVIBE_DESKTOP_CLIENT_VERSION__ = 1;
        w.__AVIBE_DESKTOP_CLIENT_STATE__ = {
          version: 1,
          revision: 1,
          generation: 1,
          account: { status: 'signed_in', identity: { id: 'rc49-test', email: 'owner@example.test' }, email: 'owner@example.test', gate: null, methods: [] },
          connection: {
            status: 'remote_connected',
            committed: { kind: 'remote', name: instName, instance_id: 'milly', canonical_origin: originUrl },
            pending: null,
          },
          enrollment: { status: 'paired_this_account', instance_id: 'milly', error_code: null },
          catalog: { status: 'ready', instances: [] },
          local: { name: 'Local Mac', remote_access: 'off', slug: 'local-mac' },
          desktop: {
            version: '3.2.15rc49',
            update: { phase: 'current', latest: null, channel: 'stable', skippedVersion: null, interactive: false },
          },
          instance_update: null,
          consent: null,
          remote_auxiliary: 'disabled_incomplete',
        };

        let currentPath = 'ipv6';
        let seq = 3;
        const listeners: Array<(status: unknown) => void> = [];
        w.__rc49EmitTransport = (nextPath: string) => {
          currentPath = nextPath;
          seq += 1;
          const payload = { preferred: 'direct', sequence: seq, closure: 0, path: currentPath };
          for (const fn of listeners) fn(payload);
        };
        const caps = { direct: 3, directPreference: 2, directMeasure: 1 };
        Object.defineProperty(window, 'avibeNative', {
          configurable: true,
          value: {
            contract: 1,
            platform: 'desktop',
            shellVersion: '3.2.15rc49',
            capabilities: caps,
            call: async (method: string) => {
              if (method === 'app.info') return { contract: 1, platform: 'desktop', shellVersion: '3.2.15rc49', capabilities: caps };
              if (method === 'direct.status') return { preferred: 'direct', sequence: seq, closure: 0, path: currentPath };
              return null;
            },
            on: (event: string, handler: (status: unknown) => void) => {
              if (event === 'direct.transportChanged') listeners.push(handler);
              return () => {};
            },
          },
        });

        // Patch WebSocket.prototype.onmessage (preserving `instanceof WebSocket`!) so websocket-sse-v1
        // connected frames carry `via: "direct"` just like a real Desktop direct-ingress connection.
        const wsDesc = Object.getOwnPropertyDescriptor(WebSocket.prototype, 'onmessage');
        if (wsDesc && wsDesc.set) {
          const origSet = wsDesc.set;
          Object.defineProperty(WebSocket.prototype, 'onmessage', {
            configurable: true,
            enumerable: true,
            get: wsDesc.get,
            set(fn: ((ev: MessageEvent) => void) | null) {
              if (typeof fn !== 'function') {
                origSet.call(this, fn);
                return;
              }
              origSet.call(this, function (this: WebSocket, ev: MessageEvent) {
                if (typeof ev.data === 'string' && ev.data.includes('"via"') && ev.data.includes('"other"')) {
                  const patched = ev.data.replace(/"via"\s*:\s*"other"/g, '"via":"direct"');
                  fn.call(this, new MessageEvent('message', { data: patched, origin: ev.origin }));
                  return;
                }
                fn.call(this, ev);
              });
            },
          });
        }

        const NativeES = window.EventSource;
        class DirectViaEventSource extends NativeES {
          addEventListener(type: string, listener: EventListenerOrEventListenerObject, options?: boolean | AddEventListenerOptions) {
            if (type === 'connected' && typeof listener === 'function') {
              return super.addEventListener(
                type,
                (ev: Event) => {
                  const me = ev as MessageEvent;
                  try {
                    const parsed = JSON.parse(String(me.data || '{}'));
                    parsed.via = 'direct';
                    listener.call(this, new MessageEvent('connected', { data: JSON.stringify(parsed) }));
                    return;
                  } catch {
                    // fall through
                  }
                  listener.call(this, ev);
                },
                options,
              );
            }
            return super.addEventListener(type, listener, options);
          }
        }
        window.EventSource = DirectViaEventSource as unknown as typeof EventSource;
      },
      { instName: longInstanceName, originUrl: baseUrl },
    );
    egress.push(...(await installBrowserLoopbackGuard(sidebarCtx, allowedHosts)));
    const loginSidebar = await sidebarCtx.newPage();
    await signInPage(loginSidebar, baseUrl);
    await loginSidebar.close();

    sidebarPage = await sidebarCtx.newPage();
    attachIssueTracker(sidebarPage, issues);
    await sidebarPage.route('**/*', async (route) => {
      if (route.request().url().includes('/api/session')) {
        const res = await route.fetch();
        await route.fulfill({ response: res, headers: { ...res.headers(), 'x-avibe-via': 'direct' } });
        return;
      }
      await route.continue();
    });

    await gotoWithRetry(sidebarPage, `${baseUrl}/chat/ses_main`, issues);
    const accountTrigger = sidebarPage.locator('aside [data-account-trigger]').first();
    await expect(accountTrigger).toBeVisible({ timeout: 25_000 });
    const accountLabel = accountTrigger.locator('[data-account-label]').first();
    await expect(accountLabel).toContainText(longInstanceName, { timeout: 10_000 });
    const directPill = accountTrigger.getByText(/^Direct$|^直连$/).first();
    await expect(directPill).toBeVisible({ timeout: 15_000 });

    const measureSidebar = async (pillLocator: ReturnType<Page['locator']>) => {
      return sidebarPage!.evaluate((el) => {
        const aside = document.querySelector('aside')!;
        const trigger = aside.querySelector('[data-account-trigger]')!;
        const label = trigger.querySelector('[data-account-label]')!;
        const ver = aside.querySelector('[data-version-chip]');
        const aR = aside.getBoundingClientRect();
        const lR = label.getBoundingClientRect();
        const pR = el.getBoundingClientRect();
        const vR = ver ? ver.getBoundingClientRect() : null;
        return {
          asideRight: Math.round(aR.right),
          labelScrollW: label.scrollWidth,
          labelClientW: label.clientWidth,
          labelTruncated: label.scrollWidth > label.clientWidth,
          labelRect: { left: Math.round(lR.left), right: Math.round(lR.right), width: Math.round(lR.width), height: Math.round(lR.height) },
          pillRect: { left: Math.round(pR.left), right: Math.round(pR.right), width: Math.round(pR.width), height: Math.round(pR.height) },
          verRect: vR ? { left: Math.round(vR.left), right: Math.round(vR.right), width: Math.round(vR.width) } : null,
          hasTitleAttr: trigger.hasAttribute('title') || Boolean(trigger.querySelector('[title]')),
        };
      }, await pillLocator.elementHandle());
    };

    const directGeom = await measureSidebar(directPill);
    expect(directGeom.labelTruncated, 'Long name must truncate cleanly').toBe(true);
    expect(directGeom.labelRect.width, '#7047: long name must stay readable (>= 40px) beside path tag').toBeGreaterThanOrEqual(40);
    expect(directGeom.pillRect.height, 'Direct tag must stay single-line').toBeLessThanOrEqual(24);
    expect(directGeom.pillRect.right).toBeLessThanOrEqual(directGeom.asideRight + 1);
    expect(directGeom.pillRect.left).toBeGreaterThanOrEqual(directGeom.labelRect.right - 1);
    if (directGeom.verRect) {
      expect(directGeom.verRect.right).toBeLessThanOrEqual(directGeom.asideRight + 1);
      expect(directGeom.pillRect.right).toBeLessThanOrEqual(directGeom.verRect.left + 1);
    }
    expect(directGeom.hasTitleAttr).toBe(false);
    await waitAllVisibleImagesLoaded(sidebarPage);
    shots.push(await saveShot(sidebarPage, pointDir, 'desk-rc49-sidebar-direct-long-name.png'));

    await sidebarPage.evaluate(() => {
      (window as unknown as { __rc49EmitTransport: (p: string) => void }).__rc49EmitTransport('relay');
    });
    const relayPill = accountTrigger.getByText(/^Relay$|^中继$/).first();
    await expect(relayPill).toBeVisible({ timeout: 10_000 });
    await expect(accountTrigger.getByText(/^Direct$|^直连$/)).toHaveCount(0);
    const relayGeom = await measureSidebar(relayPill);
    expect(relayGeom.labelRect.width).toBeGreaterThanOrEqual(40);
    expect(relayGeom.pillRect.right).toBeLessThanOrEqual(relayGeom.asideRight + 1);
    await waitAllVisibleImagesLoaded(sidebarPage);
    shots.push(await saveShot(sidebarPage, pointDir, 'desk-rc49-sidebar-relay-long-name.png'));

    observations['sidebar_7047_7039'] = { direct: directGeom, relay: relayGeom };

    await sidebarCtx.close();
    sidebarPage = null;

    const nonGateway409s = issues.httpErrors.filter((e) => JSON.stringify(e).includes('409') && JSON.stringify(e).includes('provenance'));
    observations['non-gateway-provenance-409'] = nonGateway409s.length;
    issues.httpErrors = issues.httpErrors.filter((e) => !(JSON.stringify(e).includes('409') && JSON.stringify(e).includes('provenance')));
    if (nonGateway409s.length > 0) {
      issues.consoleErrors = issues.consoleErrors.filter((e) => !String(e).includes('status of 409'));
    }

    egressSummary = await assertZeroLoopbackViolations(
      harness as unknown as Parameters<typeof assertZeroLoopbackViolations>[0],
      egress,
    );
    if (issues.consoleErrors.length) faults.push(`Console errors: ${issues.consoleErrors.join('; ')}`);
    if (issues.pageErrors.length) faults.push(`Page errors: ${issues.pageErrors.join('; ')}`);
    if (issues.httpErrors.length) faults.push(`HTTP errors: ${issues.httpErrors.join('; ')}`);
    expect(faults).toEqual([]);
  } catch (err) {
    faults.push(`Uncaught error: ${err instanceof Error ? err.message : String(err)}`);
    if (desk) await saveShot(desk, pointDir, 'failure-desk.png').catch(() => {});
    if (phone) await saveShot(phone, pointDir, 'failure-phone.png').catch(() => {});
    if (sidebarPage) await saveShot(sidebarPage, pointDir, 'failure-sidebar.png').catch(() => {});
    await saveDiagnosticBundle(harness, pointDir).catch(() => {});
    throw err;
  } finally {
    if (controlUrl) await setStandinDelay(controlUrl, 0).catch(() => {});
    await writePointReport(pointDir, 'rc49-pages', engine, { faults, issues, observations, shots, egress: egressSummary });
    await harness.stop();
  }
});
