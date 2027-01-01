/**
 * 3.3.1rc3 #7262 Walk (sesk4xcxve4ev/61176):
 *   A real background Agent spawned from a foreground chat asks for a real Vault approval (`vibe vault request`):
 *   - Direction 1: Pending card stands in BOTH child session AND parent chat above (NO experimental whiteboard switch!);
 *                  answering (denying) it in the parent chat above settles it in BOTH parent & child!
 *   - Direction 2: Second background worker raises a second Vault approval; answering it in the child session settles
 *                  it in BOTH child & parent above!
 *   - Negative control on 3.3.0 (`P7262_EXPECT_330_NO_MIRROR=1`): child has the card, parent above has ZERO card!
 */
import { spawn, type ChildProcess } from 'node:child_process';
import fs from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';

import { expect, test, type Page } from '@playwright/test';
import { stubVoiceWorklet } from '../support/browserTest';

type Ready = {
  base_url: string;
  control_url: string;
  seed: { parent_id: string; whiteboard_meta: string | null; version: string; vibe_file: string };
};

async function startHarness(): Promise<{ ready: Ready; stop: () => Promise<void> }> {
  const tmpDir = await fs.mkdtemp(path.join(tmpdir(), 'p7262-ready-'));
  const readyFile = path.join(tmpDir, 'ready.json');
  const repoRoot = path.resolve(process.cwd(), '..');
  const driver = path.join(repoRoot, 'tests', 'e2e', 'drivers', 'rc3103_p7262_harness.py');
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
    if (child.exitCode !== null) throw new Error(`p7262 harness exited (${child.exitCode}): ${logs.join('').slice(-2000)}`);
    try {
      const raw = await fs.readFile(readyFile, 'utf-8');
      if (raw.trim()) return { ready: JSON.parse(raw) as Ready, stop };
    } catch {}
    await new Promise((r) => setTimeout(r, 300));
  }
  await stop();
  throw new Error(`p7262 harness timeout: ${logs.join('').slice(-2000)}`);
}

async function sendMessage(page: Page, text: string): Promise<void> {
  const ed = page.locator('textarea, [contenteditable="true"]').first();
  await expect(ed).toBeVisible({ timeout: 20_000 });
  await ed.click();
  await page.keyboard.type(text);
  const sendBtn = page.getByRole('button', { name: /^(发送|排队发送|Send)$/ }).locator('visible=true').last();
  await expect(sendBtn).toBeEnabled({ timeout: 10_000 });
  const postDone = page.waitForResponse(
    (r) => r.request().method() === 'POST' && /\/api\/sessions\/[^/]+\/messages$/.test(new URL(r.url()).pathname),
    { timeout: 15_000 },
  );
  await sendBtn.click();
  await postDone;
}

async function answerVaultCardByDeny(page: Page, reqId: string): Promise<void> {
  const card = page.locator(`[data-request-id="${reqId}"]`).first();
  await expect(card, `Vault card ${reqId} must be visible before answering`).toBeVisible({ timeout: 15_000 });
  const provideBtn = card.getByRole('button', { name: /^(填写|Provide|审阅|Review)$/i }).first();
  await expect(provideBtn).toBeVisible({ timeout: 10_000 });
  await provideBtn.click();
  const dlg = page.locator('[role="dialog"]').last();
  await expect(dlg).toBeVisible({ timeout: 10_000 });
  const denyBtn = dlg.getByRole('button', { name: /^(拒绝|Deny|Reject)$/i }).first();
  await expect(denyBtn, 'VaultSecretDialog must show 拒绝 button').toBeVisible({ timeout: 10_000 });
  await denyBtn.click();
  // Confirm denial dialog ("拒绝这次填写请求？")
  const confirmDeny = page.locator('[role="alertdialog"] button, [role="dialog"] button').filter({ hasText: /^(拒绝|确认拒绝|Deny|Reject|Confirm)$/i }).last();
  if (await confirmDeny.waitFor({ state: 'visible', timeout: 3000 }).then(() => true).catch(() => false)) {
    await confirmDeny.click();
  }
  await expect(page.locator(`[data-request-id="${reqId}"]`)).toHaveCount(0, { timeout: 15_000 });
}

test('#7262: background Agent approval stands in both child and parent above, answering in one settles the other', async ({ browser }, testInfo) => {
  test.setTimeout(360_000);
  const engine = testInfo.project.name;
  const label = process.env.P7262_LABEL || `p7262-${engine}`;
  const isNegCtrl330 = process.env.P7262_EXPECT_330_NO_MIRROR === '1';
  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/p7262-reports', label);
  await fs.mkdir(outDir, { recursive: true });

  const { ready, stop } = await startHarness();
  const report: Record<string, unknown> = { label, engine, isNegCtrl330, seed: ready.seed, steps: {} };
  const steps = report.steps as Record<string, unknown>;
  const pageErrors: string[] = [];

  const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 }, locale: 'zh-CN', colorScheme: 'light' });
  await stubVoiceWorklet(ctx);
  const page = await ctx.newPage();
  page.on('pageerror', (e) => {
    if (engine === 'webkit' && /due to access control checks/i.test(e.message)) return;
    pageErrors.push(e.message);
  });

  const waitVaultReq = async (secretName: string) => {
    let found: { id: string; session_id: string; status: string } | null = null;
    await expect.poll(async () => {
      const r = await fetch(`${ready.control_url}/__control/vault-state?secret_name=${encodeURIComponent(secretName)}`);
      const j = (await r.json()) as { requests: Array<{ id: string; session_id: string; status: string }> };
      const p = j.requests.find((x) => x.status === 'pending');
      if (p) found = p;
      return Boolean(p);
    }, { timeout: 60_000, message: `Background worker must create pending Vault request for ${secretName}` }).toBe(true);
    return found!;
  };

  try {
    if (process.env.TARGET_VERSION) {
      expect(ready.seed.version).toBe(process.env.TARGET_VERSION);
    }
    expect(ready.seed.whiteboard_meta, 'Fresh home must have NO experimental.session-whiteboard switch').toBeNull();

    const parentId = ready.seed.parent_id;
    await page.goto(`${ready.base_url}/chat/${parentId}`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
    await sendMessage(page, 'P7262_RUN_WORKER_1 启动后台助手申请密钥');

    const req1 = await waitVaultReq('P7262_SECRET_ONE');
    expect(req1.session_id).not.toBe(parentId);
    steps.req1 = req1;

    // 1. Child session shows pending card!
    await page.goto(`${ready.base_url}/chat/${req1.session_id}`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
    await expect(page.locator(`[data-request-id="${req1.id}"]`).first()).toBeVisible({ timeout: 20_000 });
    await expect(page.locator(`[data-request-id="${req1.id}"]`).first()).toContainText('P7262_SECRET_ONE');
    await page.screenshot({ path: path.join(outDir, 'p7262-1-child-pending.png') });
    steps.childHasCard1 = true;

    // 2. Parent chat above check!
    await page.goto(`${ready.base_url}/chat/${parentId}`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
    const parentApiResp = await page.request.get(`${ready.base_url}/api/vault/requests?status=pending&session=${encodeURIComponent(parentId)}`);
    expect(parentApiResp.status()).toBe(200);
    const parentApiJson = (await parentApiResp.json()) as { requests?: Array<{ id: string; raised_by_session_id?: string }> };
    const mirrored = (parentApiJson.requests || []).find((r) => r.id === req1.id);

    if (isNegCtrl330) {
      await page.waitForTimeout(800);
      await page.screenshot({ path: path.join(outDir, 'p7262-negctrl-330-parent-empty.png') });
      expect(mirrored, 'NegCtrl 3.3.0: without whiteboard switch, parent chat must NOT mirror child request').toBeUndefined();
      expect(await page.locator(`[data-request-id="${req1.id}"]`).count()).toBe(0);
      steps.negCtrl330NoMirror = true;
      report.ok = true;
      return;
    }

    expect(mirrored, '#7262: parent chat API must mirror pending child request with raised_by_session_id').toBeTruthy();
    expect(mirrored?.raised_by_session_id).toBe(req1.session_id);
    await expect(page.locator(`[data-request-id="${req1.id}"]`).first(), '#7262: parent chat above must render mirrored Vault approval card').toBeVisible({ timeout: 20_000 });
    await expect(page.locator(`[data-request-id="${req1.id}"]`).first()).toContainText('P7262_SECRET_ONE');
    await page.screenshot({ path: path.join(outDir, 'p7262-2-parent-above-pending.png') });
    steps.parentAboveHasCard1 = true;

    // 3. Answer (deny) in parent chat above -> settled in parent!
    await answerVaultCardByDeny(page, req1.id);
    await page.screenshot({ path: path.join(outDir, 'p7262-3-parent-settled.png') });
    const parentAfter1 = await (await page.request.get(`${ready.base_url}/api/vault/requests?status=pending&session=${encodeURIComponent(parentId)}`)).json() as { requests?: unknown[] };
    expect(parentAfter1.requests || []).toEqual([]);

    // 4. Return to child session -> settled there too!
    await page.goto(`${ready.base_url}/chat/${req1.session_id}`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
    await page.waitForTimeout(500);
    expect(await page.locator(`[data-request-id="${req1.id}"]`).count(), '#7262: answering in parent above must settle card in child session').toBe(0);
    const childAfter1 = await (await page.request.get(`${ready.base_url}/api/vault/requests?status=pending&session=${encodeURIComponent(req1.session_id)}`)).json() as { requests?: unknown[] };
    expect(childAfter1.requests || []).toEqual([]);
    await page.screenshot({ path: path.join(outDir, 'p7262-4-child-settled.png') });
    steps.dir1ParentAnswerSettlesChild = true;

    // 5. Reverse direction: Worker 2 -> see in parent & child -> answer in CHILD -> settled in PARENT above!
    await page.goto(`${ready.base_url}/chat/${parentId}`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
    await sendMessage(page, 'P7262_RUN_WORKER_2 启动第二个后台助手');
    const req2 = await waitVaultReq('P7262_SECRET_TWO');
    steps.req2 = req2;
    await expect(page.locator(`[data-request-id="${req2.id}"]`).first()).toBeVisible({ timeout: 20_000 });

    await page.goto(`${ready.base_url}/chat/${req2.session_id}`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
    await expect(page.locator(`[data-request-id="${req2.id}"]`).first()).toBeVisible({ timeout: 20_000 });
    await answerVaultCardByDeny(page, req2.id);

    await page.goto(`${ready.base_url}/chat/${parentId}`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
    await page.waitForTimeout(500);
    expect(await page.locator(`[data-request-id="${req2.id}"]`).count(), '#7262: answering in child must settle card in parent above').toBe(0);
    const parentAfter2 = await (await page.request.get(`${ready.base_url}/api/vault/requests?status=pending&session=${encodeURIComponent(parentId)}`)).json() as { requests?: unknown[] };
    expect(parentAfter2.requests || []).toEqual([]);
    await page.screenshot({ path: path.join(outDir, 'p7262-5-reverse-parent-settled.png') });
    steps.dir2ChildAnswerSettlesParent = true;

    expect(pageErrors, `Zero pageErrors allowed: ${pageErrors.join(' | ')}`).toEqual([]);
    report.ok = true;
  } catch (err) {
    report.error = err instanceof Error ? err.message : String(err);
    throw err;
  } finally {
    await fs.writeFile(path.join(outDir, 'report-p7262.json'), JSON.stringify(report, null, 2), 'utf-8');
    await ctx.close().catch(() => {});
    await stop();
  }
});
