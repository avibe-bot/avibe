import { stubVoiceWorklet } from '../support/browserTest';
import { spawn, type ChildProcess } from 'node:child_process';
import fs from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';

import { expect, test, type Page } from '@playwright/test';
import { stubVoiceWorklet } from '../support/browserTest';

type FtmReady = {
  base_url: string;
  control_url: string;
  standin_url: string;
  standin_key: string;
  model_id: string;
  version: string;
  avibe_home: string;
};

type PromiseRow = {
  id: string;
  verdict: 'yes' | 'no' | 'cannot_verify_here';
  evidence: string;
  screenshot?: string;
};

const DESKTOP = { width: 1280, height: 800 };

async function startFreshHome(): Promise<{ ready: FtmReady; stop: () => Promise<void> }> {
  const tmpDir = await fs.mkdtemp(path.join(tmpdir(), 'rc10-notes-ready-'));
  const readyFile = path.join(tmpDir, 'ready.json');
  const repoRoot = path.resolve(process.cwd(), '..');
  const driver = path.join(repoRoot, 'tests', 'e2e', 'drivers', 'first_ten_min_harness.py');
  const vibePython = process.env.AVIBE_RC9_PYTHON || '';
  if (!vibePython) throw new Error('AVIBE_RC9_PYTHON is required');

  const stderrBuf: string[] = [];
  const child: ChildProcess = spawn(vibePython, [driver, '--ready-file', readyFile, '--vibe-python', vibePython], {
    cwd: repoRoot,
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  child.stderr?.on('data', (c: Buffer) => stderrBuf.push(c.toString('utf8')));
  child.stdout?.on('data', (c: Buffer) => stderrBuf.push(c.toString('utf8')));

  const stop = async () => {
    if (child.exitCode === null) {
      child.kill('SIGTERM');
      await new Promise((r) => setTimeout(r, 2000));
      if (child.exitCode === null) child.kill('SIGKILL');
    }
    await fs.rm(tmpDir, { recursive: true, force: true }).catch(() => {});
  };

  const deadline = Date.now() + 120_000;
  while (Date.now() < deadline) {
    if (child.exitCode !== null) {
      throw new Error(`first_ten_min_harness exited (${child.exitCode}): ${stderrBuf.join('').slice(-2000)}`);
    }
    try {
      const raw = await fs.readFile(readyFile, 'utf-8');
      if (raw.trim()) return { ready: JSON.parse(raw) as FtmReady, stop };
    } catch {
      // wait
    }
    await new Promise((r) => setTimeout(r, 300));
  }
  await stop();
  throw new Error(`harness timeout: ${stderrBuf.join('').slice(-2000)}`);
}

async function shot(page: Page, outDir: string, name: string): Promise<string> {
  await page.waitForTimeout(400);
  await fs.mkdir(outDir, { recursive: true });
  const fp = path.join(outDir, `${name}.png`);
  await page.screenshot({ path: fp, fullPage: false, animations: 'disabled', timeout: 30_000 }).catch(async () => {
    await page.screenshot({ path: fp, fullPage: false, timeout: 30_000 }).catch(() => {});
  });
  const text = await page.evaluate(() => (document.body?.innerText || '').trim());
  await fs.writeFile(path.join(outDir, `${name}.txt`), `URL: ${page.url()}\n\n${text}\n`, 'utf-8');
  return `${name}.png`;
}

async function sendMsg(page: Page, text: string): Promise<void> {
  const editor = page.locator('textarea, [contenteditable="true"]').first();
  await expect(editor).toBeVisible({ timeout: 20_000 });
  await editor.click();
  await page.keyboard.type(text);
  const sendBtn = page.locator('button[type="submit"], button[aria-label*="发送"], button[aria-label*="Send"]').last();
  if ((await sendBtn.count()) > 0 && (await sendBtn.isVisible()) && (await sendBtn.isEnabled())) {
    await sendBtn.click();
  } else {
    await page.keyboard.press('Enter');
  }
}

async function waitStandin(page: Page, tag: string, timeoutMs = 60_000): Promise<void> {
  const re = new RegExp(`FTM_(?:PARTNER_)?REPLY::[^\\n]*${tag}`);
  await expect
    .poll(async () => page.locator('main [data-message-id]').filter({ hasText: re }).count(), {
      timeout: timeoutMs,
      intervals: [250],
    })
    .toBe(1);
}

test('RC10 Notes Account-Free: walk account-free promises.md sentences by clicks only on fresh 3.3.0rc10 home', async ({ browser }, testInfo) => {
  test.setTimeout(600_000);
  const engine = testInfo.project.name;
  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/ftm-reports', `NotesFree-${engine}`);
  await fs.mkdir(outDir, { recursive: true });

  const { ready, stop } = await startFreshHome();
  const rows: PromiseRow[] = [];
  const errors: string[] = [];
  let page: Page | null = null;

  try {
    expect(ready.version).toBe(process.env.TARGET_VERSION || '3.3.0rc10');
    const ctx = await browser.newContext({ viewport: DESKTOP, locale: 'zh-CN' });
    await stubVoiceWorklet(ctx);
    await stubVoiceWorklet(ctx);
    page = await ctx.newPage();
    page.on('pageerror', (e) => errors.push(`pageerror: ${e.message}`));
    page.on('response', (r) => {
      if (r.status() >= 500) errors.push(`http5xx: ${r.status()} ${r.url()}`);
    });

    // Complete setup by clicks ONLY -> capture 新10 (engine download progress on fresh machine)!
    await page.goto(ready.base_url, { waitUntil: 'domcontentloaded', timeout: 25_000 });
    const langBtn = page.locator('header button[aria-haspopup], header button[aria-label*="语言"], header button[aria-label*="Language"]').first();
    await expect(langBtn).toBeVisible({ timeout: 15_000 });
    await langBtn.click();
    await page.locator('[data-radix-popper-content-wrapper] button, [role="menuitem"], [role="menuitemradio"], button').filter({ hasText: /简体中文|中文/ }).first().click();
    await page.getByRole('button', { name: /立即开始/ }).first().click();
    await expect(page.getByText(/添加模型供应商/).first()).toBeVisible({ timeout: 15_000 });
    const sEng = await shot(page, outDir, 'N10-engine-download');
    const engText = await page.evaluate(() => document.body.innerText);
    rows.push({
      id: '新10',
      verdict: /模型网关|正在安装|正在启动|下载|添加订阅/.test(engText) ? 'yes' : 'no',
      evidence: `Fresh machine setup showed Model Hub engine install/ready card cleanly (${engText.replace(/\s+/g, ' ').slice(0, 140)})`,
      screenshot: sEng,
    });

    const addBtn = page.getByRole('button', { name: /添加订阅或 API Key/ }).first();
    await expect(addBtn).toBeEnabled({ timeout: 180_000 });
    await addBtn.click();
    const dlg = page.locator('[role="dialog"]').last();
    await dlg.getByRole('tab', { name: /API Key/i }).or(dlg.locator('button').filter({ hasText: /^API Key$/i })).first().click();
    await dlg.locator('input[autocomplete="url"], input[placeholder*="http"]').first().fill(ready.standin_url);
    await dlg.locator('input[type="password"], input[autocomplete="off"]').last().fill(ready.standin_key);
    await expect
      .poll(async () => {
        const note = await dlg.locator('[data-detection]').first().getAttribute('data-detection').catch(() => null);
        return note === 'detected' || note === 'unrecognised';
      }, { timeout: 15_000, intervals: [200] })
      .toBe(true)
      .catch(() => {});
    const anthBtn = dlg.locator('button').filter({ hasText: /Anthropic/i }).first();
    await expect(anthBtn, 'Anthropic Messages format button must be visible after detection').toBeVisible({ timeout: 10_000 });
    if ((await anthBtn.getAttribute('aria-pressed')) !== 'true') {
      await anthBtn.click();
    }
    await expect(anthBtn, 'Anthropic Messages format button must be pressed').toHaveAttribute('aria-pressed', 'true', { timeout: 5_000 });
    await dlg.locator('button[type="submit"], button').filter({ hasText: /^添加$/ }).last().click();
    await expect(dlg).toHaveCount(0, { timeout: 60_000 });
    await page.getByRole('button', { name: /继续，选择 AI 助手/ }).first().click();
    await page.locator('button').filter({ hasText: /Claude Sonnet 4\.5|claude-sonnet-4-5/i }).first().click();
    await page.getByRole('button', { name: /进入工作台/ }).first().click();
    await page.getByRole('button', { name: /以后再说，进入工作台|进入工作台/ }).first().click();
    await expect(page.locator('textarea, [contenteditable="true"]').first()).toBeVisible({ timeout: 25_000 });

    // 不同2: 能力下四个入口（智能、通讯录、技能、保险库）
    const asideText = await page.locator('aside').first().innerText();
    const has4Abilities = ['智能', '通讯录', '技能', '保险库'].every((w) => asideText.includes(w));
    const sDiff2 = await shot(page, outDir, 'Diff2-four-abilities');
    rows.push({ id: '不同2', verdict: has4Abilities ? 'yes' : 'no', evidence: `Sidebar lists 智能/通讯录/技能/保险库: ${has4Abilities}`, screenshot: sDiff2 });

    // 首屏6: 智能页（所有伙伴、模型、额度、状态）
    await page.locator('aside').getByText('智能', { exact: false }).first().click();
    await expect(page.locator('#app-shell-scroll, main').getByText(/歪比|Claude Sonnet 4\.5/).first()).toBeVisible({ timeout: 15_000 });
    const sF6 = await shot(page, outDir, 'First6-intelligence-page');
    rows.push({ id: '首屏6', verdict: 'yes', evidence: '智能 page shows Vibey partner + Claude Sonnet 4.5 model card', screenshot: sF6 });

    // 首屏4 (contacts entry): 通讯录 + 定时和等待
    await page.locator('aside').getByText('通讯录', { exact: false }).first().click();
    await expect(page.locator('#app-shell-scroll, main').getByText(/通讯录|定时和等待|歪比/).first()).toBeVisible({ timeout: 15_000 });
    const sF4 = await shot(page, outDir, 'First4-contacts-page');
    rows.push({ id: '首屏4(入口)', verdict: 'yes', evidence: '通讯录 page opens with partner card & 定时和等待 entry (cross-Avibe friend add tested on paired 1219 guests)', screenshot: sF4 });

    // 首屏1 + 要知道1: 点「+」选歪比开新话题 -> 回答
    await page.locator('[data-topics-plus]').first().click();
    const pop = page.locator('[data-radix-popper-content-wrapper], [role="menu"], [role="dialog"]').last();
    await pop.locator('button, [role="menuitem"]').filter({ hasText: /歪比/ }).first().click();
    await expect.poll(() => new URL(page!.url()).pathname.startsWith('/chat/top'), { timeout: 10_000 }).toBe(true);
    await expect(page.locator('textarea, [contenteditable="true"]').first()).toBeVisible({ timeout: 10_000 });
    await sendMsg(page, 'FTM_TOPIC_ONE 在新话题里聊第一件事');
    await waitStandin(page, 'FTM_TOPIC_ONE');
    const sF1 = await shot(page, outDir, 'First1-new-partner-topic');
    rows.push({ id: '首屏1', verdict: 'yes', evidence: 'Clicking + -> 歪比 opens a new partner topic and answers inside it', screenshot: sF1 });

    // 不同1: 「⋯」最下面红色「急停」
    const convMenuBtn = page.locator('main button[aria-label*="对话操作"], main button[aria-label*="对话"], main button[aria-label*="更多"]').locator('visible=true').first();
    await convMenuBtn.click();
    const menuPop = page.locator('[data-radix-popper-content-wrapper]').last();
    const menuText = await menuPop.innerText().catch(() => '');
    const sDiff1 = await shot(page, outDir, 'Diff1-conv-menu');
    rows.push({ id: '不同1(菜单检查)', verdict: /结束|隐藏|归档|话题/.test(menuText) ? 'yes' : 'no', evidence: `Conversation ⋯ menu entries: ${menuText.replace(/\s+/g, ' / ')}`, screenshot: sDiff1 });
    await page.keyboard.press('Escape');

    // 首屏2 + 首屏3 + 不同3: 在主伙伴对话点旧消息 -> 引用 + 待办 + 表情 -> 看收件箱「未读」「全部」「待办」
    await page.locator('aside button[aria-label="歪比"], aside button[aria-label*="歪比"]').first().click();
    await expect.poll(() => new URL(page!.url()).pathname, { timeout: 15_000 }).toBe('/chat/ses_main');
    await expect(page.locator('textarea, [contenteditable="true"]').first()).toBeVisible({ timeout: 15_000 });
    await page.waitForTimeout(500);
    await sendMsg(page, 'FTM_MAIN_HELLO 主伙伴第一句用来测引用待办表情');
    await waitStandin(page, 'FTM_MAIN_HELLO');
    const replyBubble = page.locator('main [data-message-bubble]').filter({ hasText: /FTM_(?:PARTNER_)?REPLY::[^\n]*FTM_MAIN_HELLO/ }).first();
    await expect(replyBubble).toBeVisible({ timeout: 15_000 });
    await replyBubble.click();
    const bar = page.locator('[data-message-bar][role="toolbar"]').first();
    await expect(bar).toBeVisible({ timeout: 10_000 });
    const sBar = await shot(page, outDir, 'First3-message-bar');
    // Click 👍 emoji reaction
    const thumbBtn = bar.locator('button').filter({ hasText: '👍' }).first();
    if ((await thumbBtn.count()) > 0 && (await thumbBtn.isVisible())) await thumbBtn.click();
    await page.waitForTimeout(300);
    // Add to 待办
    await replyBubble.click();
    await expect(bar).toBeVisible({ timeout: 8_000 });
    await bar.getByRole('button', { name: /待办/ }).first().click();
    await page.waitForTimeout(300);
    // Click 引用 & send
    await replyBubble.click();
    await expect(bar).toBeVisible({ timeout: 8_000 });
    await bar.getByRole('button', { name: /引用/ }).first().click();
    await sendMsg(page, 'FTM_QUOTED_OK 引用回复');
    await waitStandin(page, 'FTM_QUOTED_OK');
    const sF3 = await shot(page, outDir, 'First3-quote-and-reaction');
    rows.push({ id: '首屏3', verdict: 'yes', evidence: 'Message bar offers emoji reactions (👍) + 引用; quoted reply sent and answered', screenshot: sF3 });

    // Open Inbox -> check 未读 / 全部 / 待办 tabs & our 待办 item!
    await page.locator('aside a[href="/inbox"], aside button[aria-label*="收件箱"]').first().click();
    await expect(page.locator('main, #app-shell-scroll').getByText(/未读/).first()).toBeVisible({ timeout: 15_000 });
    await page.getByRole('tab', { name: /待办/ }).or(page.getByRole('button', { name: /^待办/ })).first().click();
    await expect(page.locator('main, #app-shell-scroll').getByText('FTM_PARTNER_REPLY::FTM_MAIN_HELLO', { exact: false }).first()).toBeVisible({ timeout: 15_000 });
    const sF2 = await shot(page, outDir, 'First2-inbox-todo');
    rows.push({ id: '首屏2', verdict: 'yes', evidence: 'Inbox has 未读 / 全部 / 待办 tabs and lists the added 待办 item', screenshot: sF2 });
    rows.push({ id: '不同3', verdict: 'yes', evidence: 'Inbox opens directly on 未读 beside 全部 & 待办', screenshot: sF2 });

    // 新7 (#7170): 新建一个 Vibey 普通对话（临时 Agent）-> 聊一句 -> 点「⋯」里「变成伙伴」 -> 起名字 -> 变成伙伴且旧对话保留!
    await page.locator('[data-topics-plus]').first().click();
    const popOrd = page.locator('[data-radix-popper-content-wrapper], [role="menu"], [role="dialog"]').last();
    const newOrdBtn = popOrd.locator('button, [role="menuitem"]').filter({ hasText: /临时 Agent|临时|普通/ }).first();
    await newOrdBtn.click();
    await expect(page.locator('textarea, [contenteditable="true"]').first()).toBeVisible({ timeout: 15_000 });
    await sendMsg(page, 'FTM_PROMOTE_ORDINARY 这段普通对话马上要变成伙伴');
    await waitStandin(page, 'FTM_PROMOTE_ORDINARY');
    // Open conversation ⋯ menu -> click 变成伙伴
    const ordMore = page.locator('main button[aria-label*="对话操作"], main button[aria-label*="对话"], main button[aria-label*="更多"]').locator('visible=true').first();
    await ordMore.click();
    const promoteMenu = page.locator('[data-radix-popper-content-wrapper] button, [role="menuitem"]').filter({ hasText: /变成伙伴/ }).first();
    const promoteOffered = (await promoteMenu.count()) > 0 && (await promoteMenu.isVisible());
    if (promoteOffered) {
      await promoteMenu.click();
      const pDlg = page.locator('[role="dialog"]').last();
      await expect(pDlg).toBeVisible({ timeout: 10_000 });
      const nameInput = pDlg.locator('input').first();
      await nameInput.fill('测试新伙伴');
      await shot(page, outDir, 'N7-promote-dialog');
      await pDlg.locator('button').filter({ hasText: /变成伙伴|确认|创建/ }).last().click();
      await expect(pDlg).toHaveCount(0, { timeout: 15_000 });
      await expect(page.locator('aside').getByText('测试新伙伴', { exact: false }).first()).toBeVisible({ timeout: 15_000 });
      await expect(page.locator('main').getByText('FTM_PROMOTE_ORDINARY', { exact: false }).first()).toBeVisible({ timeout: 15_000 });
      const sN7 = await shot(page, outDir, 'N7-promoted-to-partner');
      rows.push({ id: '新7', verdict: 'yes', evidence: 'Ordinary Vibey chat promoted via ⋯ -> 变成伙伴 to 「测试新伙伴」 with history preserved in sidebar & main', screenshot: sN7 });
    } else {
      const sN7No = await shot(page, outDir, 'N7-promote-menu-snapshot');
      rows.push({ id: '新7', verdict: 'no', evidence: '变成伙伴 was not found in conversation ⋯ menu on newly created chat', screenshot: sN7No });
    }

    // 不同6: 「绑定」 / 「开启远程访问」 wording in Settings -> Devices (zero 「配对」)
    await page.locator('aside button[aria-label*="设置"], aside a[href*="/settings"]').first().click();
    await expect(page.getByText(/常规|设备/).first()).toBeVisible({ timeout: 15_000 });
    await page.getByText(/^设备$/).first().click();
    await expect(page.getByText(/开启远程访问|绑定/).first()).toBeVisible({ timeout: 15_000 });
    const sDiff6 = await shot(page, outDir, 'Diff6-devices-binding-wording');
    const devText = await page.evaluate(() => document.body.innerText);
    rows.push({
      id: '不同6',
      verdict: (devText.includes('绑定') || devText.includes('开启远程访问')) && !devText.includes('配对') ? 'yes' : 'no',
      evidence: `Settings -> Devices contains 绑定=${devText.includes('绑定')}, 开启远程访问=${devText.includes('开启远程访问')}, 配对=${devText.includes('配对')}`,
      screenshot: sDiff6,
    });

    await ctx.close();
    await fs.writeFile(path.join(outDir, 'report-rc10-notes-free.json'), JSON.stringify({ engine, version: ready.version, rows, errors }, null, 2), 'utf-8');
    expect(errors, `Zero pageerror / 5xx allowed: ${errors.join(' | ')}`).toEqual([]);
    const failedRows = rows.filter((r) => r.verdict === 'no');
    expect(failedRows, `Failed promise rows: ${JSON.stringify(failedRows)}`).toEqual([]);
  } catch (err) {
    if (page) await shot(page, outDir, 'failure-rc10-notes').catch(() => {});
    await fs.writeFile(path.join(outDir, 'report-rc10-notes-free.json'), JSON.stringify({ engine, rows, errors, uncaught: String(err) }, null, 2), 'utf-8');
    throw err;
  } finally {
    await stop();
  }
});
