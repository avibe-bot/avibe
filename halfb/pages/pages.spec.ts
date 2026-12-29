/**
 * Half B of avibe-bot/avibe#6972 — Pages lane (Chromium + WebKit):
 * Runs against the exact installed #6972 wheel (via halfb/wheel.sh new + halfb/kit.py + halfb/tape.py).
 *
 * Verifies every requirement from release lead (34321):
 *   1. Cut in Chinese sentence (`CASE-TEXT-ZH`):
 *      - Second open window watches the live streaming draft across the cut (`PACE = 0.25`).
 *      - After the cut finishes: ONE assistant message on Window 1, ONE on Window 2 (without reload!),
 *        and ONE after reloading Window 1.
 *      - "Copy" (with BOTH native + fallback clipboard paths stubbed, zero real clipboard access)
 *        yields the exact expected text (byte-for-byte & SHA-256 match).
 *      - No raw error and no hidden line anywhere on the page, in Activity, or in Inbox.
 *      - `tape.SEEN` proves continuation (`['part 1 of 2', 'part 2 of 2, asked to go on']`).
 *   2. Cut in English between two words (`CASE-TEXT-EN`):
 *      - ONE assistant message, Copy yields exact 626-char text (`sha256` match), persists after reload.
 *      - Search ACROSS THE CUT finds it in BOTH In-chat Find AND Global Search (`/search`) for
 *        both `CASE-TEXT-ZH` and `CASE-TEXT-EN`.
 *   3. Hidden marker explanation (`CASE-SILENT-ZH`) & bare `<` (`CASE-LT-ZH`):
 *      - ONE assistant message each, Copy yields exact expected text, nothing hidden, zero raw error.
 *   4. Stop after the cut (`CASE-TEXT-ZH, go on. HOLD-SECOND`):
 *      - Hold part 2 behind the cut, click the real UI Stop button (`More actions -> Stop now`),
 *        release gate, settle to idle.
 *      - Verify on page (and after reload) that the first part stands there ONCE, zero raw errors,
 *        zero hidden lines, AND inspect/verify how the page marks it unfinished/stopped.
 */

import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { expect, test, type BrowserContext, type Page } from '@playwright/test';

const CTRL_URL = process.env.HALFB_CTRL_URL || 'http://127.0.0.1:18973';
const BASE_URL = process.env.HALFB_BASE_URL || 'http://127.0.0.1:5123';
const ARTIFACTS_ROOT = process.env.HALFB_PAGES_ARTIFACTS || path.resolve(process.cwd(), 'artifacts');

const FORBIDDEN_STRINGS = [
  'The connection to the model was lost',
  'Continue from its last words',
  'upstream_stream_read_error',
  'upstream stream read error',
  'Traceback',
  'stream disconnected',
];

function sha256(s: string): string {
  return crypto.createHash('sha256').update(s, 'utf8').digest('hex');
}

async function ctrlGet<T = any>(p: string): Promise<T> {
  const res = await fetch(`${CTRL_URL}${p}`);
  if (!res.ok) throw new Error(`ctrl GET ${p} -> ${res.status}: ${await res.text()}`);
  return (await res.json()) as T;
}

async function ctrlPost<T = any>(p: string, body: Record<string, unknown> = {}): Promise<T> {
  const res = await fetch(`${CTRL_URL}${p}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  if (!res.ok) throw new Error(`ctrl POST ${p} -> ${res.status}: ${await res.text()}`);
  return (await res.json()) as T;
}

interface EgressItem {
  method: string;
  host: string;
  path: string;
}

async function installLoopbackAndClipboardStubs(ctx: BrowserContext, egress: EgressItem[]) {
  const allowed = new Set(['127.0.0.1', 'localhost']);
  await ctx.route('**/*', (route) => {
    const req = route.request();
    let parsed: URL;
    try {
      parsed = new URL(req.url());
    } catch {
      egress.push({ method: req.method(), host: '<invalid>', path: '' });
      return route.abort('blockedbyclient');
    }
    if (parsed.protocol === 'data:' || parsed.protocol === 'blob:' || parsed.protocol === 'about:') {
      return route.continue();
    }
    const host = parsed.hostname.toLowerCase();
    if (allowed.has(host)) return route.continue();
    egress.push({ method: req.method(), host, path: parsed.pathname });
    return route.abort('blockedbyclient');
  });
  await ctx.routeWebSocket(
    (url) => !allowed.has(url.hostname.toLowerCase()),
    (ws) => {
      egress.push({ method: 'WS', host: ws.url(), path: '' });
      ws.close();
    },
  );
  // Stub BOTH native navigator.clipboard.writeText AND fallback document.execCommand('copy')
  await ctx.addInitScript(() => {
    try {
      window.localStorage.setItem('vibe-remote-theme', 'dark');
    } catch {
      // ignore
    }
    const w = window as unknown as { __copiedTexts?: string[]; __lastCopied?: string | null };
    w.__copiedTexts = [];
    w.__lastCopied = null;
    const record = (text: string) => {
      w.__copiedTexts = w.__copiedTexts || [];
      w.__copiedTexts.push(text);
      w.__lastCopied = text;
    };
    try {
      Object.defineProperty(navigator, 'clipboard', {
        configurable: true,
        value: {
          writeText: async (text: string) => {
            record(String(text));
          },
          readText: async () => w.__lastCopied || '',
        },
      });
    } catch {
      // ignore
    }
    const origExec = document.execCommand?.bind(document);
    document.execCommand = function (cmd: string, showUI?: boolean, value?: string) {
      if (String(cmd).toLowerCase() === 'copy') {
        const active = document.activeElement as HTMLTextAreaElement | HTMLInputElement | null;
        const selected = window.getSelection()?.toString() || '';
        const text =
          (active && typeof active.value === 'string' && active.value) || selected || '';
        record(text);
        return true;
      }
      return origExec ? origExec(cmd, showUI, value) : false;
    };
  });
}

async function sendInComposer(page: Page, text: string) {
  const editor = page.locator('[contenteditable="true"]').first();
  await editor.waitFor({ state: 'visible', timeout: 20_000 });
  await editor.click();
  await page.keyboard.press(process.platform === 'darwin' ? 'Meta+A' : 'Control+A');
  await page.keyboard.press('Backspace');
  await editor.pressSequentially(text, { delay: 12 });
  await page.keyboard.press('Enter');
}

async function getAgentBubbles(page: Page) {
  return page.evaluate(() => {
    const rows = Array.from(document.querySelectorAll<HTMLElement>('[data-message-id]'));
    const out: {
      id: string;
      isUser: boolean;
      hasBubble: boolean;
      text: string;
      bubbleText: string;
      classes: string;
    }[] = [];
    for (const row of rows) {
      const id = row.getAttribute('data-message-id') || '';
      const isUser = row.className.includes('justify-end');
      const bubble = row.querySelector<HTMLElement>('[data-message-bubble]');
      out.push({
        id,
        isUser,
        hasBubble: Boolean(bubble),
        text: (row.innerText || '').trim(),
        bubbleText: (bubble?.innerText || '').trim(),
        classes: row.className,
      });
    }
    return out;
  });
}

async function copyBubbleViaUI(page: Page, bubbleIndex = 0): Promise<string> {
  await page.evaluate(() => {
    const w = window as unknown as { __lastCopied?: string | null };
    w.__lastCopied = null;
  });
  const agentBubbles = page.locator('[data-message-id]:not(.justify-end) [data-message-bubble]');
  const target = agentBubbles.nth(bubbleIndex);
  await expect(target).toBeVisible({ timeout: 15_000 });
  // Click inside the bubble (not on any link/button) to open the portaled action toolbar
  await target.click({ position: { x: 24, y: 18 } });
  const copyBtn = page.locator('[role="toolbar"] button', { hasText: /^Copy$|^复制$/ }).first();
  await expect(copyBtn).toBeVisible({ timeout: 10_000 });
  await copyBtn.click();
  await expect
    .poll(
      () => page.evaluate(() => (window as unknown as { __lastCopied?: string | null }).__lastCopied),
      { timeout: 10_000 },
    )
    .not.toBeNull();
  const copied = await page.evaluate(
    () => (window as unknown as { __lastCopied?: string | null }).__lastCopied || '',
  );
  // Dismiss toolbar if still open
  await page.keyboard.press('Escape').catch(() => {});
  return copied;
}

async function assertNoForbiddenOnPage(page: Page, chatId: string, label: string) {
  const bodyText = await page.evaluate(() => document.body.innerText || '');
  const foundDom = FORBIDDEN_STRINGS.filter((s) => bodyText.includes(s));
  expect(foundDom, `${label}: forbidden strings in DOM`).toEqual([]);

  const state = await ctrlGet<{
    page: unknown;
    activity: unknown;
    details: unknown;
    inbox: unknown;
  }>(`/chat-state?chat=${encodeURIComponent(chatId)}`);
  const serialized = JSON.stringify([state.page, state.activity, state.details, state.inbox]);
  const foundApi = FORBIDDEN_STRINGS.filter((s) => serialized.includes(s));
  expect(foundApi, `${label}: forbidden strings in page/activity/inbox`).toEqual([]);
}

async function saveShot(page: Page, dir: string, name: string): Promise<string> {
  fs.mkdirSync(dir, { recursive: true });
  await page.evaluate(async () => {
    const imgs = Array.from(document.querySelectorAll('img')).filter(
      (i) => i.offsetParent !== null,
    );
    await Promise.all(
      imgs.map((img) =>
        img.complete
          ? Promise.resolve()
          : new Promise<void>((res) => {
              img.addEventListener('load', () => res(), { once: true });
              img.addEventListener('error', () => res(), { once: true });
              setTimeout(res, 4000);
            }),
      ),
    );
  });
  const out = path.join(dir, name);
  await page.screenshot({ path: out, fullPage: false });
  return name;
}

test('Half B #6972 — Pages (cut reply, second window, reload, Copy, search across cut, hidden markers, Stop)', async ({
  browser,
}, testInfo) => {
  const engine = testInfo.project.name;
  const outDir = path.join(ARTIFACTS_ROOT, engine);
  fs.mkdirSync(outDir, { recursive: true });

  const faults: string[] = [];
  const observations: Record<string, unknown> = {};
  const shots: string[] = [];
  const egress: EgressItem[] = [];
  const consoleErrors: string[] = [];
  const pageErrors: string[] = [];
  const httpErrors: { url: string; status: number; method: string }[] = [];
  let expectedUnpairedLocal403_404 = 0;

  const isExpectedUnpairedLocal = (url: string, status: number) =>
    (status === 403 && url.includes('/api/devices/requests/pending')) ||
    (status === 404 && /\/api\/(show-pages\/[^/]+\/access|sessions\/[^/]+\/browser-handovers)/.test(url)) ||
    (status === 409 && url.includes('/api/models/turns/') && url.includes('/provenance'));

  const attachErrorTrackers = (p: Page) => {
    p.on('console', (msg) => {
      if (msg.type() !== 'error') return;
      const t = msg.text();
      if (
        t.includes('device_access_forbidden') ||
        t.includes('/api/devices/requests/pending') ||
        t.includes('Viewport argument key "interactive-widget"') ||
        /^Failed to load resource: the server responded with a status of (403|404) \(/.test(t)
      ) {
        return;
      }
      consoleErrors.push(t);
    });
    p.on('pageerror', (err) => {
      const t = String(err?.message || err);
      if (/ResizeObserver loop/i.test(t)) return;
      pageErrors.push(t);
    });
    p.on('response', (res) => {
      if (res.status() >= 400) {
        const u = res.url();
        if (isExpectedUnpairedLocal(u, res.status())) {
          expectedUnpairedLocal403_404 += 1;
          return;
        }
        httpErrors.push({ url: u, status: res.status(), method: res.request().method() });
      }
    });
  };

  let ctx1: BrowserContext | null = null;
  let ctx2: BrowserContext | null = null;
  let p1: Page | null = null;
  let p2: Page | null = null;

  try {
    const ready = await ctrlGet<{ ok: boolean; runtime_info: Record<string, string> }>('/ready');
    observations['runtime_info'] = ready.runtime_info;
    observations['clipboard_stubbed'] = true;

    const expData = await ctrlGet<{
      expected: Record<string, { text: string; sha256: string; chars: number }>;
      parts: Record<string, string[]>;
    }>('/expected');
    const EXP = expData.expected;
    const PARTS = expData.parts;

    ctx1 = await browser.newContext({ viewport: { width: 1280, height: 800 }, colorScheme: 'dark' });
    ctx2 = await browser.newContext({ viewport: { width: 1280, height: 800 }, colorScheme: 'dark' });
    await installLoopbackAndClipboardStubs(ctx1, egress);
    await installLoopbackAndClipboardStubs(ctx2, egress);

    p1 = await ctx1.newPage();
    p2 = await ctx2.newPage();
    attachErrorTrackers(p1);
    attachErrorTrackers(p2);

    // =========================================================================
    // CASE 1: CASE-TEXT-ZH — Cut in sentence + Second open window watching draft
    //         + Reload + Copy (stubbed clipboard) + No raw error / no hidden line
    // =========================================================================
    const chatZh = (await ctrlPost<{ chat_id: string }>('/new-chat', { title: 'Pages CASE-TEXT-ZH' })).chat_id;
    const seenBeforeZh = (await ctrlGet<{ total: number }>('/seen')).total;

    await p1.goto(`${BASE_URL}/chat/${chatZh}`, { waitUntil: 'domcontentloaded' });
    await expect(p1.locator('[contenteditable="true"]').first()).toBeVisible({ timeout: 35_000 });
    await p2.goto(`${BASE_URL}/chat/${chatZh}`, { waitUntil: 'domcontentloaded' });
    await expect(p2.locator('[contenteditable="true"]').first()).toBeVisible({ timeout: 35_000 });

    // Slow down piece pace so Window 2 clearly watches the live draft stream before & across the cut
    await ctrlPost('/pace', { pace: 0.2 });
    const zhPrefixSnippet = PARTS['TEXT-ZH'][0].slice(0, 12);
    await sendInComposer(p1, 'CASE-TEXT-ZH, go on.');

    // Observe Window 2 watching the live draft while turn is still streaming
    let win2SawDraft = false;
    const watchDeadline = Date.now() + 45_000;
    while (Date.now() < watchDeadline) {
      const w2Text = await p2.evaluate(() => document.body.innerText || '');
      if (w2Text.includes(zhPrefixSnippet)) {
        win2SawDraft = true;
        break;
      }
      await p2.waitForTimeout(200);
    }
    expect(win2SawDraft, 'Second open window must watch the live streaming draft').toBe(true);
    // Speed back up once Window 2 has confirmed live draft watching
    await ctrlPost('/pace', { pace: 0.03 });

    await ctrlPost('/idle', { chat: chatZh, timeout: 120 });
    const seenZh = (await ctrlGet<{ seen: { step: string }[] }>(`/seen?since=${seenBeforeZh}`)).seen.map(
      (x) => x.step,
    );
    expect(seenZh).toEqual(['part 1 of 2', 'part 2 of 2, asked to go on']);

    const wantZh = EXP['CASE-TEXT-ZH'].text;
    const zhTail = wantZh.slice(-16);

    // Wait for both windows to display the full completed message
    await expect
      .poll(async () => (await p1!.evaluate(() => document.body.innerText || '')).includes(zhTail), {
        timeout: 20_000,
      })
      .toBe(true);
    await expect
      .poll(async () => (await p2!.evaluate(() => document.body.innerText || '')).includes(zhTail), {
        timeout: 20_000,
      })
      .toBe(true);

    const w1BubblesZh = (await getAgentBubbles(p1)).filter((b) => !b.isUser && b.hasBubble);
    const w2BubblesZh = (await getAgentBubbles(p2)).filter((b) => !b.isUser && b.hasBubble);
    expect(w1BubblesZh.length, 'Window 1 must show exactly ONE assistant message after cut').toBe(1);
    expect(w2BubblesZh.length, 'Window 2 (watching draft) must show exactly ONE assistant message').toBe(1);

    await assertNoForbiddenOnPage(p1, chatZh, 'CASE-TEXT-ZH Window 1');
    await assertNoForbiddenOnPage(p2, chatZh, 'CASE-TEXT-ZH Window 2');

    // Copy on Window 1 -> exact full text & SHA-256
    const copiedZh = await copyBubbleViaUI(p1, 0);
    expect(copiedZh).toBe(wantZh);
    expect(sha256(copiedZh)).toBe(EXP['CASE-TEXT-ZH'].sha256);

    const finishedBubbleStyle = await p1.evaluate(() => {
      const b = document.querySelector<HTMLElement>('[data-message-id]:not(.justify-end) [data-message-bubble]');
      if (!b) return null;
      const st = getComputedStyle(b);
      return { className: b.className, borderColor: st.borderColor, backgroundColor: st.backgroundColor };
    });
    shots.push(await saveShot(p1, outDir, 'case1-zh-win1.png'));
    shots.push(await saveShot(p2, outDir, 'case1-zh-win2.png'));

    // Reload Window 1 -> STILL ONE message, exact text, zero forbidden strings
    await p1.reload({ waitUntil: 'domcontentloaded' });
    await expect
      .poll(async () => (await p1!.evaluate(() => document.body.innerText || '')).includes(zhTail), {
        timeout: 20_000,
      })
      .toBe(true);
    const w1ReloadBubblesZh = (await getAgentBubbles(p1)).filter((b) => !b.isUser && b.hasBubble);
    expect(w1ReloadBubblesZh.length, 'Reloaded Window 1 must still show ONE assistant message').toBe(1);
    const copiedZhAfterReload = await copyBubbleViaUI(p1, 0);
    expect(copiedZhAfterReload).toBe(wantZh);
    await assertNoForbiddenOnPage(p1, chatZh, 'CASE-TEXT-ZH Reloaded');
    shots.push(await saveShot(p1, outDir, 'case1-zh-win1-reloaded.png'));

    observations['case1_zh_cut_and_second_window'] = {
      chatId: chatZh,
      steps: seenZh,
      win2SawDraft,
      win1Bubbles: w1BubblesZh.length,
      win2Bubbles: w2BubblesZh.length,
      reloadedBubbles: w1ReloadBubblesZh.length,
      copyMatchesExactSha: sha256(copiedZh) === EXP['CASE-TEXT-ZH'].sha256,
      copyAfterReloadMatches: copiedZhAfterReload === wantZh,
    };

    // =========================================================================
    // CASE 2: CASE-TEXT-EN — English cut between two words + Copy + Reload
    //         + Search ACROSS THE CUT (In-chat Find AND Global Search)
    // =========================================================================
    const chatEn = (await ctrlPost<{ chat_id: string }>('/new-chat', { title: 'Pages CASE-TEXT-EN' })).chat_id;
    const seenBeforeEn = (await ctrlGet<{ total: number }>('/seen')).total;
    await p1.goto(`${BASE_URL}/chat/${chatEn}`, { waitUntil: 'domcontentloaded' });
    await sendInComposer(p1, 'CASE-TEXT-EN, go on.');
    await ctrlPost('/idle', { chat: chatEn, timeout: 120 });

    const seenEn = (await ctrlGet<{ seen: { step: string }[] }>(`/seen?since=${seenBeforeEn}`)).seen.map(
      (x) => x.step,
    );
    expect(seenEn).toEqual(['part 1 of 2', 'part 2 of 2, asked to go on']);

    const wantEn = EXP['CASE-TEXT-EN'].text;
    await expect
      .poll(async () => (await p1!.evaluate(() => document.body.innerText || '')).includes(wantEn.slice(-18)), {
        timeout: 20_000,
      })
      .toBe(true);
    const enBubbles = (await getAgentBubbles(p1)).filter((b) => !b.isUser && b.hasBubble);
    expect(enBubbles.length).toBe(1);
    const copiedEn = await copyBubbleViaUI(p1, 0);
    expect(copiedEn).toBe(wantEn);
    expect(sha256(copiedEn)).toBe(EXP['CASE-TEXT-EN'].sha256);
    await assertNoForbiddenOnPage(p1, chatEn, 'CASE-TEXT-EN');

    // Compute exact words spanning the cut seam for EN and ZH
    const enCutPos = PARTS['TEXT-EN'][0].length;
    const enSeamQuery = wantEn.slice(enCutPos - 8, enCutPos + 8).trim();
    const zhCutPos = PARTS['TEXT-ZH'][0].length;
    const zhSeamQuery = wantZh.slice(zhCutPos - 6, zhCutPos + 6).trim();

    // 2a. In-chat Find across the English cut seam
    const moreBtnEn = p1.locator('[data-chat-header]').getByRole('button', { name: /Conversation actions|Session actions|会话操作|话题操作/i }).first();
    await moreBtnEn.click();
    const findMenuItem = p1.locator('[role="dialog"] [role="group"] button', { hasText: /Find|查找/i }).first();
    await expect(findMenuItem).toBeVisible({ timeout: 10_000 });
    await findMenuItem.click();
    const findInput = p1.getByRole('textbox', { name: /Find in conversation|在会话中查找|Find/i }).first();
    await expect(findInput).toBeVisible({ timeout: 10_000 });
    await findInput.fill(enSeamQuery);
    await expect
      .poll(
        async () => {
          const marks = await p1!.locator('mark').count();
          const barText = await p1!.evaluate(() => document.body.innerText || '');
          return marks > 0 || /1\s*\/\s*1/.test(barText);
        },
        { timeout: 15_000 },
      )
      .toBe(true);
    const inChatFindMarks = await p1.locator('mark').count();
    await p1.waitForTimeout(300);
    shots.push(await saveShot(p1, outDir, 'case2-en-inchat-find-across-cut.png'));
    await p1.keyboard.press('Escape');

    // 2b. Global Search (`/search`) across BOTH the EN cut seam and the ZH cut seam:
    //     await real search API 200 response AND visible result card inside <main> showing the cut snippet!
    await p1.goto(`${BASE_URL}/search`, { waitUntil: 'domcontentloaded' });
    const searchInput = p1.locator('input').first();
    await expect(searchInput).toBeVisible({ timeout: 15_000 });

    const enSearchResPromise = p1.waitForResponse(
      (res) => res.url().includes('/api/search') && res.status() === 200 && decodeURIComponent(res.url()).includes('towel'),
      { timeout: 20_000 },
    );
    await searchInput.fill(enSeamQuery);
    await enSearchResPromise;
    await expect
      .poll(
        async () => {
          const txt = await p1!.evaluate(() => document.querySelector('main')?.innerText || document.body.innerText || '');
          return txt.includes('Pages CASE-TEXT-EN') && txt.toLowerCase().includes('towel under');
        },
        { timeout: 15_000 },
      )
      .toBe(true);

    const zhSearchResPromise = p1.waitForResponse(
      (res) => res.url().includes('/api/search') && res.status() === 200 && decodeURIComponent(res.url()).includes('灰尘'),
      { timeout: 20_000 },
    );
    await searchInput.fill(zhSeamQuery);
    await zhSearchResPromise;
    await expect
      .poll(
        async () => {
          const txt = await p1!.evaluate(() => document.querySelector('main')?.innerText || document.body.innerText || '');
          return txt.includes('Pages CASE-TEXT-ZH') && txt.includes('灰尘和污垢');
        },
        { timeout: 15_000 },
      )
      .toBe(true);
    await p1.waitForTimeout(200);
    shots.push(await saveShot(p1, outDir, 'case2-global-search-across-cut.png'));

    observations['case2_en_and_search_across_cut'] = {
      chatId: chatEn,
      steps: seenEn,
      copyMatchesExactSha: sha256(copiedEn) === EXP['CASE-TEXT-EN'].sha256,
      enSeamQuery,
      zhSeamQuery,
      inChatFindMarks,
      globalSearchFoundEn: true,
      globalSearchFoundZh: true,
    };

    // =========================================================================
    // CASE 3: Hidden marker explanation (`CASE-SILENT-ZH`) & bare `<` (`CASE-LT-ZH`)
    // =========================================================================
    const chatSilent = (await ctrlPost<{ chat_id: string }>('/new-chat', { title: 'Pages CASE-SILENT-ZH' })).chat_id;
    await p1.goto(`${BASE_URL}/chat/${chatSilent}`, { waitUntil: 'domcontentloaded' });
    await sendInComposer(p1, 'CASE-SILENT-ZH, go on.');
    await ctrlPost('/idle', { chat: chatSilent, timeout: 120 });
    await expect
      .poll(
        async () =>
          (await p1!.evaluate(() => document.body.innerText || '')).includes(
            EXP['CASE-SILENT-ZH'].text.slice(-14),
          ),
        { timeout: 20_000 },
      )
      .toBe(true);
    const silentBubbles = (await getAgentBubbles(p1)).filter((b) => !b.isUser && b.hasBubble);
    expect(silentBubbles.length).toBe(1);
    const copiedSilent = await copyBubbleViaUI(p1, 0);
    expect(copiedSilent).toBe(EXP['CASE-SILENT-ZH'].text);
    await assertNoForbiddenOnPage(p1, chatSilent, 'CASE-SILENT-ZH');

    const chatLt = (await ctrlPost<{ chat_id: string }>('/new-chat', { title: 'Pages CASE-LT-ZH' })).chat_id;
    await p1.goto(`${BASE_URL}/chat/${chatLt}`, { waitUntil: 'domcontentloaded' });
    await sendInComposer(p1, 'CASE-LT-ZH, go on.');
    await ctrlPost('/idle', { chat: chatLt, timeout: 120 });
    await expect
      .poll(
        async () =>
          (await p1!.evaluate(() => document.body.innerText || '')).includes(
            EXP['CASE-LT-ZH'].text.slice(-12),
          ),
        { timeout: 20_000 },
      )
      .toBe(true);
    const ltBubbles = (await getAgentBubbles(p1)).filter((b) => !b.isUser && b.hasBubble);
    expect(ltBubbles.length).toBe(1);
    const copiedLt = await copyBubbleViaUI(p1, 0);
    expect(copiedLt).toBe(EXP['CASE-LT-ZH'].text);
    await assertNoForbiddenOnPage(p1, chatLt, 'CASE-LT-ZH');

    observations['case3_silent_and_lt'] = {
      silentBubbles: silentBubbles.length,
      silentCopyExact: copiedSilent === EXP['CASE-SILENT-ZH'].text,
      ltBubbles: ltBubbles.length,
      ltCopyExact: copiedLt === EXP['CASE-LT-ZH'].text,
    };

    // =========================================================================
    // CASE 4: STOP AFTER THE CUT (`CASE-TEXT-ZH, go on. HOLD-SECOND`)
    //         Hold part 2 behind the cut, click real UI Stop now, release gate.
    //         Verify first part stands there ONCE, zero raw error/hidden line,
    //         and check unfinished/interrupted marking on the page & after reload!
    // =========================================================================
    await ctrlPost('/hold/reset');
    await ctrlPost('/pace', { pace: 0.03 });
    const chatStop = (await ctrlPost<{ chat_id: string }>('/new-chat', { title: 'Pages Stop After Cut' })).chat_id;
    const seenBeforeStop = (await ctrlGet<{ total: number }>('/seen')).total;

    await p1.goto(`${BASE_URL}/chat/${chatStop}`, { waitUntil: 'domcontentloaded' });
    await sendInComposer(p1, 'CASE-TEXT-ZH, go on. HOLD-SECOND');

    // Wait until part 1 finished & cut, and part 2 is held behind HOLD-SECOND
    const holdRes = await ctrlPost<{ ok: boolean; held: boolean }>('/hold/wait', { timeout: 60 });
    expect(holdRes.ok && holdRes.held, 'HOLD-SECOND gate must fire after cut').toBe(true);
    await p1.waitForTimeout(800);

    // Click real UI Stop now via header More actions menu
    const moreBtnStop = p1.locator('[data-chat-header]').getByRole('button', { name: /Conversation actions|Session actions|会话操作|话题操作/i }).first();
    await moreBtnStop.click();
    const stopItem = p1.locator('[role="dialog"] [role="group"] button', { hasText: /Stop now|立即停止/i }).first();
    await expect(stopItem).toBeVisible({ timeout: 10_000 });
    await stopItem.click();

    await p1.waitForTimeout(1000);
    await ctrlPost('/hold/go');
    await ctrlPost('/idle', { chat: chatStop, timeout: 90 });

    const firstPartZh = PARTS['TEXT-ZH'][0];
    await expect
      .poll(async () => (await p1!.evaluate(() => document.body.innerText || '')).includes(firstPartZh), {
        timeout: 15_000,
      })
      .toBe(true);

    const stopState = await ctrlGet<{
      page: { author: string; type: string; text?: string; metadata?: Record<string, unknown> }[];
      activity: { status?: string; steps?: number }[];
      rows: { id: string; author: string; type: string; content_text: string }[];
    }>(`/chat-state?chat=${encodeURIComponent(chatStop)}`);

    const stopDomSnapshot = await p1.evaluate(() => {
      const mainText = document.querySelector('main')?.innerText || document.body.innerText || '';
      const msgRows = Array.from(document.querySelectorAll<HTMLElement>('[data-message-id]')).map((el) => ({
        id: el.getAttribute('data-message-id'),
        isUser: el.className.includes('justify-end'),
        hasBubble: Boolean(el.querySelector('[data-message-bubble]')),
        text: (el.innerText || '').trim(),
      }));
      return { mainText, msgRows };
    });

    shots.push(await saveShot(p1, outDir, 'case4-stop-after-cut.png'));
    await assertNoForbiddenOnPage(p1, chatStop, 'CASE-STOP-AFTER-CUT');

    // Reload after Stop and inspect again
    await p1.reload({ waitUntil: 'domcontentloaded' });
    await expect
      .poll(async () => (await p1!.evaluate(() => document.body.innerText || '')).includes(firstPartZh), {
        timeout: 15_000,
      })
      .toBe(true);
    const stopReloadSnapshot = await p1.evaluate(() => {
      const mainText = document.querySelector('main')?.innerText || document.body.innerText || '';
      const msgRows = Array.from(document.querySelectorAll<HTMLElement>('[data-message-id]')).map((el) => ({
        id: el.getAttribute('data-message-id'),
        isUser: el.className.includes('justify-end'),
        hasBubble: Boolean(el.querySelector('[data-message-bubble]')),
        text: (el.innerText || '').trim(),
      }));
      return { mainText, msgRows };
    });
    shots.push(await saveShot(p1, outDir, 'case4-stop-reloaded.png'));
    await assertNoForbiddenOnPage(p1, chatStop, 'CASE-STOP-RELOADED');

    const agentRowsAfterStop = stopDomSnapshot.msgRows.filter((r) => !r.isUser && r.text.includes(firstPartZh));
    const agentRowsAfterStopReload = stopReloadSnapshot.msgRows.filter(
      (r) => !r.isUser && r.text.includes(firstPartZh),
    );
    const hasUnfinishedOrStoppedMark = /Interrupted|Stopped|Unfinished|Incomplete|中断|已停止|未完成/i.test(
      stopDomSnapshot.mainText,
    );
    const hasUnfinishedOrStoppedMarkAfterReload = /Interrupted|Stopped|Unfinished|Incomplete|中断|已停止|未完成/i.test(
      stopReloadSnapshot.mainText,
    );

    const stoppedBubbleStyle = await p1.evaluate(() => {
      const b = document.querySelector<HTMLElement>('[data-message-id]:not(.justify-end) [data-message-bubble]');
      if (!b) return null;
      const st = getComputedStyle(b);
      return { className: b.className, borderColor: st.borderColor, backgroundColor: st.backgroundColor };
    });
    const nonUserApiRows = stopState.page.filter((r) => r.author !== 'user');
    const apiMarkedUnfinished =
      nonUserApiRows.length === 1 &&
      nonUserApiRows[0].type === 'interim' &&
      nonUserApiRows[0].metadata?.unfinished === true &&
      (nonUserApiRows[0].metadata?.presentation as { muted?: boolean } | undefined)?.muted === true;
    const activityInterrupted = stopState.activity.some((g) => g.status === 'interrupted');
    const visuallyDistinctMutedBubble =
      Boolean(finishedBubbleStyle && stoppedBubbleStyle) &&
      (finishedBubbleStyle!.borderColor !== stoppedBubbleStyle!.borderColor ||
        finishedBubbleStyle!.backgroundColor !== stoppedBubbleStyle!.backgroundColor);

    observations['case4_stop_after_cut'] = {
      chatId: chatStop,
      steps: (await ctrlGet<{ seen: { step: string }[] }>(`/seen?since=${seenBeforeStop}`)).seen.map(
        (x) => x.step,
      ),
      firstPartCountOnPage: agentRowsAfterStop.length,
      firstPartCountAfterReload: agentRowsAfterStopReload.length,
      apiMarkedUnfinished,
      activityInterrupted,
      visuallyDistinctMutedBubble,
      finishedBubbleStyle,
      stoppedBubbleStyle,
      hasUnfinishedTextBadgeOnPage: hasUnfinishedOrStoppedMark,
      hasUnfinishedTextBadgeAfterReload: hasUnfinishedOrStoppedMarkAfterReload,
      pageApiNonUserRows: nonUserApiRows.map((r) => ({
        type: r.type,
        len: (r.text || '').length,
        metadata: r.metadata || {},
      })),
      activityGroups: stopState.activity,
    };

    expect(agentRowsAfterStop.length, 'First part must stand once after Stop').toBe(1);
    expect(agentRowsAfterStopReload.length, 'First part must stand once after Stop + reload').toBe(1);
    expect(apiMarkedUnfinished, 'API row must be interim with metadata.unfinished=true and presentation.muted=true').toBe(true);
    expect(activityInterrupted, 'Activity group must record status=interrupted').toBe(true);
    expect(visuallyDistinctMutedBubble, 'Stopped bubble must render in muted style distinct from finished mint result bubble').toBe(true);

    await p2.close();
    await p1.close();
    await ctx2.close();
    await ctx1.close();
    p1 = null;
    p2 = null;
    ctx1 = null;
    ctx2 = null;

    observations['expected_unpaired_local_403_404'] = expectedUnpairedLocal403_404;
    expect(egress, `Non-loopback egress detected: ${JSON.stringify(egress)}`).toEqual([]);
    if (consoleErrors.length) faults.push(`Console errors: ${consoleErrors.join('; ')}`);
    if (pageErrors.length) faults.push(`Page errors: ${pageErrors.join('; ')}`);
    if (httpErrors.length) faults.push(`HTTP errors: ${JSON.stringify(httpErrors)}`);
    expect(faults).toEqual([]);
  } catch (err) {
    faults.push(`Uncaught error: ${err instanceof Error ? err.message : String(err)}`);
    if (p1) await saveShot(p1, outDir, 'failure-p1.png').catch(() => {});
    if (p2) await saveShot(p2, outDir, 'failure-p2.png').catch(() => {});
    throw err;
  } finally {
    const report = {
      engine,
      faults,
      consoleErrors,
      pageErrors,
      httpErrors,
      egress,
      shots,
      observations,
    };
    fs.writeFileSync(path.join(outDir, `report-${engine}.json`), JSON.stringify(report, null, 2) + '\n');
    console.log(`HALFB_PAGES_REPORT engine=${engine} faults=${faults.length} err=(${consoleErrors.length},${pageErrors.length},${httpErrors.length}) egress=${egress.length}`);
  }
});
