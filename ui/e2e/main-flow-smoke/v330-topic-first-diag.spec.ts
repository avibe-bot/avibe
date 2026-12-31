import { spawn, type ChildProcess } from 'node:child_process';
import fs from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';

import { expect, test, type Page } from '@playwright/test';

type Ready = {
  base_url: string;
  control_url: string;
  standin_url: string;
  standin_key: string;
  version: string;
  avibe_home: string;
};

async function startFresh(): Promise<{ ready: Ready; stop: () => Promise<void> }> {
  const tmpDir = await fs.mkdtemp(path.join(tmpdir(), 'topic-diag-'));
  const readyFile = path.join(tmpDir, 'ready.json');
  const repoRoot = path.resolve(process.cwd(), '..');
  const driver = path.join(repoRoot, 'tests', 'e2e', 'drivers', 'first_ten_min_harness.py');
  const py = process.env.AVIBE_RC9_PYTHON || '';
  if (!py) throw new Error('AVIBE_RC9_PYTHON required');
  const buf: string[] = [];
  const child: ChildProcess = spawn(py, [driver, '--ready-file', readyFile, '--vibe-python', py], {
    cwd: repoRoot,
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  child.stdout?.on('data', (c: Buffer) => buf.push(c.toString('utf8')));
  child.stderr?.on('data', (c: Buffer) => buf.push(c.toString('utf8')));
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
    if (child.exitCode !== null) throw new Error(`harness exited ${child.exitCode}: ${buf.join('').slice(-1500)}`);
    try {
      const raw = await fs.readFile(readyFile, 'utf-8');
      if (raw.trim()) return { ready: JSON.parse(raw) as Ready, stop };
    } catch {}
    await new Promise((r) => setTimeout(r, 300));
  }
  await stop();
  throw new Error('harness timeout');
}

async function shot(page: Page, outDir: string, name: string): Promise<string> {
  await page.waitForTimeout(300);
  await page.screenshot({ path: path.join(outDir, `${name}.png`), fullPage: false });
  const text = await page.evaluate(() => document.body.innerText);
  await fs.writeFile(path.join(outDir, `${name}.txt`), `URL: ${page.url()}\n\n${text}\n`, 'utf-8');
  return text;
}

async function sendMsg(page: Page, text: string): Promise<void> {
  const ed = page.locator('textarea, [contenteditable="true"]').first();
  await expect(ed).toBeVisible({ timeout: 20_000 });
  await ed.click();
  await page.keyboard.type(text);
  const btn = page.locator('button[type="submit"], button[aria-label*="发送"], button[aria-label*="Send"]').last();
  if ((await btn.count()) > 0 && (await btn.isVisible()) && (await btn.isEnabled())) await btn.click();
  else await page.keyboard.press('Enter');
}

test('Diag: Fresh home Topic-First vs Main-First (gate deputy 53390 / release lead 53383)', async ({ browser }) => {
  test.setTimeout(600_000);
  const mode = process.env.DIAG_MODE === 'main-first' ? 'main-first' : 'topic-first';
  const label = process.env.FTM_LABEL || `Diag-${mode}`;
  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/ftm-reports', label);
  await fs.mkdir(outDir, { recursive: true });

  const { ready, stop } = await startFresh();
  let page: Page | null = null;
  let topicAnswered = false;
  let mainAnswered = false;
  let topicUrl = '';
  let topicWaitMs = -1;
  let mainScreenText = '';
  const apiErrors: Array<{ status: number; method: string; url: string }> = [];

  try {
    const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 }, locale: 'zh-CN' });
    page = await ctx.newPage();
    page.on('response', (resp) => {
      if (resp.status() >= 400) apiErrors.push({ status: resp.status(), method: resp.request().method(), url: resp.url() });
    });

    // 1. Fresh clicks-only Setup (exact same steps as NotesFree)
    await page.goto(ready.base_url, { waitUntil: 'domcontentloaded', timeout: 25_000 });
    await expect(page.locator('.onboarding-shell').first()).toBeVisible({ timeout: 20_000 });
    const langBtn = page.locator('header button').filter({ hasText: /中文|English/ }).first();
    if ((await langBtn.count()) > 0 && (await langBtn.innerText()).includes('English')) {
      await langBtn.click();
      await page.locator('[role="menuitem"], [role="option"], button').filter({ hasText: /中文/ }).first().click();
    }
    await page.getByRole('button', { name: /立即开始/ }).first().click();
    await expect(page.getByText(/添加模型供应商/).first()).toBeVisible({ timeout: 20_000 });

    const addBtn = page.getByRole('button', { name: /添加订阅或 API Key/ }).first();
    await expect(addBtn).toBeEnabled({ timeout: 180_000 });
    await addBtn.click();
    const dlg = page.locator('[role="dialog"]').last();
    const apiTab = dlg.locator('button').filter({ hasText: /^API Key$/i }).first();
    if ((await apiTab.count()) > 0 && (await apiTab.isVisible())) await apiTab.click();
    await dlg.locator('input[autocomplete="url"], input[placeholder*="http"]').first().fill(ready.standin_url);
    await dlg.locator('input[type="password"], input[autocomplete="off"]').last().fill(ready.standin_key);
    await page.waitForTimeout(1200);
    await dlg.locator('button[type="submit"], button').filter({ hasText: /^(添加|添加供应商|保存)$/ }).last().click();
    await expect(page.getByText(/已接入模型网关|已连接|个模型/).first()).toBeVisible({ timeout: 120_000 });

    await page.getByRole('button', { name: /继续，选择 AI 助手/ }).first().click();
    await page.locator('button').filter({ hasText: /Claude Sonnet 4\.5|claude-sonnet-4-5/i }).first().click();
    await page.getByRole('button', { name: /进入工作台/ }).first().click();
    await page.getByRole('button', { name: /以后再说，进入工作台|进入工作台/ }).first().click();
    await expect(page.locator('textarea, [contenteditable="true"]').first()).toBeVisible({ timeout: 25_000 });
    await shot(page, outDir, '01-workbench-ready');

    // 2. If main-first control: send 1 message in main chat first and wait for its answer!
    if (mode === 'main-first') {
      await sendMsg(page, 'FTM_MAIN_CTRL 先在主对话发第一句');
      const reMain = /FTM_(?:PARTNER_)?REPLY::[^\n]*FTM_MAIN_CTRL/;
      await expect
        .poll(async () => page!.locator('main [data-message-id]').filter({ hasText: reMain }).count(), {
          timeout: 90_000,
          intervals: [500],
        })
        .toBe(1);
      mainAnswered = true;
      await shot(page, outDir, '02-main-first-answered');
    }

    // 3. Open new topic via + -> 歪比 and send FTM_TOPIC_ONE!
    await page.locator('[data-topics-plus]').first().click();
    const pop = page.locator('[data-radix-popper-content-wrapper], [role="menu"], [role="dialog"]').last();
    await pop.locator('button, [role="menuitem"]').filter({ hasText: /歪比/ }).first().click();
    await expect.poll(() => new URL(page!.url()).pathname.startsWith('/chat/top'), { timeout: 15_000 }).toBe(true);
    topicUrl = page.url();
    await expect(page.locator('textarea, [contenteditable="true"]').first()).toBeVisible({ timeout: 15_000 });
    await shot(page, outDir, '03-topic-opened');

    const t0 = Date.now();
    await sendMsg(page, 'FTM_TOPIC_ONE 在新话题里聊第一件事');
    await shot(page, outDir, '04-topic-sent-t0');

    // Wait up to 180s (gate deputy 53390) for FTM_TOPIC_ONE reply inside THIS topic!
    const reTopic = /FTM_(?:PARTNER_)?REPLY::[^\n]*FTM_TOPIC_ONE/;
    const deadline = Date.now() + 180_000;
    while (Date.now() < deadline) {
      const cnt = await page.locator('main [data-message-id]').filter({ hasText: reTopic }).count();
      if (cnt >= 1) {
        topicAnswered = true;
        topicWaitMs = Date.now() - t0;
        break;
      }
      await page.waitForTimeout(1000);
    }
    await shot(page, outDir, topicAnswered ? '05-topic-answered' : '05-topic-silent-after-180s');

    // 4. ALWAYS click 歪比 (main chat) to inspect what main's "1 unread" actually is!
    const mainBtn = page.locator('aside button[aria-label*="歪比"]').first();
    if ((await mainBtn.count()) > 0 && (await mainBtn.isVisible())) {
      await mainBtn.click();
      await page.waitForTimeout(1500);
      mainScreenText = await shot(page, outDir, '06-main-chat-inspection');
    }

    await ctx.close();
  } finally {
    // ALWAYS collect full standin_requests & full post-run-avibe-home (logs + sqlite)!
    try {
      const infoRes = await fetch(`${ready.control_url}/__control/info`);
      const infoJson = await infoRes.json();
      await fs.writeFile(path.join(outDir, 'standin-info.json'), JSON.stringify(infoJson, null, 2), 'utf-8');
    } catch (e) {
      await fs.writeFile(path.join(outDir, 'standin-info-err.txt'), String(e), 'utf-8');
    }
    try {
      await fetch(`${ready.control_url}/__control/copy-home`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ dest: path.join(outDir, 'post-run-avibe-home') }),
      });
    } catch (e) {
      await fs.writeFile(path.join(outDir, 'copy-home-err.txt'), String(e), 'utf-8');
    }
    await fs.writeFile(
      path.join(outDir, 'report-diag.json'),
      JSON.stringify({
        label,
        mode,
        version: ready.version,
        topicUrl,
        mainAnswered,
        topicAnswered,
        topicWaitMs,
        mainScreenSnippet: mainScreenText.slice(0, 1500),
        apiErrors,
      }, null, 2),
      'utf-8',
    );
    await stop();
  }

  expect(topicAnswered, `${label} (${mode}) must receive FTM_TOPIC_ONE reply inside topic within 180s`).toBe(true);
});
