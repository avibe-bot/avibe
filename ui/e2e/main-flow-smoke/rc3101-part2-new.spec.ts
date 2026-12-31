/**
 * 3.3.1rc1 UI Lead Part 2 — New changes since 3.3.0 (a–f, sesj9ptdac2mk/59317 + 59318):
 *   a. #7391: Waiting message in chat offers NO 「撤回到输入框」 and NO arrow on tap or hover;
 *             positive controls: exact same finder finds the queue row's recall button (pressed -> words in input
 *             & row gone; pressed & leave chat at once -> words wait in that chat's draft on return), AND tapping
 *             an ordinary answered message DOES open its [data-message-bar].
 *   b. #7300: After `+`, letters typed immediately before new topic stands land in the NEW topic's input and
 *             NONE in old chat's; repeated with slow POST /api/sessions, and with Back while POST hangs.
 *             (Negative control: fails on 3.3.0 wheel.)
 *   c. #7294: Spoken message refused with 503 stands EXACTLY once (on its kept voice card, zero duplicate ghost
 *             bubble), and Send on its card sends it once — verified BOTH in UI and server SQLite row count == 1.
 *             (Negative control: fails on 3.3.0 wheel.)
 *   d. #7264: A partner taken out and made again keeps its old name and face; empty groups 「暂停」 and 「已结束」
 *             on the waits page say their exact sentences ("没有暂停的。" / "没有已结束的。").
 *   e. #7292: Setup cards fly to the next step and NEVER land in a black frame, light and dark — screenshots mid-flight
 *             and after flight + borderColor verification.
 *   f. #7392: In a topic with a partner, a failed Turn leaves NO line under his words; the reason stands in main chat.
 */
import { spawn, type ChildProcess } from 'node:child_process';
import fs from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';

import { expect, test, type Browser, type BrowserContext, type Page } from '@playwright/test';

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

// Exact finder for #7391 (used identically for negative assertion on waiting bubble AND positive control on queue row!)
const RECALL_FINDER = 'button[aria-label="撤回到输入框"], button[aria-label="Recall to input"], [data-bar-recall]';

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

async function makeContext(browser: Browser, device: 'desktop' | 'phone', opts: { theme?: 'light' | 'dark'; fakeMic?: boolean } = {}): Promise<BrowserContext> {
  const ctx = await browser.newContext(
    device === 'desktop'
      ? { viewport: DESKTOP, locale: 'zh-CN', colorScheme: opts.theme ?? 'light' }
      : { viewport: PHONE, hasTouch: true, isMobile: true, locale: 'zh-CN', colorScheme: opts.theme ?? 'light' },
  );
  // Stub native + fallback clipboard cleanly; set theme if requested; stub fake WebAudio mic stream for #7294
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

async function typeAndSend(page: Page, text: string): Promise<void> {
  const ed = page.locator('textarea, [contenteditable="true"]').first();
  await expect(ed).toBeVisible({ timeout: 20_000 });
  await ed.click();
  await page.keyboard.type(text);
  const sendBtn = page.locator('button[type="submit"], button[aria-label*="发送"], button[aria-label*="Send"]').last();
  if ((await sendBtn.count()) > 0 && (await sendBtn.isVisible()) && (await sendBtn.isEnabled())) {
    await sendBtn.click();
  } else {
    await page.keyboard.press('Enter');
  }
}

test('Part 2 (a–f): #7391, #7300, #7294, #7264, #7292, #7392', async ({ browser }, testInfo) => {
  test.setTimeout(900_000);
  const engine = testInfo.project.name;
  const device = (process.env.P2_DEVICE === 'phone' ? 'phone' : 'desktop') as 'desktop' | 'phone';
  const onlyCases = (process.env.P2_ONLY || 'a,b,c,d,e,f').split(',').map((s) => s.trim()).filter(Boolean);
  const label = process.env.P2_LABEL || `Part2-${engine}-${device}`;
  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/part2-reports', label);
  await fs.mkdir(outDir, { recursive: true });

  const { ready, stop } = await startHarness();
  const report: Record<string, unknown> = {
    label,
    engine,
    device,
    onlyCases,
    runtime: { version: ready.seed.version, vibe_file: ready.seed.vibe_file },
    cases: {},
    pageErrors: [] as string[],
  };
  const cases = report.cases as Record<string, unknown>;
  const pageErrors = report.pageErrors as string[];

  const ctx = await makeContext(browser, device, { theme: 'light', fakeMic: true });
  const page = await ctx.newPage();
  page.on('pageerror', (e) => pageErrors.push(e.message));

  try {
    if (process.env.TARGET_VERSION) {
      expect(ready.seed.version, 'Installed wheel version must match TARGET_VERSION').toBe(process.env.TARGET_VERSION);
    }

    // ========================================================================
    // CASE a (#7391): No bubble recall on waiting user message; positive controls on queue row & answered bubble
    // ========================================================================
    if (onlyCases.includes('a')) {
      const ordUrl = `${ready.base_url}/chat/${ready.seed.ordinary_chat_id}`;
      await page.goto(ordUrl, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      await expect(page.locator(`main [data-message-id="${ready.seed.ordinary_answered_msg_id}"]`).first()).toBeVisible({ timeout: 20_000 });

      // Positive control #2 (UI lead 59318): tapping an ordinary answered message DOES open [data-message-bar]!
      const answeredBubble = page.locator(`main [data-message-id="${ready.seed.ordinary_answered_msg_id}"] [data-message-bubble]`).first();
      await answeredBubble.click();
      await expect(page.locator('[data-message-bar][role="toolbar"]').first(), 'Positive control #2: tapping ordinary answered message must open [data-message-bar]').toBeVisible({ timeout: 8_000 });
      await shot(page, outDir, 'a1-posctrl-answered-bar-open');
      await page.keyboard.press('Escape');
      await expect(page.locator('[data-message-bar][role="toolbar"]')).toHaveCount(0, { timeout: 6_000 });

      // Slow the stand-in so Turn 1 stays busy while we check waiting bubble & queue row!
      await ctrlPost(ready.control_url, '/__control/set-delay', { delay_ms: 15_000 });

      // Step a-i: In partner chat (`ses_main`), send message 1 (runs slowly), then message 2 (waits in chat as bubble!)
      await page.goto(`${ready.base_url}/chat/ses_main`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      await typeAndSend(page, 'P2_A_TURN1_BUSY 伙伴正在忙的第一句');
      await expect(page.locator('main [data-message-id]').filter({ hasText: 'P2_A_TURN1_BUSY' }).first()).toBeVisible({ timeout: 15_000 });
      await typeAndSend(page, 'P2_A_WAITING_BUBBLE 等着伙伴读的第二句');
      const waitingRow = page.locator('main [data-message-id]').filter({ hasText: 'P2_A_WAITING_BUBBLE' }).first();
      await expect(waitingRow, 'Waiting user message bubble must stand in partner chat').toBeVisible({ timeout: 15_000 });

      // Tap AND (on desktop) hover the waiting bubble -> assert ZERO 「撤回到输入框」 and ZERO recall arrow!
      const waitingBubble = waitingRow.locator('[data-own-bubble], [data-message-bubble]').first();
      if (device === 'desktop') {
        await waitingBubble.hover();
        await page.waitForTimeout(300);
        expect(await page.locator(RECALL_FINDER).count(), '#7391: hovering waiting message bubble must offer NO Recall to input button').toBe(0);
        await shot(page, outDir, 'a2-waiting-bubble-hover-no-recall');
      }
      await waitingBubble.click();
      await page.waitForTimeout(300);
      expect(await page.locator(RECALL_FINDER).count(), '#7391: tapping waiting message bubble must offer NO Recall to input button').toBe(0);
      await shot(page, outDir, 'a3-waiting-bubble-tap-no-recall');

      // Step a-ii (Positive control #1): In ordinary chat with busy Turn 1, queue row above input STILL has Recall!
      await page.goto(ordUrl, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      await typeAndSend(page, 'P2_A_ORD_BUSY 普通对话占住第一轮');
      await expect(page.locator('main [data-message-id]').filter({ hasText: 'P2_A_ORD_BUSY' }).first()).toBeVisible({ timeout: 15_000 });
      await typeAndSend(page, 'P2_A_QUEUE_RECALL_1 排在队里的第一句');
      const qRow = page.locator('[data-queue-row="true"]').filter({ hasText: 'P2_A_QUEUE_RECALL_1' }).first();
      await expect(qRow, 'Second message in busy ordinary chat must appear in [data-queue-row="true"]').toBeVisible({ timeout: 15_000 });
      const recallBtn = qRow.locator(RECALL_FINDER).first();
      await expect(recallBtn, 'Positive control #1: EXACT same recall finder MUST find queue row Recall button').toBeVisible({ timeout: 8_000 });
      await shot(page, outDir, 'a4-posctrl-queue-row-recall-visible');

      // Press Recall -> words land in input and queue row disappears!
      await recallBtn.click();
      await expect(qRow, 'Pressing Recall on queue row must remove the row').toHaveCount(0, { timeout: 10_000 });
      await expect.poll(() => readComposerText(page), { timeout: 8_000 }).toContain('P2_A_QUEUE_RECALL_1');
      await shot(page, outDir, 'a5-recalled-into-input');

      // Press Recall & leave chat AT ONCE -> words must wait in that chat's draft on coming back!
      const ed = page.locator('textarea, [contenteditable="true"]').first();
      await ed.click();
      await page.keyboard.press('ControlOrMeta+A');
      await page.keyboard.press('Backspace');
      await typeAndSend(page, 'P2_A_QUEUE_DRAFT_LEAVE 撤回立刻离开的草稿');
      const qRow2 = page.locator('[data-queue-row="true"]').filter({ hasText: 'P2_A_QUEUE_DRAFT_LEAVE' }).first();
      await expect(qRow2).toBeVisible({ timeout: 15_000 });
      // Slow DELETE /queue/* slightly so navigating away lands mid-flight / right after recall
      await page.route('**/api/sessions/*/queue/*', async (route) => {
        if (route.request().method() === 'DELETE') {
          await new Promise((r) => setTimeout(r, 400));
        }
        await route.continue();
      });
      await qRow2.locator(RECALL_FINDER).first().click();
      // Leave chat immediately to /contacts (SPA click!) then come back to ordUrl!
      await page.locator('a[href="/contacts"], button[aria-label*="通讯录"]').locator('visible=true').first().click().catch(async () => {
        await page.goto(`${ready.base_url}/contacts`, { waitUntil: 'domcontentloaded' });
      });
      await page.waitForTimeout(900);
      await page.unrouteAll({ behavior: 'ignoreErrors' });
      await page.goto(ordUrl, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      await expect.poll(() => readComposerText(page), { timeout: 12_000, message: 'Recalled words after leaving chat at once must stand in that chat draft on return' }).toContain('P2_A_QUEUE_DRAFT_LEAVE');
      await shot(page, outDir, 'a6-recalled-draft-kept-on-return');

      await ctrlPost(ready.control_url, '/__control/set-delay', { delay_ms: 0 });
      cases['a_7391'] = { ok: true, posCtrlAnsweredBar: true, posCtrlQueueRecall: true, waitingBubbleRecallCount: 0, draftPreservedOnLeave: true };
    }

    // ========================================================================
    // CASE b (#7300): Fast typing after `+`, slow POST /api/sessions, and Back while hanging
    // ========================================================================
    if (onlyCases.includes('b')) {
      const ordUrl = `${ready.base_url}/chat/${ready.seed.ordinary_chat_id}`;
      await page.goto(ordUrl, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      // Clear composer draft in old chat first
      const edOld = page.locator('textarea, [contenteditable="true"]').first();
      await expect(edOld).toBeVisible({ timeout: 15_000 });
      await edOld.click();
      await page.keyboard.press('ControlOrMeta+A');
      await page.keyboard.press('Backspace');
      await page.waitForTimeout(200);

      // Helper to click `+` and pick partner `歪比`
      const openPlusPickPartner = async () => {
        const plus = page.locator('[data-topics-plus], button[aria-label*="新建"]').locator('visible=true').first();
        await expect(plus).toBeVisible({ timeout: 15_000 });
        await plus.click();
        const pop = page.locator('[data-radix-popper-content-wrapper], [role="menu"], [role="dialog"]').last();
        await pop.locator('button, [role="menuitem"]').filter({ hasText: /歪比|Vibey/i }).first().click();
      };

      // b1: Normal speed — type immediately after picking partner -> lands in NEW topic's input, NONE in old chat!
      await openPlusPickPartner();
      await page.keyboard.type('P2_B1_FAST_CARRY');
      await expect.poll(() => new URL(page.url()).pathname.startsWith('/chat/top'), { timeout: 15_000 }).toBe(true);
      await expect.poll(() => readComposerText(page), { timeout: 10_000, message: '#7300 b1: letters typed right after + must land in NEW topic input' }).toContain('P2_B1_FAST_CARRY');
      await shot(page, outDir, 'b1-fast-carry-in-new-topic');
      await page.goto(ordUrl, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      await page.waitForTimeout(400);
      expect(await readComposerText(page), '#7300 b1: old chat input must NOT receive P2_B1_FAST_CARRY').not.toContain('P2_B1_FAST_CARRY');

      // b2: Slow POST /api/sessions (2200ms) — type while POST is still in flight -> lands in NEW topic, NONE in old!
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
      await expect.poll(() => readComposerText(page), { timeout: 10_000, message: '#7300 b2: letters typed during slow POST /api/sessions must land in NEW topic input' }).toContain('P2_B2_SLOW_POST_CARRY');
      await shot(page, outDir, 'b2-slow-post-carry-in-new-topic');
      await page.unrouteAll({ behavior: 'ignoreErrors' });
      await page.goto(ordUrl, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      await page.waitForTimeout(400);
      expect(await readComposerText(page), '#7300 b2: old chat input must NOT receive P2_B2_SLOW_POST_CARRY').not.toContain('P2_B2_SLOW_POST_CARRY');

      // b3: Back while POST /api/sessions hangs -> old chat stays shielded & clean!
      let releaseHang: (() => void) | null = null;
      await page.route('**/api/sessions', async (route) => {
        if (route.request().method() === 'POST' && new URL(route.request().url()).pathname === '/api/sessions') {
          await new Promise<void>((resolve) => {
            releaseHang = resolve;
            setTimeout(resolve, 6000);
          });
        }
        await route.continue();
      });
      await openPlusPickPartner();
      await page.waitForTimeout(150);
      await page.keyboard.type('P2_B3_BACK_WHILE_HANG');
      await page.goBack({ waitUntil: 'domcontentloaded' }).catch(() => {});
      await page.waitForTimeout(600);
      if (releaseHang) (releaseHang as () => void)();
      await page.unrouteAll({ behavior: 'ignoreErrors' });
      await page.goto(ordUrl, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      await page.waitForTimeout(500);
      expect(await readComposerText(page), '#7300 b3: old chat must NOT receive letters typed before Back while POST hung').not.toContain('P2_B3_BACK_WHILE_HANG');
      await shot(page, outDir, 'b3-back-while-hang-old-chat-clean');
      cases['b_7300'] = { ok: true, fastCarry: true, slowPostCarry: true, backWhileHangClean: true };
    }

    // ========================================================================
    // CASE c (#7294): Spoken message refused with 503 stands ONCE, Send on card sends ONCE (UI + SQLite count == 1)
    // ========================================================================
    if (onlyCases.includes('c')) {
      const spokenToken = `P2_VOICE_503_${engine.toUpperCase()}_${device.toUpperCase()}`;
      await ctrlPost(ready.control_url, '/__control/set-asr-text', { text: `${spokenToken} 语音卡片五零三重发一次` });
      await page.goto(`${ready.base_url}/chat/${ready.seed.ordinary_chat_id}`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      await expect(page.locator('textarea, [contenteditable="true"]').first()).toBeVisible({ timeout: 15_000 });

      // Intercept POST /api/sessions/<ord>/messages ONCE with 503!
      let intercepted503 = 0;
      const targetPath = `/api/sessions/${ready.seed.ordinary_chat_id}/messages`;
      await page.route('**/api/sessions/*/messages', async (route) => {
        if (route.request().method() === 'POST' && new URL(route.request().url()).pathname === targetPath && intercepted503 === 0) {
          intercepted503 += 1;
          await route.fulfill({ status: 503, contentType: 'application/json', body: JSON.stringify({ error: 'service_unavailable' }) });
          return;
        }
        await route.continue();
      });

      // Trigger real hold-to-talk on the empty unfocused composer (hold 1600ms -> release -> sends transcribed text -> hits 503!)
      const holdBtn = page.locator('button[aria-label*="按住说话"], button[aria-label*="Hold to talk"], button[aria-label*="语音"], [data-hold-to-talk]').locator('visible=true').first();
      await expect(holdBtn, '#7294: Hold-to-talk voice button must be visible on empty composer').toBeVisible({ timeout: 15_000 });
      const box = await holdBtn.boundingBox();
      if (!box) throw new Error('Hold-to-talk button has no boundingBox');
      await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
      await page.mouse.down();
      await page.waitForTimeout(1600);
      await page.mouse.up();

      // Wait for 503 refusal & verify the spoken message stands EXACTLY ONCE (on kept voice card, zero duplicate ghost bubble!)
      await expect.poll(() => intercepted503, { timeout: 20_000, message: 'Voice send must hit our 503 route once' }).toBe(1);
      await expect(page.getByText(spokenToken, { exact: false }).first(), '#7294: Refused 503 spoken text must stand on kept voice card').toBeVisible({ timeout: 15_000 });
      await page.waitForTimeout(600);
      const visibleMatchesAfter503 = await page.getByText(spokenToken, { exact: false }).locator('visible=true').count();
      expect(visibleMatchesAfter503, '#7294: Spoken message refused with 503 must stand EXACTLY ONCE (no duplicate ghost bubble!)').toBe(1);
      await shot(page, outDir, 'c1-voice-503-stands-once');

      // Click Send on the kept voice card -> sends ONCE -> UI shows 1 user bubble & SQLite has EXACTLY 1 row!
      const cardSendBtn = page.locator('button').filter({ hasText: /^(发送|Send)$/i }).locator('visible=true').first();
      await expect(cardSendBtn, '#7294: Kept voice card must offer visible Send button').toBeVisible({ timeout: 10_000 });
      await cardSendBtn.click();
      await expect.poll(async () => {
        const res = await ctrlGet<{ count: number }>(ready.control_url, `/__control/db-messages?session_id=${encodeURIComponent(ready.seed.ordinary_chat_id)}&needle=${encodeURIComponent(spokenToken)}`);
        return res.count;
      }, { timeout: 20_000, message: '#7294: Server SQLite must store spoken message after clicking Send on card' }).toBe(1);
      await page.waitForTimeout(800);
      const dbFinal = await ctrlGet<{ count: number; rows: unknown[] }>(ready.control_url, `/__control/db-messages?session_id=${encodeURIComponent(ready.seed.ordinary_chat_id)}&needle=${encodeURIComponent(spokenToken)}`);
      expect(dbFinal.count, '#7294: Server SQLite must hold EXACTLY 1 row for the spoken message').toBe(1);
      const uiUserBubbles = await page.locator('main [data-message-id]').filter({ hasText: spokenToken }).filter({ hasNotText: 'P2_REPLY::' }).count();
      expect(uiUserBubbles, '#7294: UI transcript must show EXACTLY 1 user bubble for the spoken message').toBe(1);
      await shot(page, outDir, 'c2-voice-card-sent-once');
      await page.unrouteAll({ behavior: 'ignoreErrors' });
      cases['c_7294'] = { ok: true, intercepted503, visibleMatchesAfter503, uiUserBubbles, serverRowCount: dbFinal.count };
    }

    // ========================================================================
    // CASE d (#7264): Retired partner keeps old name & face when made again; empty 「暂停」 & 「已结束」 say their sentence
    // ========================================================================
    if (onlyCases.includes('d')) {
      // d1: Partner taken out and made again keeps old name & face
      await page.goto(`${ready.base_url}/`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      const addBotBtn = page.locator('button[aria-label*="添加伙伴"], button[aria-label*="Add Bot"], aside button').filter({ hasText: /添加|Add/i }).locator('visible=true').first();
      await expect(addBotBtn, '#7264: Add partner button must be visible').toBeVisible({ timeout: 15_000 });
      await addBotBtn.click();
      const dlg = page.locator('[role="dialog"]').last();
      await expect(dlg).toBeVisible({ timeout: 10_000 });
      const nameInput = dlg.locator('input').first();
      await nameInput.fill('老友阿木');
      // Pick an explicit emoji face (🦊 or first emoji button in avatar picker)
      const avatarTrigger = dlg.locator('button[aria-label*="头像"], button[aria-label*="avatar"], button[aria-label*="图标"]').first();
      let pickedEmoji = '';
      if ((await avatarTrigger.count()) > 0 && (await avatarTrigger.isVisible())) {
        await avatarTrigger.click();
        await page.waitForTimeout(300);
        const emojiChoice = page.locator('[role="dialog"] button, [data-radix-popper-content-wrapper] button').filter({ hasText: /🦊|🐱|🦉|🚀|🌟/ }).first();
        if ((await emojiChoice.count()) > 0 && (await emojiChoice.isVisible())) {
          pickedEmoji = ((await emojiChoice.innerText()) || '').trim();
          await emojiChoice.click();
        }
      }
      await dlg.locator('button[type="submit"], button').filter({ hasText: /^(添加|创建|保存|Add|Create)$/i }).last().click();
      await expect(dlg).toHaveCount(0, { timeout: 15_000 });
      await expect(page.getByText('老友阿木', { exact: false }).first()).toBeVisible({ timeout: 15_000 });
      await shot(page, outDir, 'd1a-partner-created');

      // Remove/retire 「老友阿木」 via Contacts -> Partner card -> edit/remove
      await page.goto(`${ready.base_url}/contacts`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      await page.getByText('老友阿木', { exact: false }).first().click();
      await page.waitForTimeout(400);
      const removePartnerBtn = page.locator('button').filter({ hasText: /移除伙伴|取消伙伴|不再是伙伴|Remove Bot|Remove partner/i }).locator('visible=true').first();
      await expect(removePartnerBtn, '#7264: Partner card must offer Remove partner button').toBeVisible({ timeout: 15_000 });
      await removePartnerBtn.click();
      const confirmRemove = page.locator('[role="dialog"] button, [role="alertdialog"] button').filter({ hasText: /移除|确认|Remove|Confirm/i }).last();
      if ((await confirmRemove.count()) > 0 && (await confirmRemove.isVisible())) {
        await confirmRemove.click();
      }
      await page.waitForTimeout(700);
      await shot(page, outDir, 'd1b-partner-removed');

      // Make it a partner again via Add partner -> Existing Agent tab -> pick former agent -> verify name & face prefilled!
      await page.goto(`${ready.base_url}/`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      await addBotBtn.click();
      const dlg2 = page.locator('[role="dialog"]').last();
      await expect(dlg2).toBeVisible({ timeout: 10_000 });
      const existingTab = dlg2.locator('button, [role="tab"]').filter({ hasText: /已有|现有|Existing/i }).first();
      await expect(existingTab, '#7264: Add partner dialog must offer Existing Agent tab').toBeVisible({ timeout: 10_000 });
      await existingTab.click();
      const agentRadio = dlg2.locator('[role="radio"]').first();
      await expect(agentRadio).toBeVisible({ timeout: 10_000 });
      await agentRadio.click();
      await page.waitForTimeout(300);
      const restoredName = await dlg2.locator('input').first().inputValue();
      expect(restoredName, '#7264: Re-adding former partner must restore its old name 老友阿木').toBe('老友阿木');
      if (pickedEmoji) {
        expect(await dlg2.innerText(), '#7264: Re-adding former partner must restore its old emoji face').toContain(pickedEmoji);
      }
      await shot(page, outDir, 'd1c-partner-restored-name-and-face');
      await dlg2.locator('button[type="submit"], button').filter({ hasText: /^(添加|创建|保存|Add|Create)$/i }).last().click();
      await expect(dlg2).toHaveCount(0, { timeout: 15_000 });

      // d2: Waits page empty 「暂停」 & 「已结束」 groups say their exact sentences!
      await page.goto(`${ready.base_url}/contacts`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      const waitsLink = page.locator('a, button').filter({ hasText: /定时和等待|Waits/i }).locator('visible=true').first();
      await expect(waitsLink, '#7264: Contacts page must offer 定时和等待 entry').toBeVisible({ timeout: 15_000 });
      await waitsLink.click();
      const pausedTab = page.locator('button, [role="tab"]').filter({ hasText: /暂停|Paused/i }).locator('visible=true').first();
      await expect(pausedTab, '#7264: Waits page must show 暂停 tab when an active task exists').toBeVisible({ timeout: 15_000 });
      await pausedTab.click();
      await expect(page.getByText(/没有暂停的。|Nothing is paused\./).first(), '#7264: Empty 暂停 group must say 没有暂停的。').toBeVisible({ timeout: 10_000 });
      await shot(page, outDir, 'd2a-waits-empty-paused');

      const finishedTab = page.locator('button, [role="tab"]').filter({ hasText: /已结束|Finished|Ended/i }).locator('visible=true').first();
      await expect(finishedTab).toBeVisible({ timeout: 10_000 });
      await finishedTab.click();
      await expect(page.getByText(/没有已结束的。|Nothing has ended yet\./).first(), '#7264: Empty 已结束 group must say 没有已结束的。').toBeVisible({ timeout: 10_000 });
      await shot(page, outDir, 'd2b-waits-empty-finished');
      cases['d_7264'] = { ok: true, restoredName, pickedEmoji, emptyPausedOk: true, emptyFinishedOk: true };
    }

    // ========================================================================
    // CASE e (#7292): Setup card flight — NO black frame mid-flight or after, light AND dark!
    // ========================================================================
    if (onlyCases.includes('e')) {
      const setupInst = await ctrlPost<{ url: string; version: string }>(ready.control_url, '/__control/start-setup-e', {});
      const flightResults: Record<string, unknown> = {};
      try {
        for (const theme of ['light', 'dark'] as const) {
          const sCtx = await makeContext(browser, device, { theme });
          const sPage = await sCtx.newPage();
          sPage.on('pageerror', (e) => pageErrors.push(`setup-${theme}: ${e.message}`));
          await sPage.goto(setupInst.url, { waitUntil: 'domcontentloaded', timeout: 25_000 });
          await expect(sPage.locator('.onboarding-shell').first()).toBeVisible({ timeout: 20_000 });
          const startBtn = sPage.getByRole('button', { name: /立即开始|Get started/i }).first();
          await expect(startBtn).toBeVisible({ timeout: 15_000 });
          await startBtn.click();
          // Capture mid-flight (~300ms into the 860ms cubic-bezier card flight!) and sample flying card borders!
          await sPage.waitForTimeout(300);
          const midBorders = await sPage.evaluate(() => {
            const nodes = Array.from(document.querySelectorAll<HTMLElement>('[style*="position: fixed"], .setup-destination, .onboarding-collaboration-card'));
            return nodes.map((n) => {
              const cs = getComputedStyle(n);
              return { cls: n.className.slice(0, 50), borderColor: cs.borderColor, borderTopWidth: cs.borderTopWidth, borderTopColor: cs.borderTopColor };
            });
          });
          await shot(sPage, outDir, `e-${theme}-mid-flight`);
          await sPage.waitForTimeout(900);
          await shot(sPage, outDir, `e-${theme}-after-flight`);
          // Assert no flying card has opaque rgb(0, 0, 0) border when border width > 0
          const blackFrames = midBorders.filter((b) => parseFloat(b.borderTopWidth) > 0 && b.borderTopColor === 'rgb(0, 0, 0)');
          expect(blackFrames, `#7292 (${theme}): Setup flying cards must never wear a black rgb(0,0,0) frame`).toEqual([]);
          flightResults[theme] = { sampled: midBorders.length, blackFramesCount: blackFrames.length };
          await sCtx.close();
        }
      } finally {
        await ctrlPost(ready.control_url, '/__control/stop-setup-e', {}).catch(() => {});
      }
      cases['e_7292'] = { ok: true, ...flightResults };
    }

    // ========================================================================
    // CASE f (#7392): Failed Turn in a partner topic leaves NO line under his words; reason stands in main chat!
    // ========================================================================
    if (onlyCases.includes('f')) {
      await page.goto(`${ready.base_url}/chat/ses_main`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      const plus = page.locator('[data-topics-plus], button[aria-label*="新建"]').locator('visible=true').first();
      await expect(plus).toBeVisible({ timeout: 15_000 });
      await plus.click();
      const pop = page.locator('[data-radix-popper-content-wrapper], [role="menu"], [role="dialog"]').last();
      await pop.locator('button, [role="menuitem"]').filter({ hasText: /歪比|Vibey/i }).first().click();
      await expect.poll(() => new URL(page.url()).pathname.startsWith('/chat/top'), { timeout: 15_000 }).toBe(true);

      // Arm stand-in to return 400 invalid_request_error on this Turn!
      await ctrlPost(ready.control_url, '/__control/set-fail', { fail_next: 1 });
      await typeAndSend(page, 'P2_F_TOPIC_FAIL_7392 话题里这一轮会失败');
      const userRow = page.locator('main [data-message-id]').filter({ hasText: 'P2_F_TOPIC_FAIL_7392' }).first();
      await expect(userRow).toBeVisible({ timeout: 15_000 });

      // Wait until the failure settles (main chat receives the unread failure notice)
      await page.waitForTimeout(3500);
      const topicBodyText = await page.locator('main').first().innerText();
      expect(topicBodyText, '#7392: Failed Turn in partner topic must leave NO "没有回答" / "未收到回答" / "no answer" line under his words').not.toMatch(/没有回答|未收到回答|没有得到回答|got no answer|no answer/i);
      await shot(page, outDir, 'f1-topic-no-unanswered-line');

      // Open main chat (`ses_main`) -> verify the failure reason stands in main chat!
      await page.goto(`${ready.base_url}/chat/ses_main`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      await expect(page.locator('main').getByText(/中断了|拒绝|Interrupted|intentional_part2_turn_failure_7392/i).first(), '#7392: Failure reason must stand in main chat').toBeVisible({ timeout: 15_000 });
      await shot(page, outDir, 'f2-main-chat-holds-reason');
      cases['f_7392'] = { ok: true, topicHasNoUnansweredLine: true, mainChatShowsReason: true };
    }

    expect(pageErrors, `Zero uncaught pageErrors allowed: ${pageErrors.join(' | ')}`).toEqual([]);
  } finally {
    await fs.writeFile(path.join(outDir, 'report-part2.json'), JSON.stringify(report, null, 2), 'utf-8');
    await ctx.close().catch(() => {});
    await stop();
  }
});
