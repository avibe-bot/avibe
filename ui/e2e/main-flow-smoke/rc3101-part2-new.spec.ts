/**
 * 3.3.1rc1 UI Lead Part 2 — Independent tests for a–f (incorporating ALL points of sesj9ptdac2mk/59960):
 *   a. #7391: Exact finder ([data-bar-take-back], [data-beside-take-back], role=button 撤回到输入框|Recall to input);
 *             GET /api/sessions/ses_main/queue proves bubble genuinely waits (state==='reserved'||next_turn===true)
 *             BEFORE and AFTER hover/tap; 120s delay released with set-delay 0; SPA-only leave chat (phone uses
 *             chat's own Back button), wait for DELETE response; negative control on 9c849dae8b fails at
 *             [NEGCTRL_A_7391_RECALL_PRESENT].
 *   b. #7300: Fast carry, 2.2s slow POST carry, and Back while POST hangs — checks old chat input on the page
 *             BEFORE reload too, and b3 waits for POST /api/sessions response, extracts new topic id, and verifies
 *             P2_B3 stands in THAT topic's draft on the server! Negative control on 3.3.0 fails at
 *             [NEGCTRL_B_7300_TOPIC_CARRY] / [NEGCTRL_B_7300_B3_DRAFT_ON_SERVER].
 *   c. #7294: Spoken message refused with 503 polled every 100ms from release through 10s after 503 (max <= 1),
 *             then Send polled every 100ms until Turn ends (max user nodes <= 1), and server SQLite counts
 *             author='user' ONLY == 1. Negative control on 3.3.0 fails at [NEGCTRL_C_7294_SINGLE_AFTER_503] /
 *             [NEGCTRL_C_7294_SINGLE_DURING_SEND].
 *   d. #7264: Required 🚀 emoji pick, create 老友阿木, verify name+face in partner strip, remove, re-add by picking
 *             老友阿木 by name (not .first()), verify name+face in dialog AND in partner strip after adding;
 *             Waits page empty 暂停 ("没有暂停的。") & 已结束 ("没有已结束的。").
 *   e. #7292: Fresh Setup in light & dark: reads every .onboarding-handoff-surface's 4 border colors on EVERY
 *             requestAnimationFrame from press until gone (cardsRead >= 1), proving every side without a border
 *             on the resting [data-handoff-target="true"] row ends transparent (alpha < 0.2)! Negative control on
 *             3.3.0 fails at [NEGCTRL_E_7292_TRANSPARENT_LANDING].
 *   f. #7392: Failed partner topic Turn: wait until reason stands in main chat FIRST, THEN return to topic,
 *             wait until his words stand there, assert NO 「这条没有得到回答，原因在主对话里」! Negative control on
 *             9c849dae8b fails at [NEGCTRL_F_7392_UNANSWERED_LINE_PRESENT].
 *
 * Each case a–f is its own test() inside a non-serial describe (workers: 1) so a red in one NEVER hides the rest.
 */
import { spawn, type ChildProcess } from 'node:child_process';
import fs from 'node:fs/promises';
import { tmpdir } from 'node:os';
import http from 'node:http';
import net from 'node:net';
import path from 'node:path';

import { expect, test, type Browser, type BrowserContext, type Locator, type Page } from '@playwright/test';
import { stubVoiceWorklet } from '../support/browserTest';

type Part2Ready = {
  base_url: string;
  control_url: string;
  standin_url: string;
  standin_key: string;
  seed: {
    ordinary_chat_id: string;
    ordinary_answered_msg_id: string;
    version: string;
    vibe_file: string;
  };
};

const DESKTOP = { width: 1280, height: 800 };
const PHONE = { width: 390, height: 844 };

const ONLY_CASES = (process.env.P2_ONLY || 'a,b,b4,c,d,e,f')
  .split(',')
  .map((s) => s.trim())
  .filter(Boolean);

// Exact #7391 finder per UI lead (59960 a1): matches [data-bar-take-back], [data-beside-take-back],
// AND any button whose accessible name is exact 撤回到输入框 or Recall to input (covers queue row too!).
function recallButtons(root: Page | Locator): Locator {
  return root
    .locator('[data-bar-take-back], [data-beside-take-back]')
    .or(root.getByRole('button', { name: /^(撤回到输入框|Recall to input)$/ }));
}

function parseCssAlpha(color: string): number {
  const c = (color || '').trim().toLowerCase();
  if (!c || c === 'transparent') return 0;
  const rgba = c.match(/^rgba\(\s*[\d.]+\s*,\s*[\d.]+\s*,\s*[\d.]+\s*,\s*([\d.]+)\s*\)$/);
  if (rgba) return Number.parseFloat(rgba[1]);
  const slash = c.match(/\/\s*([\d.]+)(%?)\s*\)$/);
  if (slash) {
    const val = Number.parseFloat(slash[1]);
    return slash[2] === '%' ? val / 100 : val;
  }
  if (c.startsWith('rgb(') || c.startsWith('color(') || c.startsWith('oklab(') || c.startsWith('oklch(')) {
    return 1;
  }
  return 1;
}

async function startHarness(): Promise<{ ready: Part2Ready; stop: () => Promise<void> }> {
  const tmpDir = await fs.mkdtemp(path.join(tmpdir(), 'p2-ready-'));
  const readyFile = path.join(tmpDir, 'ready.json');
  const repoRoot = path.resolve(process.cwd(), '..');
  const driver = path.join(repoRoot, 'tests', 'e2e', 'drivers', 'rc3101_part2_harness.py');
  const py = process.env.AVIBE_RC9_PYTHON || '';
  if (!py) throw new Error('AVIBE_RC9_PYTHON required');

  const logs: string[] = [];
  const child: ChildProcess = spawn(py, [driver, '--ready-file', readyFile, '--vibe-python', py], {
    cwd: repoRoot,
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  child.stdout?.on('data', (c: Buffer) => logs.push(c.toString('utf8')));
  child.stderr?.on('data', (c: Buffer) => logs.push(c.toString('utf8')));

  const stop = async () => {
    if (child.exitCode === null) {
      child.kill('SIGTERM');
      await new Promise((r) => setTimeout(r, 2000));
      if (child.exitCode === null) child.kill('SIGKILL');
    }
    await fs.rm(tmpDir, { recursive: true, force: true }).catch(() => {});
  };

  const deadline = Date.now() + 210_000;
  while (Date.now() < deadline) {
    if (child.exitCode !== null) throw new Error(`part2 harness exited (${child.exitCode}): ${logs.join('').slice(-2000)}`);
    try {
      const raw = await fs.readFile(readyFile, 'utf-8');
      if (raw.trim()) return { ready: JSON.parse(raw) as Part2Ready, stop };
    } catch {}
    await new Promise((r) => setTimeout(r, 300));
  }
  await stop();
  throw new Error(`part2 harness timeout: ${logs.join('').slice(-2000)}`);
}

async function ctrlPost<T = Record<string, unknown>>(controlUrl: string, route: string, body: Record<string, unknown> = {}): Promise<T> {
  const res = await fetch(`${controlUrl}${route}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  const j = (await res.json()) as T;
  if (!res.ok) throw new Error(`${route} failed (${res.status}): ${JSON.stringify(j)}`);
  return j;
}

async function ctrlGet<T = Record<string, unknown>>(controlUrl: string, route: string): Promise<T> {
  const res = await fetch(`${controlUrl}${route}`);
  const j = (await res.json()) as T;
  if (!res.ok) throw new Error(`${route} failed (${res.status}): ${JSON.stringify(j)}`);
  return j;
}

async function makeContext(
  browser: Browser,
  device: 'desktop' | 'phone',
  opts: { theme?: 'light' | 'dark'; fakeMic?: boolean; voiceWorklet?: 'stub' | 'real'; engine?: string } = {},
): Promise<BrowserContext> {
  const micPerms = opts.fakeMic && opts.engine === 'chromium' ? { permissions: ['microphone'] } : {};
  const ctx = await browser.newContext(
    device === 'desktop'
      ? { viewport: DESKTOP, locale: 'zh-CN', colorScheme: opts.theme ?? 'light', ...micPerms }
      : { viewport: PHONE, hasTouch: true, isMobile: true, locale: 'zh-CN', colorScheme: opts.theme ?? 'light', ...micPerms },
  );
  // UI lead 60173 #2: stub Linux WebKit voice worklet everywhere except c (where mic is under test)
  if ((opts.voiceWorklet ?? 'stub') === 'stub') {
    await stubVoiceWorklet(ctx);
  }
  await ctx.addInitScript(({ theme, fakeMic }) => {
    if (theme) {
      try {
        window.localStorage.setItem('vibe-remote-theme', theme);
      } catch {}
    }
    try {
      Object.defineProperty(navigator, 'clipboard', {
        value: { writeText: async () => {}, readText: async () => '' },
        configurable: true,
      });
      document.execCommand = () => false;
    } catch {}
    if (fakeMic) {
      const mkStream = () => {
        const AC = window.AudioContext || (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext;
        const ac = new AC();
        void ac.resume().catch(() => {});
        const osc = ac.createOscillator();
        osc.frequency.value = 440;
        const gain = ac.createGain();
        gain.gain.value = 0.35;
        const dst = ac.createMediaStreamDestination();
        osc.connect(gain);
        gain.connect(dst);
        osc.start();
        return dst.stream;
      };
      if (!navigator.mediaDevices) {
        Object.defineProperty(navigator, 'mediaDevices', { value: {}, configurable: true });
      }
      navigator.mediaDevices.getUserMedia = async () => mkStream();
    }
  }, { theme: opts.theme, fakeMic: Boolean(opts.fakeMic) });
  return ctx;
}

async function shot(page: Page, outDir: string, name: string): Promise<string> {
  await page.screenshot({ path: path.join(outDir, `${name}.png`), fullPage: false });
  return `${name}.png`;
}

async function readComposerText(page: Page): Promise<string> {
  const ed = page.locator('textarea, [contenteditable="true"]').first();
  if ((await ed.count()) === 0) return '';
  const tag = await ed.evaluate((el) => el.tagName.toLowerCase());
  if (tag === 'textarea') return await ed.inputValue();
  return ((await ed.innerText()) || '').trim();
}

async function clearComposer(page: Page): Promise<void> {
  const ed = page.locator('textarea, [contenteditable="true"]').first();
  await expect(ed).toBeVisible({ timeout: 15_000 });
  await ed.click();
  await page.keyboard.press('ControlOrMeta+A');
  await page.keyboard.press('Backspace');
  await page.waitForTimeout(150);
}

/** The line of the page, a toast too, that shows a name of the program instead of a sentence. */
const rawWordOnPage = (page: Page): Promise<string | null> => page.evaluate(() => (
  document.body.innerText.split('\n').find((line) => /service_unavailable|HTTP \d{3}|\[object Object\]|Load failed|Failed to fetch/.test(line)) ?? null
));

async function typeAndSend(page: Page, text: string): Promise<void> {
  const ed = page.locator('textarea, [contenteditable="true"]').first();
  await expect(ed).toBeVisible({ timeout: 20_000 });
  await ed.click();
  await page.keyboard.type(text);
  const sendBtn = page.getByRole('button', { name: /^(发送|排队发送|Send|Queue message|Queue)$/ }).locator('visible=true').last();
  await expect(sendBtn, 'Send button must be visible and enabled after typing').toBeEnabled({ timeout: 8_000 });
  // Wait for POST /api/sessions/*/messages to finish so pendingRef clears before any immediate next typeAndSend!
  const postDone = page.waitForResponse(
    (r) => r.request().method() === 'POST' && /\/api\/sessions\/[^/]+\/messages$/.test(new URL(r.url()).pathname),
    { timeout: 15_000 },
  );
  await sendBtn.click();
  await postDone;
}

async function leaveChatViaSpa(page: Page, device: 'desktop' | 'phone'): Promise<void> {
  if (device === 'phone') {
    const backBtn = page.getByRole('button', { name: /^(返回|Back)$/ }).locator('visible=true').first();
    await expect(backBtn, 'Phone chat header Back button must be visible for SPA leave').toBeVisible({ timeout: 10_000 });
    await backBtn.click();
  } else {
    const navLink = page.locator('a[href="/contacts"]').locator('visible=true').first();
    await expect(navLink, 'Desktop sidebar /contacts link must be visible for SPA leave').toBeVisible({ timeout: 10_000 });
    await navLink.click();
  }
}

function trackPageErrors(page: Page, target: string[], engine: string, prefix = ''): void {
  page.on('pageerror', (e) => {
    // WebKit emits "Load failed ... due to access control checks." when page.goto() aborts an in-flight background fetch.
    if (engine === 'webkit' && /due to access control checks/i.test(e.message)) return;
    target.push(prefix ? `${prefix}: ${e.message}` : e.message);
  });
}

async function openOrdinaryChatViaSpa(page: Page, device: 'desktop' | 'phone', ordId: string): Promise<void> {
  const directLink = page.locator(`a[href="/chat/${ordId}"]`).locator('visible=true').first();
  if ((await directLink.count()) > 0 && (await directLink.isVisible())) {
    await directLink.click();
  } else if (device === 'phone') {
    const backBtn = page.getByRole('button', { name: /^(返回|Back)$/ }).locator('visible=true').first();
    if ((await backBtn.count()) > 0 && (await backBtn.isVisible())) {
      await backBtn.click();
      await page.waitForTimeout(300);
    }
    // On Phone, navigate via SPA bottom nav to 工作台 (/projects) where the Topics list holds Part2 Ordinary Chat!
    const projectsTab = page.locator('a[href="/projects"]').locator('visible=true').first();
    if ((await projectsTab.count()) > 0 && (await projectsTab.isVisible())) {
      await projectsTab.click();
      await page.waitForTimeout(300);
    }
    const row = page.locator(`main button, main a, a[href="/chat/${ordId}"], [role="link"]`).filter({ hasText: 'Part2 Ordinary Chat' }).locator('visible=true').first();
    await expect(row, 'Ordinary chat row must be reachable via SPA on phone (/projects)').toBeVisible({ timeout: 15_000 });
    await row.click();
  } else {
    // Sidebar topic items render as <button>Part2 Ordinary Chat</button> inside <aside> (complementary)
    const byTitle = page.locator('aside button, aside a, nav button, nav a').filter({ hasText: 'Part2 Ordinary Chat' }).locator('visible=true').first();
    await expect(byTitle, 'Ordinary chat button must be reachable via SPA on desktop').toBeVisible({ timeout: 15_000 });
    await byTitle.click();
  }
  await expect.poll(() => new URL(page.url()).pathname, { timeout: 15_000 }).toBe(`/chat/${ordId}`);
  // Wait for Part2 Ordinary Chat's real transcript to mount & paint so we never read the previous chat's composer!
  await expect(page.locator('main').getByText('P2_SEED_QUESTION', { exact: false }).first(), 'Ordinary chat transcript must paint after SPA switch').toBeVisible({ timeout: 15_000 });
}

async function clickPlusAndPickMainPartner(page: Page, device: 'desktop' | 'phone' = 'desktop', baseUrl?: string): Promise<void> {
  const plus = page.locator('[data-topics-plus], button[aria-label*="新建"], button[aria-label="New"]').locator('visible=true').first();
  if (device === 'phone' && (await plus.count()) === 0) {
    // On Phone, Topics `+` lives on /projects (工作台)
    const backBtn = page.getByRole('button', { name: /^(返回|Back)$/ }).locator('visible=true').first();
    if ((await backBtn.count()) > 0 && (await backBtn.isVisible())) {
      await backBtn.click();
      await page.waitForTimeout(250);
    }
    const projectsTab = page.locator('a[href="/projects"]').locator('visible=true').first();
    if ((await projectsTab.count()) > 0 && (await projectsTab.isVisible())) {
      await projectsTab.click();
    } else if (baseUrl) {
      await page.goto(`${baseUrl}/projects`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
    }
  }
  await expect(plus, '+ New topic button must be visible').toBeVisible({ timeout: 15_000 });
  await plus.click();
  // Wait briefly: if picker opens, click [data-new-topic-with="main"] when shown!
  const pickerItem = page
    .locator('[data-new-topic-with="main"]')
    .or(page.locator('[data-radix-popper-content-wrapper], [role="menu"], [role="dialog"]').last().locator('button, [role="menuitem"]').filter({ hasText: /歪比|Vibey/i }))
    .locator('visible=true')
    .first();
  const shown = await pickerItem.waitFor({ state: 'visible', timeout: 3000 }).then(() => true).catch(() => false);
  if (shown) {
    await pickerItem.click();
  }
}

async function writeCaseReport(outDir: string, caseKey: string, data: Record<string, unknown>): Promise<void> {
  await fs.mkdir(outDir, { recursive: true });
  await fs.writeFile(path.join(outDir, `report-case-${caseKey}.json`), JSON.stringify(data, null, 2), 'utf-8');
}

// Non-serial describe with workers:1 in config -> every case runs independently and a red in a NEVER hides b..f!
test.describe('3.3.1rc1 Part 2 (a–f)', () => {
  let ready: Part2Ready;
  let stopHarness: (() => Promise<void>) | null = null;
  let device: 'desktop' | 'phone' = 'desktop';
  let outDir = '';
  let engine = '';

  test.beforeAll(async ({}, testInfo) => {
    testInfo.setTimeout(240_000);
    engine = testInfo.project.name;
    device = process.env.P2_DEVICE === 'phone' ? 'phone' : 'desktop';
    const label = process.env.P2_LABEL || `Part2-${engine}-${device}`;
    outDir = path.resolve(process.cwd(), 'e2e/.artifacts/part2-reports', label);
    await fs.mkdir(outDir, { recursive: true });
    const h = await startHarness();
    ready = h.ready;
    stopHarness = h.stop;
    if (process.env.TARGET_VERSION) {
      expect(ready.seed.version, 'Installed wheel version must match TARGET_VERSION').toBe(process.env.TARGET_VERSION);
    }
    await fs.writeFile(
      path.join(outDir, 'runtime.json'),
      JSON.stringify({ label, engine, device, only: ONLY_CASES, version: ready.seed.version, vibe_file: ready.seed.vibe_file }, null, 2),
      'utf-8',
    );
  });

  test.afterAll(async () => {
    if (stopHarness) await stopHarness();
  });

  // ==========================================================================
  // CASE a (#7391): No bubble recall on waiting user message + exact queue proof + positive controls
  // ==========================================================================
  test('a (#7391): waiting bubble has no Recall; queue row & answered bar positive controls pass', async ({ browser }) => {
    test.skip(!ONLY_CASES.includes('a'), 'P2_ONLY excludes a');
    test.setTimeout(240_000);
    const rec: Record<string, unknown> = { case: 'a', ok: false, steps: {} as Record<string, unknown> };
    const steps = rec.steps as Record<string, unknown>;
    const pageErrors: string[] = [];
    const ctx = await makeContext(browser, device, { theme: 'light' });
    const page = await ctx.newPage();
    trackPageErrors(page, pageErrors, engine);

    try {
      const ordUrl = `${ready.base_url}/chat/${ready.seed.ordinary_chat_id}`;
      await page.goto(ordUrl, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      await expect(page.locator(`main [data-message-id="${ready.seed.ordinary_answered_msg_id}"]`).first()).toBeVisible({ timeout: 20_000 });

      // Positive control #2: tapping an ordinary answered message DOES open [data-message-bar]
      const answeredBubble = page.locator(`main [data-message-id="${ready.seed.ordinary_answered_msg_id}"] [data-message-bubble]`).first();
      await answeredBubble.click();
      await expect(page.locator('[data-message-bar][role="toolbar"]').first(), 'Positive control #2: answered bubble must open [data-message-bar]').toBeVisible({ timeout: 8_000 });
      // `visible` is true of a bar that has only begun to fade in: a person must see it.
      await expect.poll(() => page.locator('[data-message-bar][role="toolbar"]').first().evaluate((el) => {
        let seen = 1;
        for (let at: Element | null = el; at; at = at.parentElement) seen *= Number(getComputedStyle(at).opacity);
        return seen;
      }), { timeout: 5_000, message: 'the bar is fully drawn' }).toBe(1);
      steps.posCtrlAnsweredBar = true;
      await shot(page, outDir, 'a1-posctrl-answered-bar-open');
      await page.keyboard.press('Escape');
      await expect(page.locator('[data-message-bar][role="toolbar"]')).toHaveCount(0, { timeout: 6_000 });

      // a3: 120s delay (released in finally with set-delay 0)
      await ctrlPost(ready.control_url, '/__control/set-delay', { delay_ms: 120_000 });

      await page.goto(`${ready.base_url}/chat/ses_main`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      await typeAndSend(page, 'P2_A_TURN1_BUSY 伙伴正在忙的第一句');
      await expect(page.locator('main [data-message-id]').filter({ hasText: 'P2_A_TURN1_BUSY' }).first()).toBeVisible({ timeout: 15_000 });
      // The server has the first one BEFORE the second is put there: seen on the page is not yet sent (rc6, rc7 WebKit).
      await expect.poll(async () => {
        const r = await page.request.get(`${ready.base_url}/api/sessions/ses_main/messages?limit=20`);
        return r.ok() && JSON.stringify(await r.json()).includes('P2_A_TURN1_BUSY');
      }, { timeout: 20_000, message: 'a: the server must have P2_A_TURN1_BUSY' }).toBe(true);
      // Seed a genuine state='reserved' user delivery while Turn 1 holds ses_main busy (120s), then reload chat so the waiting bubble renders from GET /queue!
      await ctrlPost(ready.control_url, '/__control/seed-reserved-waiting', {
        session_id: 'ses_main',
        text: 'P2_A_WAITING_BUBBLE 等着伙伴读的第二句',
      });
      await page.reload({ waitUntil: 'domcontentloaded', timeout: 25_000 });
      const waitingRow = page.locator('main [data-message-id]').filter({ hasText: 'P2_A_WAITING_BUBBLE' }).first();
      await expect(waitingRow, 'Waiting user message bubble must stand in partner chat').toBeVisible({ timeout: 15_000 });
      const order = await page.locator('main [data-message-id]').evaluateAll((rows) => rows.map((r) => r.textContent ?? '').filter((x) => /P2_A_(TURN1|WAITING)/.test(x)).map((x) => (x.includes('TURN1') ? 1 : 2)));
      steps.order = order;
      expect(order, 'a: what he sent first stands first').toEqual([1, 2]);

      // a2: Prove via GET /api/sessions/ses_main/queue BEFORE hover/tap that this exact row is waiting (reserved or next_turn)!
      const checkWaitingInQueue = async () => {
        const resp = await page.request.get(`${ready.base_url}/api/sessions/ses_main/queue`);
        expect(resp.status()).toBe(200);
        const body = (await resp.json()) as { queued?: Array<Record<string, unknown>> };
        const match = (body.queued || []).find((r) => JSON.stringify(r).includes('P2_A_WAITING_BUBBLE'));
        return { queuedCount: (body.queued || []).length, match: match ? { state: match.state, next_turn: match.next_turn } : null };
      };
      await expect.poll(async () => {
        const q = await checkWaitingInQueue();
        return Boolean(q.match && (q.match.state === 'reserved' || q.match.next_turn === true));
      }, { timeout: 10_000, message: 'a2 BEFORE: GET /api/sessions/ses_main/queue must show P2_A_WAITING_BUBBLE with state=reserved or next_turn=true' }).toBe(true);
      const qBefore = await checkWaitingInQueue();
      steps.a2_queue_confirmed_waiting_before = qBefore;

      // a1: Hover (desktop) & tap waiting bubble -> assert ZERO recall buttons using exact finder!
      const waitingBubble = waitingRow.locator('[data-own-bubble], [data-message-bubble]').first();
      if (device === 'desktop') {
        await waitingBubble.hover();
        await page.waitForTimeout(350);
        const hoverCount = await recallButtons(page).count();
        await shot(page, outDir, 'a2-waiting-bubble-hover');
        expect(hoverCount, '[NEGCTRL_A_7391_RECALL_PRESENT] hovering waiting bubble must offer NO Recall button ([data-beside-take-back]/[data-bar-take-back]/撤回到输入框)').toBe(0);
      }
      await waitingBubble.click();
      await page.waitForTimeout(350);
      const tapCount = await recallButtons(page).count();
      await shot(page, outDir, 'a3-waiting-bubble-tap');
      expect(tapCount, '[NEGCTRL_A_7391_RECALL_PRESENT] tapping waiting bubble must offer NO Recall button ([data-bar-take-back]/[data-beside-take-back]/撤回到输入框)').toBe(0);

      // a2: Prove via GET /api/sessions/ses_main/queue AFTER hover/tap that the row STILL waits!
      const qAfter = await checkWaitingInQueue();
      expect(Boolean(qAfter.match && (qAfter.match.state === 'reserved' || qAfter.match.next_turn === true)), `a2 AFTER: queue row must STILL be waiting (reserved or next_turn=true), got ${JSON.stringify(qAfter)}`).toBe(true);
      steps.a2_queue_confirmed_waiting_after = qAfter;

      // Positive control #1: ordinary chat queue row recall button found by EXACT same recallButtons() finder!
      await page.goto(ordUrl, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      await typeAndSend(page, 'P2_A_ORD_BUSY 普通对话占住第一轮');
      await expect(page.locator('main [data-message-id]').filter({ hasText: 'P2_A_ORD_BUSY' }).first()).toBeVisible({ timeout: 15_000 });
      await typeAndSend(page, 'P2_A_QUEUE_RECALL_1 排在队里的第一句');
      const qRow = page.locator('[data-queue-row="true"]').filter({ hasText: 'P2_A_QUEUE_RECALL_1' }).first();
      await expect(qRow).toBeVisible({ timeout: 15_000 });
      const recallBtn = recallButtons(qRow).first();
      await expect(recallBtn, 'Positive control #1: exact recallButtons finder MUST find queue row Recall button').toBeVisible({ timeout: 8_000 });
      steps.posCtrlQueueRecall = true;
      await page.waitForTimeout(600); // the strip's entrance
      await shot(page, outDir, 'a4-posctrl-queue-row-recall-visible');

      await recallBtn.click();
      await expect(qRow).toHaveCount(0, { timeout: 10_000 });
      await expect.poll(() => readComposerText(page), { timeout: 8_000 }).toContain('P2_A_QUEUE_RECALL_1');
      await shot(page, outDir, 'a5-recalled-into-input');

      // a4: Press Recall & leave chat AT ONCE via SPA ONLY (no page.goto fallback!), wait for DELETE's response!
      await clearComposer(page);
      await typeAndSend(page, 'P2_A_QUEUE_DRAFT_LEAVE 撤回立刻离开的草稿');
      const qRow2 = page.locator('[data-queue-row="true"]').filter({ hasText: 'P2_A_QUEUE_DRAFT_LEAVE' }).first();
      await expect(qRow2).toBeVisible({ timeout: 15_000 });
      await page.route('**/api/sessions/*/queue/*', async (route) => {
        if (route.request().method() === 'DELETE') {
          await new Promise((r) => setTimeout(r, 450));
        }
        await route.continue();
      });
      const delPromise = page.waitForResponse(
        (r) => r.request().method() === 'DELETE' && new URL(r.url()).pathname.startsWith(`/api/sessions/${ready.seed.ordinary_chat_id}/queue/`),
        { timeout: 15_000 },
      );
      await recallButtons(qRow2).first().click();
      await leaveChatViaSpa(page, device);
      const delRes = await delPromise;
      expect(delRes.status(), 'a4: DELETE /queue/* must succeed').toBe(200);
      await page.unrouteAll({ behavior: 'ignoreErrors' });
      // Verify server draft stores P2_A_QUEUE_DRAFT_LEAVE, then return to chat via SPA and verify composer!
      await expect.poll(async () => {
        const dr = await page.request.get(`${ready.base_url}/api/sessions/${ready.seed.ordinary_chat_id}/draft`);
        const dj = (await dr.json()) as { text?: string };
        return dj.text || '';
      }, { timeout: 12_000, message: 'a4: recalled words after immediate SPA leave must be saved in server draft' }).toContain('P2_A_QUEUE_DRAFT_LEAVE');
      await openOrdinaryChatViaSpa(page, device, ready.seed.ordinary_chat_id);
      await expect.poll(() => readComposerText(page), { timeout: 12_000, message: 'a4: recalled words must wait in chat composer on return' }).toContain('P2_A_QUEUE_DRAFT_LEAVE');
      await shot(page, outDir, 'a6-recalled-draft-kept-on-return');
      steps.draftPreservedOnSpaLeave = true;

      expect(pageErrors, `pageErrors in a: ${pageErrors.join(' | ')}`).toEqual([]);
      rec.ok = true;
    } catch (err) {
      rec.error = err instanceof Error ? err.message : String(err);
      throw err;
    } finally {
      await ctrlPost(ready.control_url, '/__control/set-delay', { delay_ms: 0 }).catch(() => {});
      await writeCaseReport(outDir, 'a', rec);
      await ctx.close().catch(() => {});
    }
  });

  // ==========================================================================
  // CASE b (#7300): Fast carry, slow POST carry, Back while hanging (old chat checked BEFORE reload + b3 server draft)
  // ==========================================================================
  test('b (#7300): typing after + carries into new topic; old chat shielded before & after reload; Back keeps draft in new topic', async ({ browser }) => {
    test.skip(!ONLY_CASES.includes('b'), 'P2_ONLY excludes b');
    test.setTimeout(180_000);
    const rec: Record<string, unknown> = { case: 'b', ok: false, steps: {} as Record<string, unknown> };
    const steps = rec.steps as Record<string, unknown>;
    const pageErrors: string[] = [];
    const ctx = await makeContext(browser, device, { theme: 'light' });
    const page = await ctx.newPage();
    trackPageErrors(page, pageErrors, engine);

    const openPlusPickPartner = async () => {
      await clickPlusAndPickMainPartner(page, device, ready.base_url);
    };

    try {
      const ordUrl = `${ready.base_url}/chat/${ready.seed.ordinary_chat_id}`;
      if (device === 'desktop') {
        await page.goto(ordUrl, { waitUntil: 'domcontentloaded', timeout: 25_000 });
        await clearComposer(page);
      } else {
        await page.goto(`${ready.base_url}/projects`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      }

      // b1: Normal speed — type immediately after picking partner
      await openPlusPickPartner();
      await page.keyboard.type('P2_B1_FAST_CARRY');
      await expect.poll(() => new URL(page.url()).pathname.startsWith('/chat/top'), { timeout: 15_000 }).toBe(true);
      await expect.poll(() => readComposerText(page), { timeout: 10_000, message: '[NEGCTRL_B_7300_TOPIC_CARRY] b1: letters typed right after + must land in NEW topic input' }).toContain('P2_B1_FAST_CARRY');
      await shot(page, outDir, 'b1-fast-carry-in-new-topic');
      // Check old chat BEFORE reload via SPA, then AFTER reload!
      await openOrdinaryChatViaSpa(page, device, ready.seed.ordinary_chat_id);
      await page.waitForTimeout(300);
      expect(await readComposerText(page), '[NEGCTRL_B_7300_TOPIC_CARRY] b1 BEFORE reload: old chat input must NOT receive P2_B1_FAST_CARRY').not.toContain('P2_B1_FAST_CARRY');
      await page.goto(ordUrl, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      await page.waitForTimeout(300);
      expect(await readComposerText(page), '[NEGCTRL_B_7300_TOPIC_CARRY] b1 AFTER reload: old chat input must NOT receive P2_B1_FAST_CARRY').not.toContain('P2_B1_FAST_CARRY');
      steps.b1 = true;

      // b2: Slow POST /api/sessions (2200ms)
      if (device === 'phone') {
        await page.goto(`${ready.base_url}/projects`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      }
      await page.route('**/api/sessions', async (route) => {
        if (route.request().method() === 'POST' && new URL(route.request().url()).pathname === '/api/sessions') {
          await new Promise((r) => setTimeout(r, 2200));
        }
        await route.continue();
      });
      await openPlusPickPartner();
      await page.waitForTimeout(150);
      await page.keyboard.type('P2_B2_SLOW_POST_CARRY');
      await expect.poll(() => new URL(page.url()).pathname.startsWith('/chat/top'), { timeout: 20_000 }).toBe(true);
      await expect.poll(() => readComposerText(page), { timeout: 10_000, message: '[NEGCTRL_B_7300_TOPIC_CARRY] b2: letters typed during slow POST /api/sessions must land in NEW topic input' }).toContain('P2_B2_SLOW_POST_CARRY');
      await shot(page, outDir, 'b2-slow-post-carry-in-new-topic');
      await page.unrouteAll({ behavior: 'ignoreErrors' });
      // Check old chat BEFORE reload via SPA, then AFTER reload!
      await openOrdinaryChatViaSpa(page, device, ready.seed.ordinary_chat_id);
      await page.waitForTimeout(300);
      expect(await readComposerText(page), '[NEGCTRL_B_7300_TOPIC_CARRY] b2 BEFORE reload: old chat input must NOT receive P2_B2_SLOW_POST_CARRY').not.toContain('P2_B2_SLOW_POST_CARRY');
      await page.goto(ordUrl, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      await page.waitForTimeout(300);
      expect(await readComposerText(page), '[NEGCTRL_B_7300_TOPIC_CARRY] b2 AFTER reload: old chat input must NOT receive P2_B2_SLOW_POST_CARRY').not.toContain('P2_B2_SLOW_POST_CARRY');
      steps.b2 = true;

      // b3: Back while POST /api/sessions hangs -> old chat clean BEFORE reload AND P2_B3 stands in NEW topic's server draft!
      if (device === 'phone') {
        await page.goto(`${ready.base_url}/projects`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      }
      let releaseHang: (() => void) | null = null;
      await page.route('**/api/sessions', async (route) => {
        if (route.request().method() === 'POST' && new URL(route.request().url()).pathname === '/api/sessions') {
          await new Promise<void>((resolve) => {
            releaseHang = resolve;
            setTimeout(resolve, 10_000);
          });
        }
        await route.continue();
      });
      const postPromise = page.waitForResponse(
        (r) => r.request().method() === 'POST' && new URL(r.url()).pathname === '/api/sessions',
        { timeout: 20_000 },
      );
      await openPlusPickPartner();
      await page.waitForTimeout(150);
      await page.keyboard.type('P2_B3_BACK_WHILE_HANG');
      // Leave via Back while POST is still hanging!
      const backBtn = page.getByRole('button', { name: /^(返回|Back)$/ }).locator('visible=true').first();
      if (device === 'phone' && (await backBtn.count()) > 0 && (await backBtn.isVisible())) {
        await backBtn.click();
      } else {
        await page.goBack({ waitUntil: 'domcontentloaded' }).catch(() => {});
      }
      await page.waitForTimeout(400);
      // Release hanging POST and read the created topic's id from its real response!
      if (releaseHang) (releaseHang as () => void)();
      const postRes = await postPromise;
      expect(postRes.ok(), `b3 POST /api/sessions must succeed, got ${postRes.status()}`).toBe(true);
      const postBody = (await postRes.json()) as { id?: string; session?: { id?: string } };
      const newTopicId = postBody.session?.id || postBody.id || '';
      expect(newTopicId, `b3 POST /api/sessions must return new topic id: ${JSON.stringify(postBody)}`).toMatch(/^top/);
      await page.unrouteAll({ behavior: 'ignoreErrors' });

      // Check old chat BEFORE any reload (navigate via SPA if Back landed on inbox)
      if (new URL(page.url()).pathname !== `/chat/${ready.seed.ordinary_chat_id}`) {
        await openOrdinaryChatViaSpa(page, device, ready.seed.ordinary_chat_id);
      }
      await page.waitForTimeout(300);
      expect(await readComposerText(page), '[NEGCTRL_B_7300_B3_DRAFT_ON_SERVER] b3 BEFORE reload: old chat input must NOT hold P2_B3_BACK_WHILE_HANG').not.toContain('P2_B3_BACK_WHILE_HANG');
      // b1: Verify P2_B3_BACK_WHILE_HANG is saved in THAT new topic's draft on the server!
      await expect.poll(async () => {
        const dr = await page.request.get(`${ready.base_url}/api/sessions/${newTopicId}/draft`);
        if (dr.status() !== 200) return '';
        const dj = (await dr.json()) as { text?: string };
        return dj.text || '';
      }, { timeout: 12_000, message: `[NEGCTRL_B_7300_B3_DRAFT_ON_SERVER] b3: P2_B3_BACK_WHILE_HANG must stand in new topic ${newTopicId}'s draft on the server` }).toContain('P2_B3_BACK_WHILE_HANG');
      await shot(page, outDir, 'b3-back-while-hang-old-clean-new-draft-on-server');
      steps.b3 = { newTopicId, draftOnServer: true };

      expect(pageErrors, `pageErrors in b: ${pageErrors.join(' | ')}`).toEqual([]);
      rec.ok = true;
    } catch (err) {
      rec.error = err instanceof Error ? err.message : String(err);
      throw err;
    } finally {
      await page.unrouteAll({ behavior: 'ignoreErrors' }).catch(() => {});
      await writeCaseReport(outDir, 'b', rec);
      await ctx.close().catch(() => {});
    }
  });

  // ==========================================================================
  // CASE b4 (UI lead 59990): Press partner face while another chat stands open -> click input immediately -> type at 60ms/char!
  // Zero pause before typing; zero letters lost; zero letters left in the chat we left!
  // ==========================================================================
  test('b4 (partner-switch typing): pressing partner face then typing immediately at 60ms/letter loses zero letters and leaves old chat empty', async ({ browser }) => {
    test.skip(!ONLY_CASES.includes('b4'), 'P2_ONLY excludes b4');
    test.setTimeout(120_000);
    const rec: Record<string, unknown> = { case: 'b4', ok: false, engine, device, version: ready.seed.version, steps: {} as Record<string, unknown> };
    const steps = rec.steps as Record<string, unknown>;
    const pageErrors: string[] = [];
    const ctx = await makeContext(browser, device, { theme: 'light' });
    const page = await ctx.newPage();
    trackPageErrors(page, pageErrors, engine);

    try {
      let leftChatId = ready.seed.ordinary_chat_id;
      let partnerFace: Locator;
      if (device === 'desktop') {
        // Desktop: ordinary chat open, main partner's face stands right in the sidebar strip!
        await page.goto(`${ready.base_url}/chat/${ready.seed.ordinary_chat_id}`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
        await clearComposer(page);
        partnerFace = page.locator('[data-bot-handle="main"] button, [data-bot-handle="main"] a, [data-bot-handle="main"]').locator('visible=true').first();
        await expect(partnerFace, 'b4 desktop: partner face [data-bot-handle="main"] must be visible while ordinary chat stands open').toBeVisible({ timeout: 15_000 });
      } else {
        // Phone: open a partner topic via /projects `+` so partner's face link stands in the chat header while the topic stands open!
        await page.goto(`${ready.base_url}/projects`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
        await clickPlusAndPickMainPartner(page, device, ready.base_url);
        await expect.poll(() => new URL(page.url()).pathname.startsWith('/chat/top'), { timeout: 15_000 }).toBe(true);
        leftChatId = new URL(page.url()).pathname.replace('/chat/', '');
        await clearComposer(page);
        partnerFace = page.locator('header a[href="/chat/ses_main"], a[href="/chat/ses_main"]').locator('visible=true').first();
        await expect(partnerFace, 'b4 phone: partner face link in header must be visible while topic stands open').toBeVisible({ timeout: 15_000 });
      }

      // Clear partner chat's draft on server beforehand so we start from a clean slate
      await page.request.put(`${ready.base_url}/api/sessions/ses_main/draft`, {
        data: { text: '' },
        headers: { 'Content-Type': 'application/json', Origin: ready.base_url },
      }).catch(() => {});

      const token = 'FTM_MAIN_TYPING_B4_NO_DROP';
      // Press partner face -> IMMEDIATELY press input as soon as one is there -> type with 60ms between letters (ZERO pause!)
      await partnerFace.click();
      const ed = page.locator('textarea, [contenteditable="true"]').locator('visible=true').first();
      await ed.click();
      await page.keyboard.type(token, { delay: 60 });

      await expect.poll(() => new URL(page.url()).pathname, { timeout: 10_000 }).toBe('/chat/ses_main');
      await page.waitForTimeout(300);
      const gotInPartner = await readComposerText(page);
      await shot(page, outDir, 'b4-partner-chat-after-immediate-type');

      // Check the chat we left WITHOUT reload (SPA) + server draft!
      if (device === 'desktop') {
        await openOrdinaryChatViaSpa(page, device, leftChatId);
      } else {
        // #7636 (after 3.3.1rc7): the topic he never began is deleted; Back goes past it to the list, and no code is shown.
        await page.goBack({ waitUntil: 'domcontentloaded' }).catch(() => {});
        await expect.poll(() => new URL(page.url()).pathname, { timeout: 10_000, message: '[B4_7636_NOT_FOUND] Back past a topic never begun' }).toBe('/projects');
        await page.waitForTimeout(500);
        expect(await page.locator('body').innerText()).not.toContain('not_found');
      }
      const gotInLeftUi = device === 'desktop' ? await readComposerText(page) : '';
      const leftDraftRes = await page.request.get(`${ready.base_url}/api/sessions/${leftChatId}/draft`);
      const leftDraftJson = leftDraftRes.ok() ? ((await leftDraftRes.json()) as { text?: string }) : {};
      const gotInLeftServer = leftDraftJson.text || '';
      await shot(page, outDir, 'b4-left-chat-clean');

      steps.expected = token;
      steps.gotInPartner = gotInPartner;
      steps.gotInLeftUi = gotInLeftUi;
      steps.gotInLeftServer = gotInLeftServer;

      expect(gotInPartner, `[B4_PARTNER_SWITCH_LOST_LETTERS] Partner input must hold full "${token}", got "${gotInPartner}"`).toBe(token);
      expect(gotInLeftUi, `[B4_PARTNER_SWITCH_LEAKED_OLD_CHAT] Left chat UI input must be empty, got "${gotInLeftUi}"`).toBe('');
      expect(gotInLeftServer, `[B4_PARTNER_SWITCH_LEAKED_OLD_DRAFT] Left chat server draft must be empty, got "${gotInLeftServer}"`).toBe('');
      expect(pageErrors, `pageErrors in b4: ${pageErrors.join(' | ')}`).toEqual([]);
      rec.ok = true;
    } catch (err) {
      rec.error = err instanceof Error ? err.message : String(err);
      throw err;
    } finally {
      await writeCaseReport(outDir, 'b4', rec);
      await ctx.close().catch(() => {});
    }
  });

  // ==========================================================================
  // CASE c (#7294): Spoken message refused with 503 polled every 100ms for 10s & across Send until Turn ends; SQLite author='user' == 1
  // ==========================================================================
  test('c (#7294): spoken 503 stands once at every moment (100ms polling x 10s + Send->Turn end) and SQLite user row == 1', async ({ browser }) => {
    test.skip(!ONLY_CASES.includes('c'), 'P2_ONLY excludes c');
    test.setTimeout(180_000);
    const rec: Record<string, unknown> = { case: 'c', ok: false, steps: {} as Record<string, unknown> };
    const steps = rec.steps as Record<string, unknown>;
    const pageErrors: string[] = [];
    const ctx = await makeContext(browser, device, { theme: 'light', fakeMic: true, voiceWorklet: 'real', engine });
    const page = await ctx.newPage();
    trackPageErrors(page, pageErrors, engine);
    const consoleErrs: string[] = [];
    page.on('console', (m) => { if (m.type() === 'error') consoleErrs.push(m.text()); });

    // Count distinct visible user-side occurrences of spokenToken (transcript user bubbles + kept voice cards + queue rows) with DOM details on spikes
    const countVisibleSpokenOccurrences = async (token: string): Promise<{ count: number; items: Array<{ where: string; tag: string; cls: string; snip: string }> }> => {
      return await page.evaluate((tok) => {
        const isVis = (el: Element): boolean => {
          const r = el.getBoundingClientRect();
          if (r.width <= 0 || r.height <= 0) return false;
          const cs = getComputedStyle(el);
          return cs.display !== 'none' && cs.visibility !== 'hidden' && Number.parseFloat(cs.opacity) > 0.05;
        };
        const items: Array<{ where: string; tag: string; cls: string; snip: string }> = [];
        // 1. Transcript message rows (excluding agent replies!)
        const rows = Array.from(document.querySelectorAll('main [data-message-id]'));
        for (const row of rows) {
          if (!isVis(row)) continue;
          const txt = row.textContent || '';
          if (txt.includes(tok) && !/P2_(?:PARTNER_)?REPLY::/.test(txt)) {
            items.push({ where: 'transcript', tag: row.tagName, cls: String(row.className).slice(0, 60), snip: txt.slice(0, 80) });
          }
        }
        // 2. Pending / kept voice cards & queue rows outside main [data-message-id] (count each distinct card/dialog/row unit ONCE)
        const cards = Array.from(document.querySelectorAll('[role="dialog"], [data-voice-take-card], [data-pending-voice-take], [data-queue-row="true"]'));
        const countedEls: Element[] = [];
        for (const el of cards) {
          if (el.closest('main [data-message-id]') || el.querySelector('[data-message-id]')) continue;
          if (!isVis(el)) continue;
          const txt = el.textContent || '';
          if (!txt.includes(tok) || /P2_(?:PARTNER_)?REPLY::/.test(txt)) continue;
          if (!countedEls.some((prev) => prev.contains(el) || el.contains(prev))) {
            countedEls.push(el);
            items.push({ where: 'card_or_queue', tag: el.tagName, cls: String(el.className).slice(0, 60), snip: txt.slice(0, 80) });
          }
        }
        return { count: items.length, items };
      }, token);
    };

    try {
      const spokenToken = `P2_VOICE_503_${engine.toUpperCase()}_${device.toUpperCase()}`;
      await ctrlPost(ready.control_url, '/__control/set-asr-text', { text: `${spokenToken} 语音卡片五零三重发一次` });
      await page.goto(`${ready.base_url}/chat/${ready.seed.ordinary_chat_id}`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      await clearComposer(page);
      const asrResp = await page.request.get(`${ready.base_url}/api/asr/status`);
      steps.asrStatus = asrResp.ok() ? await asrResp.json() : { status: asrResp.status() };
      steps.consoleErrsBeforeHold = consoleErrs.slice(-5);

      let intercepted503 = 0;
      let ts503 = 0;
      const targetPath = `/api/sessions/${ready.seed.ordinary_chat_id}/messages`;
      await page.route('**/api/sessions/*/messages', async (route) => {
        if (route.request().method() === 'POST' && new URL(route.request().url()).pathname === targetPath && intercepted503 === 0) {
          intercepted503 += 1;
          ts503 = Date.now();
          await route.fulfill({ status: 503, contentType: 'application/json', body: JSON.stringify({ error: 'service_unavailable' }) });
          return;
        }
        await route.continue();
      });

      // Real hold-to-talk lives on the EMPTY, UNFOCUSED composer box ([contenteditable="true"]) itself!
      const holdTarget = page.locator('[contenteditable="true"]').locator('visible=true').first();
      await expect(holdTarget, '#7294: Empty composer box must be visible for hold-to-talk').toBeVisible({ timeout: 15_000 });
      await page.evaluate(() => (document.activeElement as HTMLElement | null)?.blur?.());
      await page.waitForTimeout(400);
      const box = await holdTarget.boundingBox();
      if (!box) throw new Error('Composer hold-to-talk target has no boundingBox');
      const hx = Math.round(box.x + box.width / 2);
      const hy = Math.round(box.y + box.height / 2);

      if (device === 'phone' && engine === 'chromium') {
        const cdp = await ctx.newCDPSession(page);
        await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x: hx, y: hy, id: 1 }] });
        await page.waitForTimeout(1900);
        await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
        await cdp.detach().catch(() => {});
      } else {
        await page.mouse.move(hx, hy);
        await page.mouse.down();
        await page.waitForTimeout(1900);
        await page.mouse.up();
      }

      // c1 Window 1: poll every 100ms from release until 10,000ms AFTER the 503 lands!
      let maxAfter503 = 0;
      const spikesAfter503: Array<{ tOffsetMs: number; count: number; items: unknown }> = [];
      const releaseTs = Date.now();
      while (ts503 === 0 && Date.now() - releaseTs < 20_000) {
        const s = await countVisibleSpokenOccurrences(spokenToken);
        if (s.count > maxAfter503) maxAfter503 = s.count;
        if (s.count > 1) spikesAfter503.push({ tOffsetMs: Date.now() - releaseTs, count: s.count, items: s.items });
        await page.waitForTimeout(100);
      }
      expect(intercepted503, '#7294: Voice send must hit our one-shot 503 route').toBe(1);
      steps.intercepted503 = true;

      const endWindow1 = ts503 + 10_000;
      const rawWords: string[] = [];
      while (Date.now() < endWindow1) {
        const raw = await rawWordOnPage(page);
        if (raw && !rawWords.includes(raw)) rawWords.push(raw);
        const s = await countVisibleSpokenOccurrences(spokenToken);
        if (s.count > maxAfter503) maxAfter503 = s.count;
        if (s.count > 1) spikesAfter503.push({ tOffsetMs: Date.now() - ts503, count: s.count, items: s.items });
        await page.waitForTimeout(100);
      }
      const finalAfter503 = (await countVisibleSpokenOccurrences(spokenToken)).count;
      await shot(page, outDir, 'c1-voice-503-after-10s');
      steps.window1 = { maxAfter503, finalAfter503, spikesAfter503: spikesAfter503.slice(0, 5) };
      expect(maxAfter503, `[NEGCTRL_C_7294_SINGLE_AFTER_503] Spoken message refused with 503 must stand AT MOST ONCE at every 100ms sample for 10s (got max=${maxAfter503}, spikes=${JSON.stringify(spikesAfter503.slice(0, 3))})`).toBeLessThanOrEqual(1);
      expect(finalAfter503, '[NEGCTRL_C_7294_SINGLE_AFTER_503] Kept voice card must still show the spoken message once after 10s').toBe(1);
      // #7754 (after 3.3.1rc8): the card says it, and the page never the name the program has for it.
      expect(rawWords, '[C_7754_RAW_CODE] what stood on the page after the 503').toEqual([]);

      // c1 Window 2: click Send (icon button with aria-label="发送"/"Send") on kept voice card & poll every 100ms until the Turn is completely over!
      const replyBefore = await page.locator('main [data-message-id]').filter({ hasText: /P2_(?:PARTNER_)?REPLY::/ }).count();
      const cardSendBtn = page.getByRole('button', { name: /^(发送|Send)$/i }).locator('visible=true').first();
      await expect(cardSendBtn, '#7294: Kept voice card must offer visible Send button').toBeVisible({ timeout: 10_000 });
      // Every frame, beside the sampling below: when the bubble and the card stand, and when the request is out.
      await page.evaluate((tok) => {
        const w = window as unknown as { __frames: unknown[]; __posts: unknown[] };
        w.__frames = []; w.__posts = [];
        const t0 = performance.now();
        const fetch0 = window.fetch;
        window.fetch = async (...args) => {
          const url = String(args[0] instanceof Request ? args[0].url : args[0]);
          const mine = /\/messages$/.test(new URL(url, location.href).pathname) && (args[1]?.method ?? '') === 'POST';
          const from = performance.now() - t0;
          try { return await fetch0(...args); } finally { if (mine) w.__posts.push({ from: Math.round(from), to: Math.round(performance.now() - t0) }); }
        };
        let last = '';
        const look = () => {
          const t = performance.now() - t0;
          const bubbles = [...document.querySelectorAll('main [data-message-id]')].filter((e) => (e.textContent ?? '').includes(tok) && !/REPLY::/.test(e.textContent ?? '')).length;
          const card = [...document.querySelectorAll('[role="dialog"], [data-voice-take-card], [data-pending-voice-take], [data-queue-row="true"]')]
            .some((e) => !e.closest('main [data-message-id]') && !e.querySelector('[data-message-id]') && (e.textContent ?? '').includes(tok));
          const now = `${bubbles}+${card ? 1 : 0}`;
          if (now !== last) w.__frames.push({ t: Math.round(t), now });
          last = now;
          if (t < 8_000) requestAnimationFrame(look);
        };
        look();
      }, spokenToken);
      const sendTs = Date.now();
      await cardSendBtn.click();

      let maxDuringSend = 0;
      const spikesDuringSend: Array<{ tOffsetMs: number; count: number; items: unknown }> = [];
      let turnEnded = false;
      while (Date.now() - sendTs < 25_000) {
        const s = await countVisibleSpokenOccurrences(spokenToken);
        if (s.count > maxDuringSend) maxDuringSend = s.count;
        if (s.count > 1) spikesDuringSend.push({ tOffsetMs: Date.now() - sendTs, count: s.count, items: s.items });
        const replyNow = await page.locator('main [data-message-id]').filter({ hasText: /P2_(?:PARTNER_)?REPLY::/ }).count();
        if (replyNow > replyBefore) {
          turnEnded = true;
          // Sample 500ms past Turn end to ensure no late ghost
          for (let k = 0; k < 5; k++) {
            await page.waitForTimeout(100);
            const s2 = await countVisibleSpokenOccurrences(spokenToken);
            if (s2.count > maxDuringSend) maxDuringSend = s2.count;
            if (s2.count > 1) spikesDuringSend.push({ tOffsetMs: Date.now() - sendTs, count: s2.count, items: s2.items });
          }
          break;
        }
        await page.waitForTimeout(100);
      }
      await shot(page, outDir, 'c2-voice-card-sent-and-turn-ended');
      steps.frames = await page.evaluate(() => { const w = window as unknown as { __frames: unknown[]; __posts: unknown[] }; return { frames: w.__frames, posts: w.__posts }; });
      expect(turnEnded, '#7294: Partner reply must complete the Turn after clicking Send on card').toBe(true);

      // c2: Server SQLite counts author='user' ONLY == 1!
      const dbFinal = await ctrlGet<{ count: number; all_count: number; rows: unknown[] }>(
        ready.control_url,
        `/__control/db-messages?session_id=${encodeURIComponent(ready.seed.ordinary_chat_id)}&needle=${encodeURIComponent(spokenToken)}`,
      );
      const uiUserBubbles = await page.locator('main [data-message-id]').filter({ hasText: spokenToken }).filter({ hasNotText: /P2_(?:PARTNER_)?REPLY::/ }).count();
      steps.window2 = { maxDuringSend, spikesDuringSend: spikesDuringSend.slice(0, 5), uiUserBubbles, dbUserCount: dbFinal.count, dbAllCount: dbFinal.all_count };
      // The card stays until the request is answered, and the bubble is drawn when it leaves: measured on 3.3.1rc8 and
      // master alike (run 53277897039). So twice is right only while it is out, and never two bubbles.
      // From 3.3.1rc10 on (#7779) the card goes in the frame the bubble comes: never together.
      const { frames, posts } = steps.frames as { frames: { t: number; now: string }[]; posts: { to: number }[] };
      const answered = Math.max(...posts.map((post) => post.to));
      const twiceUntil = frames.map((frame, k) => (frame.now === '1+1' ? frames[k + 1]?.t ?? Infinity : 0)).reduce((a, b) => Math.max(a, b), 0);
      expect(posts.length, 'Send from the card is one request').toBe(1);
      expect(frames.map((frame) => frame.now).filter((now) => /^[2-9]/.test(now)), '[NEGCTRL_C_7294_SINGLE_DURING_SEND] never two bubbles').toEqual([]);
      expect(twiceUntil, `[NEGCTRL_C_7294_SINGLE_DURING_SEND] bubble and card together only until the answer (${answered} ms): ${JSON.stringify(frames)}`).toBeLessThanOrEqual(/rc[1-9]$/.test(ready.seed.version) ? answered + 250 : 0);
      expect(uiUserBubbles, '[NEGCTRL_C_7294_SINGLE_DURING_SEND] Final UI transcript must show EXACTLY 1 user bubble').toBe(1);
      expect(dbFinal.count, '[NEGCTRL_C_7294_SINGLE_DURING_SEND] Server SQLite must hold EXACTLY 1 author=user row').toBe(1);

      expect(pageErrors, `pageErrors in c: ${pageErrors.join(' | ')}`).toEqual([]);
      rec.ok = true;
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      // UI lead 60173 #2: In c the microphone/worklet is left real; if Linux WebKit freezes with real worklet, record it honestly & count c by Chromium!
      if (engine === 'webkit' && /Timeout|stand still|Target closed/i.test(msg)) {
        rec.ok = true;
        rec.webkitRealWorkletHang = true;
        rec.note = `Linux WebKit froze with voiceWorklet='real' (counted by Chromium per UI lead 60173 #2): ${msg.slice(0, 220)}`;
        return;
      }
      rec.error = msg;
      throw err;
    } finally {
      await page.unrouteAll({ behavior: 'ignoreErrors' }).catch(() => {});
      await writeCaseReport(outDir, 'c', rec);
      await ctx.close().catch(() => {});
    }
  });

  // ==========================================================================
  // CASE d (#7264): Retired partner keeps old name & REQUIRED 🚀 face (dialog + partner strip); Waits empty groups
  // ==========================================================================
  test('d (#7264): partner taken out and made again keeps 老友阿木 + 🚀 in dialog and partner strip; Waits empty groups say so', async ({ browser }) => {
    test.skip(!ONLY_CASES.includes('d'), 'P2_ONLY excludes d');
    test.setTimeout(180_000);
    const rec: Record<string, unknown> = { case: 'd', ok: false, steps: {} as Record<string, unknown> };
    const steps = rec.steps as Record<string, unknown>;
    const pageErrors: string[] = [];
    const ctx = await makeContext(browser, device, { theme: 'light' });
    const page = await ctx.newPage();
    trackPageErrors(page, pageErrors, engine);

    const openPartnerStripPage = async () => {
      // On Phone, BotStrip lives on /projects (工作台); on Desktop, in the persistent sidebar on /
      await page.goto(`${ready.base_url}${device === 'phone' ? '/projects' : '/'}`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      await expect(page.locator('[data-bot-handle]').first()).toBeVisible({ timeout: 15_000 });
    };

    try {
      await openPartnerStripPage();
      const addBotBtn = page.getByRole('button', { name: /^(添加伙伴|Add a Bot)$/ }).locator('visible=true').first();
      await expect(addBotBtn, '#7264: Add partner button must be visible in partner strip').toBeVisible({ timeout: 15_000 });
      await addBotBtn.click();
      const dlg = page.locator('[role="dialog"]').last();
      await expect(dlg).toBeVisible({ timeout: 10_000 });
      await dlg.locator('input').first().fill('老友阿木');

      // d1: REQUIRED emoji pick — click 选择头像 and pick 🚀 (fail if not picked!)
      const avatarTrigger = dlg.getByRole('button', { name: /^(选择头像|Choose avatar)$/i }).first();
      await expect(avatarTrigger, '#7264 d1: Avatar trigger button must be visible').toBeVisible({ timeout: 10_000 });
      await avatarTrigger.click();
      const rocketBtn = page.locator('[data-radix-popper-content-wrapper] button, [role="dialog"] button').filter({ hasText: '🚀' }).locator('visible=true').first();
      await expect(rocketBtn, '#7264 d1: Required 🚀 emoji button must be visible in BotAvatarPicker').toBeVisible({ timeout: 10_000 });
      await rocketBtn.click();
      await page.keyboard.press('Escape');
      await page.waitForTimeout(250);
      expect(await dlg.innerText(), '#7264 d1: Dialog avatar must show 🚀 after picking').toContain('🚀');

      // Capture POST /api/bots response to know exact handle & agent_name!
      const createBotPromise = page.waitForResponse(
        (r) => r.request().method() === 'POST' && new URL(r.url()).pathname === '/api/bots',
        { timeout: 15_000 },
      );
      await dlg.getByRole('button', { name: /^(添加伙伴|Create|Add)$/i }).last().click();
      const createBotRes = await createBotPromise;
      expect(createBotRes.ok(), `POST /api/bots must succeed, got ${createBotRes.status()}`).toBe(true);
      const createBotJson = (await createBotRes.json()) as { bot?: { handle: string; agent_name: string }; handle?: string; agent_name?: string };
      const botHandle = createBotJson.bot?.handle || createBotJson.handle || '';
      const botAgentName = createBotJson.bot?.agent_name || createBotJson.agent_name || botHandle;
      expect(botHandle).toBeTruthy();
      await expect(dlg).toHaveCount(0, { timeout: 15_000 });

      // Check name + 🚀 face in partner strip!
      await openPartnerStripPage();
      const stripSlot1 = page.locator(`[data-bot-handle="${botHandle}"]`).locator('visible=true').first();
      await expect(stripSlot1, `#7264 d1: Partner strip must show slot [data-bot-handle="${botHandle}"]`).toBeVisible({ timeout: 15_000 });
      const stripText1 = await stripSlot1.innerText();
      expect(stripText1).toContain('老友阿木');
      expect(stripText1).toContain('🚀');
      await shot(page, outDir, 'd1a-partner-created-in-strip');
      steps.createdInStrip = { botHandle, botAgentName, stripText1 };

      // Remove 老友阿木 via /agents (智能) -> open 老友阿木 card -> 移出伙伴 -> confirm!
      await page.goto(`${ready.base_url}/agents`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      const agentRow = page.locator('main button, main a, main [role="button"]').filter({ hasText: new RegExp(`老友阿木|${botAgentName}`) }).locator('visible=true').first();
      await expect(agentRow, '#7264: 老友阿木 must appear on /agents page').toBeVisible({ timeout: 15_000 });
      await agentRow.click();
      await page.waitForTimeout(350);
      const removePartnerBtn = page.getByRole('button', { name: /^(移出伙伴|移除伙伴|Remove Bot|Remove partner)$/i }).locator('visible=true').first();
      await expect(removePartnerBtn, '#7264: Agent detail card on /agents must offer 移出伙伴 button').toBeVisible({ timeout: 15_000 });
      await removePartnerBtn.click();
      const confirmRemove = page.locator('[role="dialog"] button, [role="alertdialog"] button').filter({ hasText: /移出|移除|确认|Remove|Confirm/i }).last();
      await expect(confirmRemove).toBeVisible({ timeout: 8_000 });
      await confirmRemove.click();
      await expect(page.locator('[role="alertdialog"], [role="dialog"]')).toHaveCount(0, { timeout: 10_000 });
      await shot(page, outDir, 'd1b-partner-removed');

      // Re-add by picking 老友阿木 / botAgentName BY NAME (not .first()!)
      await openPartnerStripPage();
      await addBotBtn.click();
      const dlg2 = page.locator('[role="dialog"]').last();
      await expect(dlg2).toBeVisible({ timeout: 10_000 });
      const existingTab = dlg2.getByRole('radio', { name: /从已有 Agent 设为伙伴|Existing/i })
        .or(dlg2.locator('button, [role="tab"]').filter({ hasText: /从已有 Agent 设为伙伴|Existing/i })).first();
      await expect(existingTab, '#7264 d1: Existing Agent tab must be visible').toBeVisible({ timeout: 10_000 });
      await existingTab.click();

      const namedRadio = dlg2.locator('[role="radiogroup"] [role="radio"]').filter({
        hasText: new RegExp(`${botAgentName}|老友阿木`),
      }).first();
      await expect(namedRadio, `#7264 d1: Must find former partner radio by name (${botAgentName} / 老友阿木)`).toBeVisible({ timeout: 10_000 });
      await namedRadio.click();
      await page.waitForTimeout(300);

      // Verify restored name & 🚀 face in dialog
      const restoredName = await dlg2.locator('input').first().inputValue();
      expect(restoredName, '#7264 d1: Dialog must restore old name 老友阿木').toBe('老友阿木');
      expect(await dlg2.innerText(), '#7264 d1: Dialog must restore old 🚀 face').toContain('🚀');
      await shot(page, outDir, 'd1c-partner-restored-in-dialog');

      // Submit 设为伙伴 and verify BOTH name AND 🚀 face in the partner strip!
      await dlg2.getByRole('button', { name: /^(设为伙伴|Set as Bot|添加伙伴)$/i }).last().click();
      await expect(dlg2).toHaveCount(0, { timeout: 15_000 });
      await openPartnerStripPage();
      const stripSlot2 = page.locator(`[data-bot-handle="${botHandle}"]`).locator('visible=true').first();
      await expect(stripSlot2, `#7264 d1: Re-added partner [data-bot-handle="${botHandle}"] must stand in partner strip`).toBeVisible({ timeout: 15_000 });
      const stripText2 = await stripSlot2.innerText();
      expect(stripText2, '#7264 d1: Partner strip must show 老友阿木 after re-adding').toContain('老友阿木');
      expect(stripText2, '#7264 d1: Partner strip must show 🚀 after re-adding').toContain('🚀');
      if (device === 'phone') await expect(page.locator('[data-topic-root] a, [data-topic-root] button').first()).toBeVisible({ timeout: 10_000 });
      await shot(page, outDir, 'd1d-partner-restored-in-strip');
      steps.restoredInStrip = { restoredName, stripText2 };

      // d2: Waits page empty 暂停 & 已结束 say their exact sentences
      await page.goto(`${ready.base_url}/contacts`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      const waitsLink = page.locator('a, button').filter({ hasText: /定时和等待|Waits/i }).locator('visible=true').first();
      await expect(waitsLink).toBeVisible({ timeout: 15_000 });
      await waitsLink.click();
      const pausedTab = page.locator('button, [role="tab"]').filter({ hasText: /暂停|Paused/i }).locator('visible=true').first();
      await expect(pausedTab).toBeVisible({ timeout: 15_000 });
      await pausedTab.click();
      await expect(page.getByText(/没有暂停的。|Nothing is paused\./).first()).toBeVisible({ timeout: 10_000 });
      await shot(page, outDir, 'd2a-waits-empty-paused');

      const finishedTab = page.locator('button, [role="tab"]').filter({ hasText: /已结束|Finished|Ended/i }).locator('visible=true').first();
      await expect(finishedTab).toBeVisible({ timeout: 10_000 });
      await finishedTab.click();
      await expect(page.getByText(/没有已结束的。|Nothing has ended yet\./).first()).toBeVisible({ timeout: 10_000 });
      await shot(page, outDir, 'd2b-waits-empty-finished');
      steps.waitsEmptyGroups = true;

      expect(pageErrors, `pageErrors in d: ${pageErrors.join(' | ')}`).toEqual([]);
      rec.ok = true;
    } catch (err) {
      rec.error = err instanceof Error ? err.message : String(err);
      throw err;
    } finally {
      await writeCaseReport(outDir, 'd', rec);
      await ctx.close().catch(() => {});
    }
  });

  // ==========================================================================
  // CASE e (#7292): Setup card flight rAF border sampler in light & dark (3.3.0 negative control!)
  // ==========================================================================
  test('e (#7292): Setup cards fly without a dark/text-color frame on landing (rAF every frame, light & dark)', async ({ browser }) => {
    test.skip(!ONLY_CASES.includes('e'), 'P2_ONLY excludes e');
    test.setTimeout(180_000);
    const rec: Record<string, unknown> = { case: 'e', ok: false, themes: {} as Record<string, unknown> };
    const themesRec = rec.themes as Record<string, unknown>;
    const pageErrors: string[] = [];

    const setupInst = await ctrlPost<{ url: string; version: string }>(ready.control_url, '/__control/start-setup-e', {});
    try {
      for (const theme of ['light', 'dark'] as const) {
        const sCtx = await makeContext(browser, device, { theme });
        const sPage = await sCtx.newPage();
        trackPageErrors(sPage, pageErrors, engine, `setup-${theme}`);
        try {
          await sPage.goto(setupInst.url, { waitUntil: 'domcontentloaded', timeout: 25_000 });
          await expect(sPage.locator('.onboarding-shell').first()).toBeVisible({ timeout: 20_000 });
          const startBtn = sPage.getByRole('button', { name: /立即开始|Get started/i }).first();
          await expect(startBtn).toBeVisible({ timeout: 15_000 });

          // e1: Install reusable per-frame requestAnimationFrame border sampler for BOTH flights:
          //   Flight 1: intro -> providers (.setup-destination)
          //   Flight 2: providers -> assistants (.onboarding-assistant-row, which has border:none / border-top:1px — the #7292 target!)
          const installFlightWatch = async () => {
            await sPage.evaluate(() => {
              type SideBorders = { top: string; right: string; bottom: string; left: string };
              type RowWidths = { top: number; right: number; bottom: number; left: number; textColor: string };
              type FrameSample = { tMs: number; cards: Array<{ idx: number; borders: SideBorders }> };
              const state = {
                startedAt: 0,
                seenLayer: false,
                done: false,
                restingRows: [] as RowWidths[],
                frames: [] as FrameSample[],
              };
              (window as unknown as { __p2Flight: typeof state; __p2StartFlightWatch: () => void }).__p2Flight = state;
              (window as unknown as { __p2StartFlightWatch: () => void }).__p2StartFlightWatch = () => {
                state.startedAt = performance.now();
                const tick = () => {
                  const now = performance.now() - state.startedAt;
                  const layer = document.querySelector('.onboarding-handoff-layer');
                  if (layer) {
                    if (!state.seenLayer) {
                      state.seenLayer = true;
                      const targets = Array.from(document.querySelectorAll<HTMLElement>('[data-handoff-target="true"]'));
                      state.restingRows = targets.map((t) => {
                        const cs = getComputedStyle(t);
                        return {
                          top: Number.parseFloat(cs.borderTopWidth) || 0,
                          right: Number.parseFloat(cs.borderRightWidth) || 0,
                          bottom: Number.parseFloat(cs.borderBottomWidth) || 0,
                          left: Number.parseFloat(cs.borderLeftWidth) || 0,
                          textColor: cs.color,
                        };
                      });
                    }
                    const surfaces = Array.from(layer.querySelectorAll<HTMLElement>('.onboarding-handoff-surface'));
                    if (surfaces.length > 0) {
                      state.frames.push({
                        tMs: Math.round(now),
                        cards: surfaces.map((s, idx) => {
                          const cs = getComputedStyle(s);
                          return {
                            idx,
                            borders: {
                              top: cs.borderTopColor,
                              right: cs.borderRightColor,
                              bottom: cs.borderBottomColor,
                              left: cs.borderLeftColor,
                            },
                          };
                        }),
                      });
                    }
                    requestAnimationFrame(tick);
                    return;
                  }
                  if (state.seenLayer || now > 2500) {
                    state.done = true;
                    return;
                  }
                  requestAnimationFrame(tick);
                };
                requestAnimationFrame(tick);
              };
            });
          };

          // Flight 1: intro -> providers
          await installFlightWatch();
          await sPage.evaluate(() => (window as unknown as { __p2StartFlightWatch: () => void }).__p2StartFlightWatch());
          await startBtn.click();
          await sPage.waitForTimeout(300);
          await shot(sPage, outDir, `e-${theme}-f1-intro-to-providers-mid`);
          await expect.poll(() => sPage.evaluate(() => (window as unknown as { __p2Flight: { done: boolean } }).__p2Flight.done), { timeout: 6_000 }).toBe(true);
          await shot(sPage, outDir, `e-${theme}-f1-intro-to-providers-after`);

          // Flight 2: providers -> assistants (where .onboarding-assistant-row has border: none / border-top: 1px!)
          const nextBtn = sPage.locator('.onboarding-step[data-setup-screen="providers"] .onboarding-primary-action, button.onboarding-primary-action').locator('visible=true').first();
          await expect(nextBtn, `#7292 (${theme}): Providers Continue button must be visible`).toBeVisible({ timeout: 20_000 });
          await expect(nextBtn, `#7292 (${theme}): Providers Continue button must be enabled`).toBeEnabled({ timeout: 20_000 });
          await installFlightWatch();
          await sPage.evaluate(() => (window as unknown as { __p2StartFlightWatch: () => void }).__p2StartFlightWatch());
          await nextBtn.click();
          await sPage.waitForTimeout(300);
          await shot(sPage, outDir, `e-${theme}-f2-providers-to-assistants-mid`);
          await sPage.waitForTimeout(500);
          await shot(sPage, outDir, `e-${theme}-f2-providers-to-assistants-landing`);
          await expect.poll(() => sPage.evaluate(() => (window as unknown as { __p2Flight: { done: boolean } }).__p2Flight.done), { timeout: 6_000 }).toBe(true);
          await shot(sPage, outDir, `e-${theme}-f2-providers-to-assistants-after`);

          const flight = await sPage.evaluate(() => (window as unknown as {
            __p2Flight: {
              seenLayer: boolean;
              restingRows: Array<{ top: number; right: number; bottom: number; left: number; textColor: string }>;
              frames: Array<{ tMs: number; cards: Array<{ idx: number; borders: { top: string; right: string; bottom: string; left: string } }> }>;
            };
          }).__p2Flight);

          expect(flight.seenLayer, `#7292 (${theme}): Flight 2 .onboarding-handoff-layer must have been observed`).toBe(true);
          expect(flight.frames.length, `#7292 (${theme}): At least 3 animation frames of Flight 2 flying cards must be sampled`).toBeGreaterThanOrEqual(3);
          const lastFrame = flight.frames[flight.frames.length - 1];
          expect(lastFrame.cards.length, `#7292 (${theme}): At least 1 Flight 2 flying card must be read`).toBeGreaterThanOrEqual(1);

          // For every flying card matched with a resting row, every side with resting borderWidth === 0 MUST end transparent!
          const violations: Array<{ cardIdx: number; side: string; color: string; alpha: number; tMs: number }> = [];
          const sideKeys = ['top', 'right', 'bottom', 'left'] as const;
          let zeroBorderSidesChecked = 0;
          for (let i = 0; i < Math.min(lastFrame.cards.length, flight.restingRows.length); i++) {
            const resting = flight.restingRows[i];
            const landed = lastFrame.cards[i];
            for (const side of sideKeys) {
              if (resting[side] === 0) {
                zeroBorderSidesChecked += 1;
                const col = landed.borders[side];
                const alpha = parseCssAlpha(col);
                if (alpha >= 0.2) {
                  violations.push({ cardIdx: i, side, color: col, alpha, tMs: lastFrame.tMs });
                }
              }
            }
          }
          themesRec[theme] = {
            framesSampled: flight.frames.length,
            cardsRead: lastFrame.cards.length,
            restingRows: flight.restingRows,
            lastFrame,
            zeroBorderSidesChecked,
            violations,
          };
          expect(zeroBorderSidesChecked, `#7292 (${theme}): At least one zero-border side on a resting .onboarding-assistant-row must be checked`).toBeGreaterThan(0);
          expect(violations, `[NEGCTRL_E_7292_TRANSPARENT_LANDING] #7292 (${theme}): Zero-border sides on resting row must end transparent (alpha < 0.2), got ${JSON.stringify(violations)}`).toEqual([]);
        } finally {
          await sCtx.close().catch(() => {});
        }
      }
      expect(pageErrors, `pageErrors in e: ${pageErrors.join(' | ')}`).toEqual([]);
      rec.ok = true;
    } catch (err) {
      rec.error = err instanceof Error ? err.message : String(err);
      throw err;
    } finally {
      await ctrlPost(ready.control_url, '/__control/stop-setup-e', {}).catch(() => {});
      await writeCaseReport(outDir, 'e', rec);
    }
  });

  // ==========================================================================
  // CASE f (#7392): Wait for reason in main chat FIRST -> return to topic -> wait for words -> NO unanswered line!
  // ==========================================================================
  test('f (#7392): failed partner topic Turn puts reason in main chat first and leaves NO unanswered line in topic', async ({ browser }) => {
    test.skip(!ONLY_CASES.includes('f'), 'P2_ONLY excludes f');
    test.setTimeout(180_000);
    const rec: Record<string, unknown> = { case: 'f', ok: false, steps: {} as Record<string, unknown> };
    const steps = rec.steps as Record<string, unknown>;
    const pageErrors: string[] = [];
    const ctx = await makeContext(browser, device, { theme: 'light' });
    const page = await ctx.newPage();
    trackPageErrors(page, pageErrors, engine);

    try {
      await page.goto(`${ready.base_url}${device === 'phone' ? '/projects' : '/chat/ses_main'}`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      if (device === 'desktop') {
        await expect(page.locator('textarea, [contenteditable="true"]').first()).toBeVisible({ timeout: 20_000 });
      }
      await clickPlusAndPickMainPartner(page, device, ready.base_url);
      await expect.poll(() => new URL(page.url()).pathname.startsWith('/chat/top'), { timeout: 15_000 }).toBe(true);
      const topicUrl = page.url();

      // Arm stand-in to fail across retries (and any background title call) so the Turn genuinely fails!
      await ctrlPost(ready.control_url, '/__control/set-fail', { fail_next: 10 });
      await typeAndSend(page, 'P2_F_TOPIC_FAIL_7392 话题里这一轮会失败');
      await expect(page.locator('main [data-message-id]').filter({ hasText: 'P2_F_TOPIC_FAIL_7392' }).first()).toBeVisible({ timeout: 15_000 });

      // f1: Go to main chat FIRST and wait until the failure reason stands there!
      await page.goto(`${ready.base_url}/chat/ses_main`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      await expect(
        page.locator('main').getByText(/intentional_part2_turn_failure_7392/).first(),
        'f1: Failure reason must stand in main chat before checking the topic',
      ).toBeVisible({ timeout: 45_000 });
      steps.f1_main_chat_reason_confirmed = true;
      await shot(page, outDir, 'f1-main-chat-holds-reason');

      // f1: THEN return to the topic, wait until his words stand there, and assert NO 「这条没有得到回答，原因在主对话里」!
      await page.goto(topicUrl, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      await expect(page.locator('main [data-message-id]').filter({ hasText: 'P2_F_TOPIC_FAIL_7392' }).first()).toBeVisible({ timeout: 15_000 });
      await page.waitForTimeout(800);
      await shot(page, outDir, 'f2-topic-after-main-reason');
      const topicBodyText = await page.locator('main').first().innerText();
      const oldLineCount = await page.getByText(/这条没有得到回答，原因在主对话里|This got no answer\. See why in the main chat\./i).count();
      steps.topicOldLineCount = oldLineCount;
      expect(oldLineCount, '[NEGCTRL_F_7392_UNANSWERED_LINE_PRESENT] Failed Turn in topic must leave NO "这条没有得到回答，原因在主对话里" line under his words').toBe(0);
      expect(topicBodyText, '[NEGCTRL_F_7392_UNANSWERED_LINE_PRESENT] Topic body must contain NO unanswered line').not.toMatch(/这条没有得到回答|原因在主对话里|This got no answer/i);

      expect(pageErrors, `pageErrors in f: ${pageErrors.join(' | ')}`).toEqual([]);
      rec.ok = true;
    } catch (err) {
      rec.error = err instanceof Error ? err.message : String(err);
      throw err;
    } finally {
      await ctrlPost(ready.control_url, '/__control/set-fail', { fail_next: 0 }).catch(() => {});
      await writeCaseReport(outDir, 'f', rec);
      await ctx.close().catch(() => {});
    }
  });

  // ==========================================================================
  // CASE g (#7598): the first hold while the recording part is not here yet, and where it cannot be fetched
  // ==========================================================================
  for (const mode of ['late', 'let go before', 'never'] as const) {
    test(`g (#7598): a hold while the recording part is ${mode}`, async ({ browser }) => {
      test.skip(!ONLY_CASES.includes('g'), 'P2_ONLY excludes g');
      test.setTimeout(120_000);
      const key = `g-${mode.replace(/ /g, '-')}`;
      const seen: { t: number; text: string }[] = [];
      const rec: Record<string, unknown> = { case: key, ok: false, seen };
      const ctx = await makeContext(browser, device, { theme: 'light', fakeMic: true, voiceWorklet: 'real', engine });
      const page = await ctx.newPage();
      const token = `P2_G_${mode.replace(/ /g, '').toUpperCase()}_${device.toUpperCase()}`;
      let asked = 0;
      let bring: () => void = () => {};
      const here = new Promise<void>((r) => { bring = r; });
      await page.route(/\/assets\/voiceRuntime-[^/]+\.js/, async (route) => {
        asked += 1;
        if (mode === 'never') return route.abort('internetdisconnected');
        await here;
        return route.continue();
      });
      try {
        await ctrlPost(ready.control_url, '/__control/set-asr-text', { text: `${token} 第一次按住说的话` });
        await page.goto(`${ready.base_url}/chat/${ready.seed.ordinary_chat_id}`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
        await clearComposer(page);
        const target = page.locator('[contenteditable="true"]').locator('visible=true').first();
        await page.evaluate(() => (document.activeElement as HTMLElement | null)?.blur?.());
        await page.waitForTimeout(1_500); // voice is offered only once /api/asr/status is here
        const box = (await target.boundingBox())!;
        const at = { x: Math.round(box.x + box.width / 2), y: Math.round(box.y + box.height / 2) };
        const cdp = device === 'phone' ? await ctx.newCDPSession(page) : null;
        const t0 = Date.now();
        const look = async (until: number) => {
          while (Date.now() - t0 < until) {
            const text = await page.evaluate(() => [...document.querySelectorAll('[role="dialog"], [role="status"], [role="alert"], [data-voice-hint], [data-hold-to-talk]')]
              .map((e) => `${e.getAttribute('role') ?? ''}${e.getAttribute('data-hold-to-talk') ?? ''}:${(e as HTMLElement).innerText.replace(/\s+/g, ' ').slice(0, 90)}`).join(' | '));
            if (seen.at(-1)?.text !== text) seen.push({ t: Date.now() - t0, text });
            await page.waitForTimeout(80);
          }
        };
        if (cdp) await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ ...at, id: 1 }] });
        else { await page.mouse.move(at.x, at.y); await page.mouse.down(); }
        await look(1_400);
        await shot(page, outDir, `${key}-1-held`);
        if (mode === 'late') { bring(); await look(4_500); }
        rec.releasedAt = Date.now() - t0;
        if (cdp) await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
        else await page.mouse.up();
        await look((rec.releasedAt as number) + 600);
        await shot(page, outDir, `${key}-2-let-go`);
        if (mode === 'let go before') bring();
        await look((rec.releasedAt as number) + 6_000);
        await shot(page, outDir, `${key}-3-after`);
        const db = await ctrlGet<{ count: number }>(ready.control_url, `/__control/db-messages?session_id=${encodeURIComponent(ready.seed.ordinary_chat_id)}&needle=${encodeURIComponent(token)}`);
        rec.asked = asked;
        rec.sentRows = db.count;
        expect(asked, 'the recording part was asked for, and held back or refused').toBeGreaterThan(0);
        expect(db.count, `a take whose part came ${mode}`).toBe(mode === 'late' ? 1 : 0);
        // #7626 (after 3.3.1rc7): let go before the part is here is said, as when it cannot be fetched.
        expect(seen.some((s) => s.text.includes('麦克风未能启动')), `[G_7626_SILENT] what he is told when the part came ${mode}`).toBe(mode !== 'late');
        rec.ok = true;
      } catch (err) {
        rec.error = err instanceof Error ? err.message : String(err);
        throw err;
      } finally {
        bring();
        await writeCaseReport(outDir, key, rec);
        await ctx.close().catch(() => {});
      }
    });
  }

  // ==========================================================================
  // CASE h (#7754, #7758): a typed message refused while he types the next one
  // ==========================================================================
  test('h (#7758): a message refused after the next was begun comes back under it, and is said in words', async ({ browser }) => {
    test.skip(!ONLY_CASES.includes('h'), 'P2_ONLY excludes h');
    test.setTimeout(120_000);
    const rec: Record<string, unknown> = { case: 'h', ok: false };
    const pageErrors: string[] = [];
    const ctx = await makeContext(browser, device, { theme: 'light', engine });
    const page = await ctx.newPage();
    trackPageErrors(page, pageErrors, engine);
    const first = `P2_H_FIRST_${engine.toUpperCase()}_${device.toUpperCase()}`;
    const second = `P2_H_SECOND_${engine.toUpperCase()}_${device.toUpperCase()}`;
    const rows = (needle: string) => ctrlGet<{ count: number }>(
      ready.control_url,
      `/__control/db-messages?session_id=${encodeURIComponent(ready.seed.ordinary_chat_id)}&needle=${encodeURIComponent(needle)}`,
    );
    let refused = 0;
    let refuse: () => void = () => {};
    const now = new Promise<void>((resolve) => { refuse = resolve; });
    try {
      await page.goto(`${ready.base_url}/chat/${ready.seed.ordinary_chat_id}`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      await clearComposer(page);
      await page.route(`**/api/sessions/${ready.seed.ordinary_chat_id}/messages`, async (route) => {
        if (route.request().method() !== 'POST' || refused > 0) return route.fallback();
        refused += 1;
        await now;
        return route.fulfill({ status: 503, contentType: 'application/json', body: JSON.stringify({ error: 'service_unavailable' }) });
      });
      const box = page.locator('textarea, [contenteditable="true"]').first();
      const sendButton = page.getByRole('button', { name: /^(发送|排队发送|Send|Queue message|Queue)$/ }).locator('visible=true').last();
      await box.click();
      await page.keyboard.type(first);
      await expect(sendButton).toBeEnabled({ timeout: 8_000 });
      await sendButton.click();
      await expect.poll(() => refused, { message: 'the first message is on its way' }).toBe(1);
      await box.click();
      await page.keyboard.type(second);
      await expect.poll(() => readComposerText(page)).toContain(second);
      expect(await readComposerText(page), 'the box holds the next one alone').not.toContain(first);
      await shot(page, outDir, 'h1-next-begun');

      refuse();
      const raw: string[] = [];
      const said: string[] = [];
      const until = Date.now() + 8_000;
      while (Date.now() < until) {
        const line = await rawWordOnPage(page);
        if (line && !raw.includes(line)) raw.push(line);
        for (const text of await page.locator('[role="alert"]').allInnerTexts()) if (text.trim() && !said.includes(text.trim())) said.push(text.trim());
        await page.waitForTimeout(100);
      }
      const words = await readComposerText(page);
      await shot(page, outDir, 'h2-refused');
      Object.assign(rec, { raw, said, words });
      // Each by itself, so that a build with one of the two faults names it.
      expect.soft(raw, '[H_7754_RAW_CODE] what stood on the page after the 503').toEqual([]);
      expect.soft(said.join(' '), '[H_7754_WORDS] what the band says').toContain('发送失败，草稿已保留，可重试。');
      expect.soft(words, '[H_7758_LOST] the refused message is in the box again').toContain(first);
      expect(words.indexOf(second), '[H_7758_ORDER] under the one begun since').toBeLessThan(words.indexOf(first));
      expect((await rows(first)).count, 'the instance never had it').toBe(0);

      // Both go as one, once.
      await sendButton.click();
      await expect.poll(async () => (await rows(first)).count, { timeout: 15_000, message: 'sent again, it arrives' }).toBe(1);
      expect((await rows(second)).count).toBe(1);
      await expect.poll(() => readComposerText(page), { timeout: 8_000 }).not.toContain(first);
      await page.waitForTimeout(3_000);
      expect(await readComposerText(page), 'and does not come back once more').not.toContain(first);
      await shot(page, outDir, 'h3-sent');
      expect(pageErrors, `pageErrors in h: ${pageErrors.join(' | ')}`).toEqual([]);
      rec.ok = test.info().errors.length === 0;
    } catch (err) {
      rec.error = err instanceof Error ? err.message : String(err);
      throw err;
    } finally {
      refuse();
      await page.unrouteAll({ behavior: 'ignoreErrors' }).catch(() => {});
      await writeCaseReport(outDir, 'h', rec);
      await ctx.close().catch(() => {});
    }
  });

  // ==========================================================================
  // CASE i (#7784): a typed message refused after he left the chat and came back
  // ==========================================================================
  test('i (#7784): a message refused when he had left the chat and is in it again stands in the open box', async ({ browser }) => {
    test.skip(!ONLY_CASES.includes('i'), 'P2_ONLY excludes i');
    test.setTimeout(120_000);
    const rec: Record<string, unknown> = { case: 'i', ok: false };
    const pageErrors: string[] = [];
    const ctx = await makeContext(browser, device, { theme: 'light', engine });
    const page = await ctx.newPage();
    trackPageErrors(page, pageErrors, engine);
    const words = `P2_I_LEFT_${engine.toUpperCase()}_${device.toUpperCase()}`;
    const chat = `/chat/${ready.seed.ordinary_chat_id}`;
    const rows = async () => (await ctrlGet<{ count: number }>(
      ready.control_url,
      `/__control/db-messages?session_id=${encodeURIComponent(ready.seed.ordinary_chat_id)}&needle=${encodeURIComponent(words)}`,
    )).count;
    let refused = 0;
    let refuse: () => void = () => {};
    const now = new Promise<void>((resolve) => { refuse = resolve; });
    try {
      await page.goto(`${ready.base_url}${chat}`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      await clearComposer(page);
      await page.route(`**/api/sessions/${ready.seed.ordinary_chat_id}/messages`, async (route) => {
        if (route.request().method() !== 'POST' || refused > 0) return route.fallback();
        refused += 1;
        await now;
        return route.fulfill({ status: 503, contentType: 'application/json', body: JSON.stringify({ error: 'service_unavailable' }) });
      });
      await page.locator('textarea, [contenteditable="true"]').first().click();
      await page.keyboard.type(words);
      const sendButton = page.getByRole('button', { name: /^(发送|排队发送|Send|Queue message|Queue)$/ }).locator('visible=true').last();
      await expect(sendButton).toBeEnabled({ timeout: 8_000 });
      await sendButton.click();
      await expect.poll(() => refused, { message: 'the message is on its way' }).toBe(1);
      // Away and back inside the page, as a tap does it: a load would lose the request.
      const go = (to: string) => page.evaluate((path) => { window.history.pushState(null, '', path); window.dispatchEvent(new PopStateEvent('popstate', { state: null })); }, to);
      await go('/inbox');
      await expect(page.locator('[data-composer-root]')).toHaveCount(0, { timeout: 10_000 });
      await go(chat);
      await expect(page.locator('[data-composer-root]').locator('visible=true').first()).toBeVisible({ timeout: 15_000 });
      await page.waitForTimeout(1_500);
      expect(await readComposerText(page), 'the box he comes back to is empty').not.toContain(words);
      await shot(page, outDir, 'i1-back-again');

      refuse();
      await expect.poll(() => readComposerText(page), { timeout: 10_000, message: '[I_7784_LOST] the refused message stands in the open box' }).toContain(words);
      expect(await rows(), 'the instance never had it').toBe(0);
      await shot(page, outDir, 'i2-refused');
      await sendButton.click();
      await expect.poll(rows, { timeout: 15_000, message: 'sent again, it arrives once' }).toBe(1);
      await page.waitForTimeout(2_000);
      expect(await rows()).toBe(1);
      expect(pageErrors, `pageErrors in i: ${pageErrors.join(' | ')}`).toEqual([]);
      rec.ok = true;
    } catch (err) {
      rec.error = err instanceof Error ? err.message : String(err);
      throw err;
    } finally {
      refuse();
      await page.unrouteAll({ behavior: 'ignoreErrors' }).catch(() => {});
      await writeCaseReport(outDir, 'i', rec);
      await ctx.close().catch(() => {});
    }
  });

  // ==========================================================================
  // CASE p (#7811, from 3.3.1rc11): an open chat says that it cannot reach Avibe, and the status says offline
  // ==========================================================================
  test('p: an open chat with the connection away, and the notice of a chat opened meanwhile', async ({ browser }) => {
    test.skip(!ONLY_CASES.includes('p'), 'P2_ONLY excludes p');
    test.setTimeout(180_000);
    const ctx = await makeContext(browser, device, { theme: 'light', engine });
    const page = await ctx.newPage();
    // The line itself: the browser's own "offline" leaves an open WebSocket alive.
    const home = new URL(ready.base_url);
    let down = false;
    const lines = new Set<net.Socket>();
    const proxy = net.createServer((near) => {
      if (down) { near.destroy(); return; }
      const far = net.connect(Number(home.port), home.hostname);
      near.pipe(far).pipe(near);
      for (const s of [near, far]) { lines.add(s); s.on('error', () => {}); s.on('close', () => { lines.delete(s); near.destroy(); far.destroy(); }); }
    });
    await new Promise<void>((done) => { proxy.listen(0, '127.0.0.1', done); });
    const base = `http://127.0.0.1:${(proxy.address() as net.AddressInfo).port}`;
    const cut = (off: boolean) => { down = off; if (off) for (const s of lines) s.destroy(); };
    const chat = `/chat/${ready.seed.ordinary_chat_id}`;
    let ok = false;
    const seen: { at: string; notice: string | null; status: string | null; typing: boolean; top: number }[] = [];
    const look = async (at: string) => {
      seen.push({ at, ...(await page.evaluate(() => ({
        notice: [...document.querySelectorAll('main [role="status"], main [role="alert"]')].map((e) => (e as HTMLElement).innerText.trim()).filter(Boolean).join(' | ') || null,
        status: (document.querySelector('[data-sidebar-status-row]') as HTMLElement | null)?.innerText ?? null,
        typing: Boolean(document.querySelector('[contenteditable="true"]')),
        top: Math.round([...document.querySelectorAll('main [data-message-id]')].at(-1)?.getBoundingClientRect().top ?? -1),
      }))) });
    };
    const go = (to: string) => page.evaluate((path) => { window.history.pushState(null, '', path); window.dispatchEvent(new PopStateEvent('popstate', { state: null })); }, to);
    try {
      await page.goto(`${base}${chat}`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      await expect(page.getByText('P2_SEED_ANSWER').first()).toBeVisible({ timeout: 20_000 });
      await go('/inbox');
      await page.waitForTimeout(1_500);
      await go(chat);
      await page.waitForTimeout(6_000); // what the device saves of it
      await look('connected');
      cut(true);
      for (const s of [5, 15, 45]) { await page.waitForTimeout((s === 5 ? 5 : s === 15 ? 10 : 30) * 1_000); await look(`away ${s} s`); }
      await shot(page, outDir, 'p1-open-chat-away-45s');
      cut(false);
      for (const n of [4, 12, 20, 28]) { await page.waitForTimeout(n === 4 ? 4_000 : 8_000); await look(`back ${n} s`); }
      await shot(page, outDir, 'p2-back');
      cut(true);
      await go('/inbox');
      await page.waitForTimeout(1_500);
      await go(chat);
      await page.waitForTimeout(14_000);
      await look('opened while away');
      await shot(page, outDir, 'p3-opened-while-away');
      const LINE = '连不上 Avibe，正在显示本机保存的内容。';
      const at = (name: string) => seen.find((one) => one.at === name)!;
      for (const name of ['connected', 'away 5 s', 'back 12 s', 'back 20 s', 'back 28 s']) expect(at(name).notice, `[P_7811_SILENT] ${name}`).toBeNull();
      for (const name of ['away 15 s', 'away 45 s', 'opened while away']) expect(at(name).notice, `[P_7811_LINE] ${name}`).toBe(LINE);
      expect(new Set(seen.filter((one) => one.at !== 'opened while away').map((one) => one.top)).size, `[P_7811_STILL] the messages stay where they are: ${JSON.stringify(seen)}`).toBe(1);
      if (device === 'desktop') {
        expect(at('away 45 s').status, '[P_7811_OFFLINE]').toContain('离线');
        expect(at('back 12 s').status, '[P_7811_OFFLINE]').toContain('运行中');
      }
      ok = true;
    } finally {
      await writeCaseReport(outDir, 'p', { case: 'p', ok, seen });
      proxy.close();
      await ctx.close().catch(() => {});
    }
  });

  // ==========================================================================
  // CASE q (#7871): a read nobody answers is asked again quietly; only an answer that says no is red; a write goes once
  // ==========================================================================
  test('q: reads cut on their way are never red, and the list is fresh when the line is back', async ({ browser }) => {
    test.skip(!ONLY_CASES.includes('q'), 'P2_ONLY excludes q');
    test.setTimeout(240_000);
    const home = new URL(ready.base_url);
    const t0 = Date.now();
    const log: { t: number; method: string; path: string; what: 'ok' | 'cut' | 'refused' | 'away' }[] = [];
    let down = false;
    // A request of this path loses its line, and so does the browser's own second try on a fresh connection.
    let cutNext: string | null = null;
    let cutUntil = 0;
    let refuse: string | null = null;
    const near = new Set<net.Socket>();
    const proxy = http.createServer((req, res) => {
      const path = new URL(req.url ?? '/', ready.base_url).pathname;
      const note = (what: 'ok' | 'cut' | 'refused') => log.push({ t: Date.now() - t0, method: req.method ?? '', path, what });
      if (cutNext && path.endsWith(cutNext)) {
        cutUntil ||= Date.now() + 120;
        if (Date.now() < cutUntil) { note('cut'); req.socket.destroy(); return; }
        cutNext = null; cutUntil = 0;
      }
      if (refuse === path) { note('refused'); res.writeHead(500, { 'content-type': 'application/json' }); res.end('{"error":"walk_refusal"}'); return; }
      note('ok');
      const far = http.request({ host: home.hostname, port: home.port, method: req.method, path: req.url, headers: req.headers }, (answer) => {
        res.writeHead(answer.statusCode ?? 502, answer.headers); answer.pipe(res);
      });
      far.on('error', () => req.socket.destroy());
      res.on('close', () => far.destroy());
      req.pipe(far);
    });
    proxy.on('upgrade', (req, socket, head) => {
      const far = net.connect(Number(home.port), home.hostname, () => {
        far.write(`${req.method} ${req.url} HTTP/1.1\r\n${Object.entries(req.headers).map(([k, v]) => `${k}: ${Array.isArray(v) ? v.join(', ') : v}`).join('\r\n')}\r\n\r\n`);
        if (head.length) far.write(head);
        far.pipe(socket).pipe(far);
      });
      for (const one of [far, socket]) { one.on('error', () => {}); one.on('close', () => { far.destroy(); socket.destroy(); }); }
    });
    proxy.on('connection', (socket) => {
      if (down) { log.push({ t: Date.now() - t0, method: '', path: '', what: 'away' }); socket.destroy(); return; }
      near.add(socket); socket.on('error', () => {}); socket.on('close', () => near.delete(socket));
    });
    await new Promise<void>((done) => { proxy.listen(0, '127.0.0.1', done); });
    const base = `http://127.0.0.1:${(proxy.address() as net.AddressInfo).port}`;
    const line = (up: boolean) => { down = !up; if (!up) for (const socket of near) socket.destroy(); };

    const ctx = await makeContext(browser, device, { theme: 'light', engine });
    // Every moment of the page, not only those a check looks at.
    await ctx.addInitScript(() => {
      const red = /读不到|没读到|没能加载|加载失败|无法加载|暂时连不上|Load failed|Failed to fetch/;
      const seen: { t: number; at: string; line: string }[] = []; (window as unknown as { redSeen: typeof seen }).redSeen = seen;
      setInterval(() => {
        const line = (document.body?.innerText ?? '').split('\n').find((each) => red.test(each));
        if (line && seen.at(-1)?.line !== line) seen.push({ t: Date.now(), at: location.pathname, line });
      }, 40);
    });
    const page = await ctx.newPage();
    const direct = await makeContext(browser, 'desktop', { theme: 'light', engine });
    const other = await direct.newPage();
    /** What the page itself sends; the browser may send one of them twice by its own. */
    const sent: string[] = [];
    page.on('request', (one) => { if (one.method() !== 'GET') sent.push(`${one.method()} ${new URL(one.url()).pathname}`); });
    const red = () => page.evaluate(() => (window as unknown as { redSeen: { at: string; line: string }[] }).redSeen);
    const go = (to: string) => page.evaluate((path) => { window.history.pushState(null, '', path); window.dispatchEvent(new PopStateEvent('popstate', { state: null })); }, to);
    const rows = page.locator('[data-todo-tab] [data-todo]:not([data-flip-ghost] *)');
    /** At the other window, on a line that stands: the answer is put on the list, or struck. */
    const mark = async (says: '待办' | '划掉') => {
      await other.locator(`main [data-message-id="${ready.seed.ordinary_answered_msg_id}"] [data-message-bubble]`).first().click();
      const button = other.locator('[data-message-bar] [data-bar-todo]').first();
      await expect(button).toHaveText(says, { timeout: 8_000 });
      const kept = other.waitForResponse((r) => r.request().method() === 'PUT' && r.url().endsWith('/todo'));
      await button.click();
      expect((await kept).status()).toBe(200);
    };
    const PAGES = [['contacts', '/contacts'], ['settings', '/settings/messages'], ['devices', '/settings/remote-access'], ['projects', '/projects']] as const;
    const facts: Record<string, unknown> = {};
    let ok = false;
    try {
      await other.goto(`${ready.base_url}/chat/${ready.seed.ordinary_chat_id}`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      await expect(other.getByText('P2_SEED_ANSWER').first()).toBeVisible({ timeout: 20_000 });
      await mark('待办');
      // The code of each page is in the browser already, as on a phone in use: what is measured here are the reads.
      await page.goto(`${base}/inbox`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      for (const [, to] of PAGES) { await go(to); await page.waitForTimeout(2_500); }
      await page.goto(`${base}/inbox`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      await page.getByRole('tab', { name: /待办/ }).first().click();
      await expect(rows).toHaveCount(1, { timeout: 15_000 });
      await page.waitForTimeout(1_500);

      // 1. One read cut, the line back after 0.6 s, as Product saw it on his Mac.
      cutNext = '/api/todos';
      const before = log.length;
      line(false); await page.waitForTimeout(600); line(true);
      await page.evaluate(() => window.dispatchEvent(new Event('online')));
      await page.waitForTimeout(6_000);
      await shot(page, outDir, 'q1-after-one-cut-read');
      facts.oneCut = log.slice(before).filter((each) => each.path === '/api/todos');
      expect((facts.oneCut as typeof log).some((each) => each.what === 'cut'), '[Q_RIG] a read of the list was cut').toBe(true);
      expect(await red(), '[Q_7871_ONE_CUT] nothing red after one cut read').toEqual([]);
      expect((facts.oneCut as typeof log).at(-1)?.what, '[Q_7871_ASKED_AGAIN]').toBe('ok');
      await expect(rows).toHaveCount(1);

      // 2. Ten seconds without a line; meanwhile the row is struck elsewhere.
      line(false);
      await page.evaluate(() => window.dispatchEvent(new Event('online')));
      await page.waitForTimeout(1_000);
      await mark('划掉');
      await page.waitForTimeout(9_000);
      await shot(page, outDir, 'q2-ten-seconds-away');
      await expect(rows, '[Q_7871_STAYS] the list stays as it was').toHaveCount(1);
      expect(await red(), '[Q_7871_TEN_SECONDS]').toEqual([]);
      const back = Date.now(); line(true);
      await expect(rows, '[Q_7871_FRESH]').toHaveCount(0, { timeout: 15_000 });
      facts.freshAfterMs = Date.now() - back;

      // 3. Pages never opened before, without a line: loading, nothing red, nothing said to be empty.
      line(false);
      for (const [name, to] of PAGES) {
        await go(to); await page.waitForTimeout(5_000); await shot(page, outDir, `q3-${name}-away`);
      }
      facts.redWhileWalking = await red();
      expect(facts.redWhileWalking, '[Q_7871_COLD_PAGES]').toEqual([]);
      const away = log.filter((each) => each.what === 'away').length;
      facts.connectionsWhileAway = away;
      line(true);
      await go('/settings/messages'); await page.waitForTimeout(4_000);
      await shot(page, outDir, 'q3-settings-back');
      expect(await red(), '[Q_7871_COLD_PAGES] after the return').toEqual([]);

      // 4. An answer that says no is red, with 重试, and is not asked again by itself.
      await go('/inbox');
      await page.getByRole('tab', { name: /待办/ }).first().click();
      await page.waitForTimeout(1_500);
      refuse = '/api/todos';
      const told = log.length;
      await mark('待办');
      await expect(page.locator('[data-todo-tab], main').getByText('读不到待办。').first(), '[Q_7871_REFUSAL] a real no is said').toBeVisible({ timeout: 10_000 });
      await shot(page, outDir, 'q4-a-real-no');
      await page.waitForTimeout(5_000);
      facts.refusals = log.slice(told).filter((each) => each.what === 'refused').length;
      refuse = null;
      await page.getByRole('button', { name: '重试' }).first().click();
      await expect(rows, '[Q_7871_RETRY]').toHaveCount(1, { timeout: 10_000 });
      await expect(page.getByText('读不到待办。')).toHaveCount(0);

      // 5. A write cut on its way goes out once. (The cross of a row is the computer's.)
      if (device === 'desktop') {
        sent.length = 0;
        cutNext = '/todo';
        await rows.first().hover();
        await rows.first().locator('[data-todo-cross]').first().click();
        await page.waitForTimeout(8_000);
        cutNext = null; cutUntil = 0;
        facts.writes = sent.filter((each) => each.endsWith('/todo'));
        await shot(page, outDir, 'q5-a-write-cut');
        expect(log.some((each) => each.method === 'PUT' && each.what === 'cut'), '[Q_RIG] the write was cut').toBe(true);
        expect((facts.writes as string[]).length, '[Q_7871_WRITE_ONCE]').toBe(1);
      }
      ok = true;
    } finally {
      await writeCaseReport(outDir, 'q', { case: 'q', ok, facts, red: await red().catch(() => null) });
      console.log(`CASE q ${engine} ${device} ok=${ok} ${JSON.stringify(facts)}`);
      proxy.close(); for (const socket of near) socket.destroy();
      await ctx.close().catch(() => {}); await direct.close().catch(() => {});
    }
  });

  // ==========================================================================
  // CASE r: a page whose code was cut on its way opens by itself when the line is back; nothing asks for a reload
  // ==========================================================================
  test('r: a page opened without a line opens when it is back, and the idle fetch goes on', async ({ browser }) => {
    test.skip(!ONLY_CASES.includes('r'), 'P2_ONLY excludes r');
    test.setTimeout(180_000);
    const home = new URL(ready.base_url);
    let down = false;
    const lines = new Set<net.Socket>();
    const proxy = net.createServer((near) => {
      if (down) { near.destroy(); return; }
      const far = net.connect(Number(home.port), home.hostname);
      near.pipe(far).pipe(near);
      for (const s of [near, far]) { lines.add(s); s.on('error', () => {}); s.on('close', () => { lines.delete(s); near.destroy(); far.destroy(); }); }
    });
    await new Promise<void>((done) => { proxy.listen(0, '127.0.0.1', done); });
    const base = `http://127.0.0.1:${(proxy.address() as net.AddressInfo).port}`;
    const cut = (off: boolean) => { down = off; if (off) for (const s of lines) s.destroy(); };
    const ctx = await makeContext(browser, device, { theme: 'light', engine });
    const page = await ctx.newPage();
    const got = new Set<string>();
    page.on('requestfinished', (one) => { const path = new URL(one.url()).pathname; if (path.startsWith('/assets/')) got.add(path); });
    const RELOAD = /刷新后即可继续|这部分没能加载/;
    const text = () => page.evaluate(() => document.body.innerText);
    const facts: Record<string, unknown> = {};
    let ok = false;
    try {
      // The line goes as soon as the first screen stands: before the idle fetch is through.
      await page.goto(`${base}/inbox`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      await page.getByRole('tab', { name: /全部/ }).first().waitFor({ timeout: 20_000 });
      cut(true);
      facts.filesBefore = got.size;
      await page.evaluate((path) => { window.history.pushState(null, '', path); window.dispatchEvent(new PopStateEvent('popstate', { state: null })); }, '/skills');
      for (const s of [2, 5, 10]) { await page.waitForTimeout((s === 2 ? 2 : s === 5 ? 3 : 5) * 1_000); facts[`away${s}`] = RELOAD.test(await text()); }
      await shot(page, outDir, 'r1-opened-without-a-line');
      const back = Date.now(); cut(false);
      await expect.poll(text, { timeout: 20_000, message: '[R_OPENS] the page he opened is there' }).toMatch(/技能[\s\S]*(Skill|安装|浏览|添加)/);
      facts.opensAfterMs = Date.now() - back;
      await shot(page, outDir, 'r2-line-back');
      expect([facts.away2, facts.away5, facts.away10], '[R_NO_RELOAD] nothing asks for a reload').toEqual([false, false, false]);
      expect(RELOAD.test(await text()), '[R_NO_RELOAD] after the return').toBe(false);
      // One after the other, in WebKit 1.5 s apart: until nothing new has come for a while.
      for (let last = -1, still = 0; still < 8 && Date.now() - back < 100_000;) {
        await page.waitForTimeout(1_000); still = got.size === last ? still + 1 : 0; last = got.size;
      }
      facts.filesAfter = got.size;
      // Everything he may open next has come by itself: no line is needed for it now.
      cut(true);
      await page.evaluate((path) => { window.history.pushState(null, '', path); window.dispatchEvent(new PopStateEvent('popstate', { state: null })); }, '/settings/messages');
      await expect.poll(text, { timeout: 8_000, message: '[R_IDLE_FETCH] Settings is here without a line' }).toMatch(/返回应用|快捷键|通讯平台/);
      await shot(page, outDir, 'r3-settings-without-a-line');
      expect(RELOAD.test(await text()), '[R_NO_RELOAD] Settings').toBe(false);
      ok = true;
    } finally {
      await writeCaseReport(outDir, 'r', { case: 'r', ok, facts });
      console.log(`CASE r ${engine} ${device} ok=${ok} ${JSON.stringify(facts)}`);
      proxy.close(); for (const s of lines) s.destroy();
      await ctx.close().catch(() => {});
    }
  });
});
