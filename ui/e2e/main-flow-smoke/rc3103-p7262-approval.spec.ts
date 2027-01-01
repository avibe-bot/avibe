/**
 * #7262 & PR #7476 Real-Browser Walk (per ses2cy36p3y3m/62172 & sesk4xcxve4ev/62162):
 *   P7262_MODE=access_only (on 3.3.1rc3 be562ab7):
 *     - Scene 4: Background Agent runs `vibe vault access P7262_ACCESS_KEY` -> real `access` approval card stands in
 *       BOTH child & parent above -> Viewer sees neither -> approved in parent above -> settled in BOTH!
 *   P7262_MODE=full_5_scenes (on PR #7476 wheel 58f188828d):
 *     - Scene 1 & 2: Provision request `P7262_SECRET_ONE` stands ONCE in child & ONCE in parent above (`from_elsewhere: true`)
 *       -> Viewer sees neither -> filled in ABOVE with a made-up value (`保存并让 AI 继续`) -> child goes on & card leaves BOTH!
 *     - Scene 3: Provision request `P7262_SECRET_TWO` stands in BOTH (Page 1 stays open on parent!) -> filled in CHILD on Page 2
 *       -> card leaves Page 1 (parent above) WITHOUT A RELOAD!
 *     - Scene 4: Real `access` approval `P7262_ACCESS_KEY` stands in BOTH -> Viewer sees neither -> approved in parent above -> settled in BOTH!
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

async function fillProvisionCard(page: Page, reqId: string, secretValue: string): Promise<void> {
  const card = page.locator(`[data-request-id="${reqId}"]`).first();
  await expect(card, `Provision card ${reqId} must be visible`).toBeVisible({ timeout: 15_000 });
  await card.getByRole('button', { name: /^(填写|Provide)$/i }).first().click();
  const dlg = page.locator('[role="dialog"]').last();
  await expect(dlg).toBeVisible({ timeout: 10_000 });
  // Exact accessible role+name from VaultSecretForm: textbox "值" / "Value"
  const valInput = dlg.getByRole('textbox', { name: /^(值|Value)$/i }).first();
  await expect(valInput, 'VaultSecretDialog must show textbox 值/Value').toBeVisible({ timeout: 10_000 });
  await valInput.fill(secretValue);
  // Provision cards default to Protected tier (needs Passkey); pick Standard tier so headless browser seals via avault!
  const stdBtn = dlg.getByRole('button', { name: /标准档|Standard/i }).first();
  if ((await stdBtn.count()) > 0 && (await stdBtn.isVisible())) {
    await stdBtn.click();
  }
  const saveBtn = dlg.locator('button[type="submit"]').first();
  await expect(saveBtn).toBeEnabled({ timeout: 30_000 });
  await saveBtn.click();
  await expect(page.locator(`[data-request-id="${reqId}"]`)).toHaveCount(0, { timeout: 20_000 });
}

async function createStandardSecretInVaultsPage(page: Page, baseUrl: string, name: string, value: string): Promise<void> {
  await page.goto(`${baseUrl}/vaults`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
  const addBtn = page.getByRole('button', { name: /^(添加密钥|Add secret|Add)$/i }).locator('visible=true').first();
  await expect(addBtn, '/vaults must show 添加密钥 button').toBeVisible({ timeout: 25_000 });
  await addBtn.click();
  const dlg = page.locator('[role="dialog"]').last();
  await expect(dlg).toBeVisible({ timeout: 10_000 });
  const nameInput = dlg.getByRole('textbox', { name: /名称|Name/i }).first();
  await expect(nameInput).toBeVisible({ timeout: 10_000 });
  await nameInput.fill(name);
  const valInput = dlg.getByRole('textbox', { name: /^(值|Value)$/i }).first();
  await expect(valInput).toBeVisible({ timeout: 10_000 });
  await valInput.fill(value);
  const saveBtn = dlg.locator('button[type="submit"]').first();
  await expect(saveBtn).toBeEnabled({ timeout: 30_000 });
  await saveBtn.click();
  await expect(dlg).toHaveCount(0, { timeout: 20_000 });
  await expect(page.getByText(name, { exact: false }).first(), `Secret ${name} must appear on /vaults`).toBeVisible({ timeout: 15_000 });
}

async function approveAccessCard(page: Page, reqId: string): Promise<void> {
  const card = page.locator(`[data-request-id="${reqId}"]`).first();
  await expect(card, `Access approval card ${reqId} must be visible`).toBeVisible({ timeout: 15_000 });
  await card.getByRole('button', { name: /^(审阅|Review)$/i }).first().click();
  const dlg = page.locator('[role="dialog"]').last();
  await expect(dlg).toBeVisible({ timeout: 10_000 });
  const approveBtn = dlg.getByRole('button', { name: /^(批准|Approve)$/i }).first();
  await expect(approveBtn, 'VaultApprovalDialog must show 批准 button').toBeVisible({ timeout: 10_000 });
  await approveBtn.click();
  await expect(page.locator(`[data-request-id="${reqId}"]`)).toHaveCount(0, { timeout: 20_000 });
}

test('#7262 & PR #7476 mirrored Vault approval walk', async ({ browser }, testInfo) => {
  test.setTimeout(360_000);
  const engine = testInfo.project.name;
  const label = process.env.P7262_LABEL || `p7262-${engine}`;
  const mode = process.env.P7262_MODE || 'full_5_scenes';
  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/p7262-reports', label);
  await fs.mkdir(outDir, { recursive: true });

  const { ready, stop } = await startHarness();
  const report: Record<string, unknown> = { label, engine, mode, seed: ready.seed, steps: {} };
  const steps = report.steps as Record<string, unknown>;
  const pageErrors: string[] = [];

  const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 }, locale: 'zh-CN', colorScheme: 'light' });
  await stubVoiceWorklet(ctx);
  const page = await ctx.newPage();
  const trackErrors = (p: Page) => {
    p.on('pageerror', (e) => {
      if (engine === 'webkit' && /due to access control checks/i.test(e.message)) return;
      pageErrors.push(e.message);
    });
  };
  trackErrors(page);

  const waitVaultReq = async (secretName: string) => {
    let found: { id: string; request_type: string; session_id: string; status: string } | null = null;
    await expect.poll(async () => {
      const r = await fetch(`${ready.control_url}/__control/vault-state?secret_name=${encodeURIComponent(secretName)}`);
      const j = (await r.json()) as { requests: Array<{ id: string; request_type: string; session_id: string; status: string }> };
      const p = j.requests.find((x) => x.status === 'pending');
      if (p) found = p;
      return Boolean(p);
    }, { timeout: 60_000, message: `Background worker must create pending Vault request for ${secretName}` }).toBe(true);
    return found!;
  };

  const assertViewerSeesNeither = async (parentId: string, childId: string) => {
    const r = await fetch(`${ready.control_url}/__control/viewer-check?parent_id=${encodeURIComponent(parentId)}&child_id=${encodeURIComponent(childId)}`);
    const j = (await r.json()) as { viewer_parent_count: number; viewer_child_count: number };
    expect(j.viewer_parent_count, 'Scene 5: Viewer must see ZERO pending requests in parent chat').toBe(0);
    expect(j.viewer_child_count, 'Scene 5: Viewer must see ZERO pending requests in child session').toBe(0);
    return j;
  };

  try {
    if (process.env.TARGET_VERSION) {
      expect(ready.seed.version).toBe(process.env.TARGET_VERSION);
    }
    expect(ready.seed.whiteboard_meta, 'Fresh home must have NO experimental.session-whiteboard switch').toBeNull();
    const parentId = ready.seed.parent_id;

    // Warm up avault on /vaults AND create real avault-sealed Standard secret P7262_ACCESS_KEY with always_ask=true
    // so both provision fill-in (p2Ready) and Scene 4 (`vibe vault access`) work cleanly!
    await createStandardSecretInVaultsPage(page, ready.base_url, 'P7262_ACCESS_KEY', 'p7262-madeup-access-secret-value');
    const askRes = await fetch(`${ready.control_url}/__control/set-always-ask?secret_name=P7262_ACCESS_KEY`);
    expect(askRes.ok, 'PATCH always_ask=true on P7262_ACCESS_KEY must succeed').toBe(true);

    // ========================================================================
    // SCENES 1, 2, 3 (on PR #7476 wheel): Provision mirrored above, fill above -> child continues; fill in child -> leaves parent WITHOUT RELOAD
    // ========================================================================
    if (mode === 'full_5_scenes') {
      await page.goto(`${ready.base_url}/chat/${parentId}`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      await sendMessage(page, 'P7262_RUN_WORKER_1 启动后台助手一');
      const req1 = await waitVaultReq('P7262_SECRET_ONE');
      expect(req1.session_id).not.toBe(parentId);
      steps.scene1_req1 = req1;

      // Scene 5 (Viewer check while provision req1 is pending!)
      steps.scene5_viewer_provision = await assertViewerSeesNeither(parentId, req1.session_id);

      // Scene 1: Child has EXACTLY 1 card (no duplicate!) AND Parent above has EXACTLY 1 card (from_elsewhere: true)!
      await page.goto(`${ready.base_url}/chat/${req1.session_id}`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      await expect(page.locator(`[data-request-id="${req1.id}"]`)).toHaveCount(1, { timeout: 20_000 });
      await expect(page.locator(`[data-request-id="${req1.id}"]`).first()).toContainText('P7262_SECRET_ONE');
      await page.screenshot({ path: path.join(outDir, 's1-child1-pending.png') });

      await page.goto(`${ready.base_url}/chat/${parentId}`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      const pApi1 = await (await page.request.get(`${ready.base_url}/api/vault/requests?status=pending&session=${encodeURIComponent(parentId)}`)).json() as { requests?: Array<{ id: string; raised_by_session_id?: string; from_elsewhere?: boolean }> };
      const mirrored1 = (pApi1.requests || []).find((r) => r.id === req1.id);
      expect(mirrored1?.raised_by_session_id).toBe(req1.session_id);
      expect(mirrored1?.from_elsewhere).toBe(true);
      await expect(page.locator(`[data-request-id="${req1.id}"]`)).toHaveCount(1, { timeout: 20_000 });
      await expect(page.locator(`[data-request-id="${req1.id}"]`).first()).toContainText('P7262_SECRET_ONE');
      await page.screenshot({ path: path.join(outDir, 's1-parent-above-pending.png') });
      steps.scene1_bothShowCardOnce = true;

      // Scene 2: Fill in ABOVE with a made-up value -> child goes on & card leaves BOTH chats!
      await fillProvisionCard(page, req1.id, 'p7262-madeup-val-above-001');
      await page.screenshot({ path: path.join(outDir, 's2-parent-after-fill.png') });
      await expect.poll(async () => {
        const r = await fetch(`${ready.control_url}/__control/child-turns?session_id=${encodeURIComponent(req1.session_id)}`);
        const j = (await r.json()) as { continued: boolean };
        return j.continued;
      }, { timeout: 30_000, message: 'Scene 2: child session must wake and continue after parent fills secret' }).toBe(true);
      await page.goto(`${ready.base_url}/chat/${req1.session_id}`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      await expect(page.locator('main').getByText('P7262_CHILD_CONTINUED', { exact: false }).first()).toBeVisible({ timeout: 15_000 });
      expect(await page.locator(`[data-request-id="${req1.id}"]`).count()).toBe(0);
      await page.screenshot({ path: path.join(outDir, 's2-child-continued-and-settled.png') });
      steps.scene2_fillAboveChildContinues = true;

      // Scene 3: Worker 2 -> keep Page 1 open on parent (card visible!) -> fill in CHILD on Page 2 -> card leaves Page 1 WITHOUT A RELOAD!
      await page.goto(`${ready.base_url}/chat/${parentId}`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      await sendMessage(page, 'P7262_RUN_WORKER_2 启动后台助手二');
      const req2 = await waitVaultReq('P7262_SECRET_TWO');
      await expect(page.locator(`[data-request-id="${req2.id}"]`)).toHaveCount(1, { timeout: 20_000 });
      await page.screenshot({ path: path.join(outDir, 's3-parent-before-child-fill.png') });

      const childPage = await ctx.newPage();
      trackErrors(childPage);
      await childPage.goto(`${ready.base_url}/chat/${req2.session_id}`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      await expect(childPage.locator(`[data-request-id="${req2.id}"]`)).toHaveCount(1, { timeout: 20_000 });
      await fillProvisionCard(childPage, req2.id, 'p7262-madeup-val-child-002');
      await childPage.close();

      // Page 1 (parent above) MUST drop the card live WITHOUT any reload!
      await expect(page.locator(`[data-request-id="${req2.id}"]`), 'Scene 3: card must leave parent chat WITHOUT a reload when filled in child').toHaveCount(0, { timeout: 20_000 });
      await page.screenshot({ path: path.join(outDir, 's3-parent-settled-without-reload.png') });
      steps.scene3_fillChildSettlesParentWithoutReload = true;
    }

    // ========================================================================
    // SCENE 4 & 5 (BOTH 3.3.1rc3 AND PR #7476): Real `access` approval mirrored above + Viewer sees neither!
    // ========================================================================
    await page.goto(`${ready.base_url}/chat/${parentId}`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
    await sendMessage(page, 'P7262_RUN_ACCESS 启动后台访问审批');
    const reqAcc = await waitVaultReq('P7262_ACCESS_KEY');
    expect(reqAcc.request_type).toBe('access');
    expect(reqAcc.session_id).not.toBe(parentId);
    steps.scene4_reqAccess = reqAcc;

    // Scene 5: Viewer sees neither parent nor child access approval!
    steps.scene5_viewer_access = await assertViewerSeesNeither(parentId, reqAcc.session_id);

    // Child shows access approval card
    await page.goto(`${ready.base_url}/chat/${reqAcc.session_id}`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
    await expect(page.locator(`[data-request-id="${reqAcc.id}"]`)).toHaveCount(1, { timeout: 20_000 });
    await expect(page.locator(`[data-request-id="${reqAcc.id}"]`).first()).toContainText('P7262_ACCESS_KEY');
    await page.screenshot({ path: path.join(outDir, 's4-child-access-pending.png') });

    // Parent above shows the exact same access approval card -> approve in parent above!
    await page.goto(`${ready.base_url}/chat/${parentId}`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
    await expect(page.locator(`[data-request-id="${reqAcc.id}"]`)).toHaveCount(1, { timeout: 20_000 });
    await expect(page.locator(`[data-request-id="${reqAcc.id}"]`).first()).toContainText('P7262_ACCESS_KEY');
    await page.screenshot({ path: path.join(outDir, 's4-parent-access-pending.png') });

    await approveAccessCard(page, reqAcc.id);
    await page.screenshot({ path: path.join(outDir, 's4-parent-access-approved.png') });

    // Return to child -> access approval settled there too!
    await page.goto(`${ready.base_url}/chat/${reqAcc.session_id}`, { waitUntil: 'domcontentloaded', timeout: 25_000 });
    await page.waitForTimeout(500);
    expect(await page.locator(`[data-request-id="${reqAcc.id}"]`).count()).toBe(0);
    const childAccAfter = await (await page.request.get(`${ready.base_url}/api/vault/requests?status=pending&session=${encodeURIComponent(reqAcc.session_id)}`)).json() as { requests?: unknown[] };
    expect(childAccAfter.requests || []).toEqual([]);
    await page.screenshot({ path: path.join(outDir, 's4-child-access-settled.png') });
    steps.scene4_accessMirroredAndSettled = true;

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
