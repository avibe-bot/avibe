/**
 * Avibe 3.3.1rc12 Vault A6 Walk (hosted Linux Chromium against real wheel service + live sandbox.avibe.bot):
 *   - Row 1: Approval card at phone widths (390x844, 360x800) in Chinese and English, with a long name,
 *            long address (egress URL) and long reason; measured scrollWidth, full text, zero overlap/clip,
 *            both buttons center-hit via elementFromPoint; real refuse & approve actions; negative controls.
 *   - Row 2: Protected key signing with Chromium's virtual passkey (PRF + UV) against real sandbox.avibe.bot:
 *            recognised content (SIWE EIP-191), unrecognised content with heavy warning (raw-digest-v1 &
 *            32-byte non-UTF-8 arbitrary-content-v1), 1 press = 1 signature verified OUTSIDE Avibe with public
 *            key alone (+ tampered negative control), cancelled passkey signs nothing & card retries cleanly.
 *   - Row 3 (#7879, from ebbece52f8 on): Add Standard secret, open short-form pending request, and press
 *            Refresh on /vaults with a real socket-destroying proxy cutting the line.
 */
import { spawn, type ChildProcess } from 'node:child_process';
import fs from 'node:fs/promises';
import net from 'node:net';
import { tmpdir } from 'node:os';
import path from 'node:path';

import { expect, test, type Browser, type BrowserContext, type CDPSession, type Locator, type Page } from '@playwright/test';
import { secp256k1 } from '@noble/curves/secp256k1.js';
import { bytesToHex, hexToBytes } from '@noble/curves/utils.js';
import { sha256 } from '@noble/hashes/sha2.js';
import { keccak_256 } from '@noble/hashes/sha3.js';

type HarnessReady = {
  base_url: string;
  control_url: string;
  meta: {
    version: string;
    api_version: string;
    vibe_file: string;
    avault: Record<string, unknown>;
    port: number;
  };
};

type CliResult = {
  ok: boolean;
  returncode: number;
  stdout: string;
  stderr: string;
  json: Record<string, unknown> | null;
};

type AttachedAuth = {
  page: Page;
  cdp: CDPSession;
  authenticatorId: string;
};

const ARTIFACT_DIR = path.resolve(process.cwd(), 'e2e', '.artifacts', 'vault-a6');
const AUTH_WIN_NAME = '__rc12_vault_a6_auth_win';

const LONG_SECRET_NAME =
  'ANALYTICS_PRODUCTION_WAREHOUSE_REPORTING_CREDENTIALS_FOR_NIGHTLY_EXPORT_PIPELINE_V2';
const LONG_EGRESS_ADDRESS =
  'POST https://analytics-warehouse-export-gateway.production-eu-west-1.internal.example.test/api/v2/organizations/org_synthetic_9876543210/exports/nightly?format=parquet&compression=zstd';
const LONG_REASON_ZH =
  '需要将夜间数仓导出任务生成的汇总报表上传到内部归档网关并校验回执编号，避免次日晨会前指标延迟，本次仅用于单次安全验证请确认目标地址与权限范围。';
const LONG_REASON_EN =
  'Upload the nightly warehouse summary report to the internal archive gateway and verify the receipt identifier before the morning review, using this credential solely for this single verified transfer.';
const SYNTHETIC_PLACEHOLDER_VALUE = 'synthetic-rc12-vault-a6-placeholder-value-not-real';
const PROTECTED_SIGN_KEY = 'RC12_PROTECTED_SIGNING_KEY_ALPHA';
const CUT_LINE_STD_SECRET = 'RC12_CUT_LINE_STD_SECRET';
const CUT_LINE_STD_VALUE = 'synthetic-cut-line-std-placeholder-not-real';

// Strict clipboard isolation (all frames) + persistent authorization window coordinator (top frames),
// reusing the proven pattern from totp_rc14_driver_v7.py so auth_win's virtual authenticator survives
// across ceremonies instead of being destroyed when window.close() runs.
const HARNESS_INIT_SCRIPT = `
(() => {
  if (window.__rc12VaultA6InitDone) return;
  window.__rc12VaultA6InitDone = true;

  const stubClipboard = Object.freeze({
    writeText: async () => undefined,
    readText: async () => '',
    write: async () => undefined,
    read: async () => [],
  });
  try {
    if (typeof Navigator !== 'undefined' && Navigator.prototype) {
      Object.defineProperty(Navigator.prototype, 'clipboard', {
        get: () => stubClipboard,
        configurable: true,
      });
    }
  } catch (_) {}
  try {
    Object.defineProperty(navigator, 'clipboard', {
      value: stubClipboard,
      configurable: true,
    });
  } catch (_) {}
  const origProtoExec =
    typeof Document !== 'undefined' && Document.prototype && typeof Document.prototype.execCommand === 'function'
      ? Document.prototype.execCommand
      : null;
  const origDocExec = typeof document.execCommand === 'function' ? document.execCommand : null;
  const wrappedExec = function (cmd, ...rest) {
    const lower = String(cmd || '').toLowerCase();
    if (lower === 'copy' || lower === 'cut' || lower === 'paste') return false;
    const fn = origProtoExec || origDocExec;
    return fn ? fn.call(this, cmd, ...rest) : false;
  };
  try {
    if (typeof Document !== 'undefined' && Document.prototype) {
      Object.defineProperty(Document.prototype, 'execCommand', {
        value: wrappedExec,
        configurable: true,
      });
    }
  } catch (_) {}
  try {
    Object.defineProperty(document, 'execCommand', {
      value: wrappedExec,
      configurable: true,
    });
  } catch (_) {}
  try {
    window.__rc12ClipboardIsolated = true;
  } catch (_) {}

  let isTop = false;
  try { isTop = window.top === window; } catch (_) { isTop = false; }
  if (!isTop) return;

  const AUTH_NAME = ${JSON.stringify(AUTH_WIN_NAME)};
  if (window.name === AUTH_NAME) {
    try {
      window.close = () => {
        try { window.location.replace('about:blank'); } catch (_) {}
      };
    } catch (_) {}
    return;
  }

  const origOpen = typeof window.open === 'function' ? window.open.bind(window) : null;
  if (!origOpen) return;
  let openGen = 0;
  window.open = function (url, target, features) {
    const u = url == null ? '' : String(url);
    if (target === AUTH_NAME) {
      return origOpen(u || 'about:blank', AUTH_NAME, features);
    }
    if (u !== 'about:blank') {
      return origOpen(url, target, features);
    }
    const win = origOpen('about:blank', AUTH_NAME, features);
    if (!win) return null;
    const myGen = ++openGen;
    const state = { logicalClosed: false };
    return {
      get document() { return win.document; },
      get location() { return win.location; },
      get closed() { return Boolean(state.logicalClosed || win.closed); },
      close() {
        state.logicalClosed = true;
        if (myGen === openGen) {
          try { win.location.replace('about:blank'); } catch (_) {}
        }
      },
      focus() { try { win.focus(); } catch (_) {} },
      postMessage(...a) { return win.postMessage(...a); },
    };
  };
})();
`;

async function startHarness(): Promise<{ ready: HarnessReady; stop: () => Promise<void> }> {
  const tmpDir = await fs.mkdtemp(path.join(tmpdir(), 'vault-a6-ready-'));
  const readyFile = path.join(tmpDir, 'ready.json');
  const repoRoot = path.resolve(process.cwd(), '..');
  const driver = path.join(repoRoot, 'tests', 'e2e', 'drivers', 'rc12_vault_a6_harness.py');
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

  const deadline = Date.now() + 180_000;
  while (Date.now() < deadline) {
    if (child.exitCode !== null) {
      throw new Error(`vault-a6 harness exited (${child.exitCode}): ${logs.join('').slice(-3000)}`);
    }
    try {
      const raw = await fs.readFile(readyFile, 'utf-8');
      if (raw.trim()) return { ready: JSON.parse(raw) as HarnessReady, stop };
    } catch {}
    await new Promise((r) => setTimeout(r, 300));
  }
  await stop();
  throw new Error(`vault-a6 harness timeout: ${logs.join('').slice(-3000)}`);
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

async function runCli(controlUrl: string, argv: string[]): Promise<CliResult> {
  return ctrlPost<CliResult>(controlUrl, '/__control/cli', { argv });
}

async function probeClipboardIsolation(page: Page): Promise<{ ok: boolean; details: Record<string, unknown> }> {
  const res = await page.evaluate(async () => {
    const read = await navigator.clipboard.readText();
    await navigator.clipboard.writeText('clipboard-probe');
    const readAfter = await navigator.clipboard.readText();
    return {
      flag: Boolean((window as unknown as { __rc12ClipboardIsolated?: boolean }).__rc12ClipboardIsolated),
      readEmpty: read === '' && readAfter === '',
      execCopy: document.execCommand('copy'),
      execCut: document.execCommand('cut'),
      execPaste: document.execCommand('paste'),
    };
  });
  const ok = res.flag && res.readEmpty && !res.execCopy && !res.execCut && !res.execPaste;
  return { ok, details: res };
}

async function safeScreenshot(page: Page, filename: string, forbiddenSubstrings: string[] = []): Promise<string> {
  const domText = await page.evaluate(() => String(document.body?.innerText ?? ''));
  for (const needle of [SYNTHETIC_PLACEHOLDER_VALUE, CUT_LINE_STD_VALUE, ...forbiddenSubstrings]) {
    if (needle && domText.includes(needle)) {
      throw new Error(`Refusing screenshot ${filename}: forbidden synthetic secret text present in visible DOM`);
    }
  }
  await fs.mkdir(ARTIFACT_DIR, { recursive: true });
  const fullPath = path.join(ARTIFACT_DIR, filename);
  await page.screenshot({ path: fullPath, fullPage: false });
  return filename;
}

async function parkAuthWindow(authWin: Page | null): Promise<void> {
  if (!authWin || authWin.isClosed()) return;
  const deadline = Date.now() + 2500;
  while (Date.now() < deadline) {
    if (authWin.url() === 'about:blank') return;
    await new Promise((r) => setTimeout(r, 80));
  }
  try {
    await authWin.goto('about:blank', { waitUntil: 'domcontentloaded', timeout: 5000 });
  } catch {}
}

function computeEip191DigestHex(messageText: string): string {
  const msgBytes = new TextEncoder().encode(messageText);
  const prefix = new TextEncoder().encode(`\x19Ethereum Signed Message:\n${msgBytes.length}`);
  const combined = new Uint8Array(prefix.length + msgBytes.length);
  combined.set(prefix, 0);
  combined.set(msgBytes, prefix.length);
  return bytesToHex(keccak_256(combined));
}

type CardMeasurement = {
  viewport: { width: number; height: number };
  docScrollWidth: number;
  docClientWidth: number;
  bodyScrollWidth: number;
  dialogRect: { left: number; right: number; top: number; bottom: number; width: number; height: number };
  dialogScrollWidth: number;
  dialogClientWidth: number;
  dialogScrollHeight: number;
  dialogClientHeight: number;
  hasLongName: boolean;
  hasLongAddress: boolean;
  hasLongReason: boolean;
  faults: string[];
  buttons: Record<
    'deny' | 'approve',
    {
      label: string;
      scrolledIntoView: boolean;
      rect: { left: number; right: number; top: number; bottom: number; width: number; height: number };
      center: { x: number; y: number };
      hitOk: boolean;
      hitTag: string;
      hitText: string;
    }
  >;
  passed: boolean;
  reasons: string[];
};

async function measureApprovalCard(
  page: Page,
  dialog: Locator,
  expected: { name: string; address: string; reason: string; denyLabel: RegExp; approveLabel: RegExp },
): Promise<CardMeasurement> {
  await dialog.evaluate(async (el) => {
    await Promise.all(el.getAnimations().map((a) => a.finished.catch(() => undefined)));
  });

  const base = await dialog.evaluate(
    (el, exp) => {
      const edge = el.getBoundingClientRect();
      const boxes: { node: Node; text: string; rect: DOMRect }[] = [];
      const faults: string[] = [];
      const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
      for (let node = walker.nextNode(); node; node = walker.nextNode()) {
        const text = node.textContent?.trim();
        const parent = node.parentElement;
        if (!text || !parent || parent.closest('.sr-only')) continue;
        const style = getComputedStyle(parent);
        if (style.visibility === 'hidden' || style.display === 'none') continue;
        const range = document.createRange();
        range.selectNodeContents(node);
        for (const rect of range.getClientRects()) {
          if (rect.width <= 0 || rect.height <= 0) continue;
          if (rect.left < edge.left - 1 || rect.right > edge.right + 1) {
            faults.push(`outside:${text.slice(0, 48)}(${Math.round(rect.left)}..${Math.round(rect.right)} vs ${Math.round(edge.left)}..${Math.round(edge.right)})`);
          }
          for (const other of boxes) {
            const w = Math.min(rect.right, other.rect.right) - Math.max(rect.left, other.rect.left);
            const h = Math.min(rect.bottom, other.rect.bottom) - Math.max(rect.top, other.rect.top);
            if (other.node !== node && w > 1 && h > 4) {
              faults.push(`overlap:${other.text.slice(0, 24)}/${text.slice(0, 24)}`);
            }
          }
          boxes.push({ node, text, rect });
        }
        const clippedX =
          (style.overflowX === 'hidden' || style.overflowX === 'clip') &&
          parent.scrollWidth > parent.clientWidth + 1;
        if (clippedX) {
          faults.push(`cut:${text.slice(0, 48)}(${parent.scrollWidth}>${parent.clientWidth})`);
        }
      }
      const fullText = el.innerText || '';
      return {
        viewport: { width: window.innerWidth, height: window.innerHeight },
        docScrollWidth: document.documentElement.scrollWidth,
        docClientWidth: document.documentElement.clientWidth,
        bodyScrollWidth: document.body.scrollWidth,
        dialogRect: {
          left: Math.round(edge.left * 10) / 10,
          right: Math.round(edge.right * 10) / 10,
          top: Math.round(edge.top * 10) / 10,
          bottom: Math.round(edge.bottom * 10) / 10,
          width: Math.round(edge.width * 10) / 10,
          height: Math.round(edge.height * 10) / 10,
        },
        dialogScrollWidth: el.scrollWidth,
        dialogClientWidth: el.clientWidth,
        dialogScrollHeight: el.scrollHeight,
        dialogClientHeight: el.clientHeight,
        hasLongName: fullText.includes(exp.name),
        hasLongAddress: fullText.includes(exp.address),
        hasLongReason: fullText.includes(exp.reason),
        faults: [...new Set(faults)],
      };
    },
    { name: expected.name, address: expected.address, reason: expected.reason },
  );

  const checkButton = async (loc: Locator) => {
    await expect(loc).toBeVisible({ timeout: 10_000 });
    const before = await loc.boundingBox();
    let scrolledIntoView = false;
    if (!before || before.y + before.height > base.viewport.height || before.y < 0) {
      await loc.scrollIntoViewIfNeeded();
      scrolledIntoView = true;
    }
    const info = await loc.evaluate((btn) => {
      const r = btn.getBoundingClientRect();
      const cx = r.left + r.width / 2;
      const cy = r.top + r.height / 2;
      const hit = document.elementFromPoint(cx, cy);
      const hitOk = Boolean(hit && (hit === btn || btn.contains(hit)));
      return {
        label: (btn.textContent || '').trim(),
        rect: {
          left: Math.round(r.left * 10) / 10,
          right: Math.round(r.right * 10) / 10,
          top: Math.round(r.top * 10) / 10,
          bottom: Math.round(r.bottom * 10) / 10,
          width: Math.round(r.width * 10) / 10,
          height: Math.round(r.height * 10) / 10,
        },
        center: { x: Math.round(cx * 10) / 10, y: Math.round(cy * 10) / 10 },
        hitOk,
        hitTag: hit ? hit.tagName.toLowerCase() : 'null',
        hitText: hit ? (hit.textContent || '').trim().slice(0, 40) : '',
      };
    });
    return { ...info, scrolledIntoView };
  };

  const denyBtn = dialog.getByRole('button', { name: expected.denyLabel }).first();
  const approveBtn = dialog.getByRole('button', { name: expected.approveLabel }).first();
  const deny = await checkButton(denyBtn);
  const approve = await checkButton(approveBtn);

  const reasons: string[] = [];
  if (base.docScrollWidth > base.viewport.width) {
    reasons.push(`docScrollWidth ${base.docScrollWidth} > viewport ${base.viewport.width}`);
  }
  if (base.bodyScrollWidth > base.viewport.width) {
    reasons.push(`bodyScrollWidth ${base.bodyScrollWidth} > viewport ${base.viewport.width}`);
  }
  if (base.dialogScrollWidth > base.dialogClientWidth + 1) {
    reasons.push(`dialogScrollWidth ${base.dialogScrollWidth} > dialogClientWidth ${base.dialogClientWidth}`);
  }
  if (!base.hasLongName) reasons.push('missing_long_name');
  if (!base.hasLongAddress) reasons.push('missing_long_address');
  if (!base.hasLongReason) reasons.push('missing_long_reason');
  if (base.faults.length > 0) reasons.push(...base.faults);
  for (const [k, btn] of Object.entries({ deny, approve })) {
    if (!btn.hitOk) reasons.push(`button_occluded:${k}(hit=${btn.hitTag}:${btn.hitText})`);
    if (btn.rect.left < 0 || btn.rect.right > base.viewport.width + 0.5) {
      reasons.push(`button_outside_x:${k}(${btn.rect.left}..${btn.rect.right})`);
    }
    if (btn.rect.top < 0 || btn.rect.bottom > base.viewport.height + 0.5) {
      reasons.push(`button_outside_y:${k}(${btn.rect.top}..${btn.rect.bottom})`);
    }
  }

  return {
    ...base,
    buttons: { deny, approve },
    passed: reasons.length === 0,
    reasons,
  };
}

test.describe('3.3.1rc12 Vault A6 Walk', () => {
  let harness: { ready: HarnessReady; stop: () => Promise<void> };
  let context: BrowserContext;
  let page: Page;
  let authWin: Page | null = null;
  const popupPages: Page[] = [];
  const attachedAuths: AttachedAuth[] = [];
  const attachedPromises = new Map<Page, Promise<AttachedAuth>>();
  const sandboxResponses: Array<{ url: string; status: number }> = [];
  const pageErrors: string[] = [];

  let signPublicKeyHex = '';
  let signEthAddress = '';
  let setupDone = false;

  const evidence: Record<string, unknown> = {
    started_at: new Date().toISOString(),
    clipboard_isolation: {},
    sandbox_live_fetches: [],
    setup: {},
    row1: {},
    row2: {},
    row3: {},
    page_errors: pageErrors,
  };

  async function attachVirtualAuth(target: Page): Promise<AttachedAuth> {
    const existing = attachedPromises.get(target);
    if (existing) return existing;
    const p = (async () => {
      const cdp = await context.newCDPSession(target);
      await cdp.send('WebAuthn.enable', { enableUI: false });
      const res = await cdp.send('WebAuthn.addVirtualAuthenticator', {
        options: {
          protocol: 'ctap2',
          ctap2Version: 'ctap2_1',
          transport: 'internal',
          hasResidentKey: true,
          hasUserVerification: true,
          isUserVerified: true,
          hasPrf: true,
          automaticPresenceSimulation: true,
        },
      });
      const entry: AttachedAuth = { page: target, cdp, authenticatorId: res.authenticatorId };
      attachedAuths.push(entry);
      return entry;
    })();
    attachedPromises.set(target, p);
    return p;
  }

  async function setAllAuthenticatorsUserVerified(isUserVerified: boolean): Promise<void> {
    for (const item of attachedAuths) {
      if (item.page.isClosed()) continue;
      try {
        await item.cdp.send('WebAuthn.setUserVerified', {
          authenticatorId: item.authenticatorId,
          isUserVerified,
        });
      } catch {}
    }
  }

  function wirePageListeners(p: Page): void {
    p.on('pageerror', (err) => pageErrors.push(`${p.url()}: ${err.message}`));
    p.on('response', (resp) => {
      const url = resp.url();
      if (url.startsWith('https://sandbox.avibe.bot/')) {
        sandboxResponses.push({ url, status: resp.status() });
      }
    });
  }

  async function ensureProtectedVaultAndKeysReady(): Promise<void> {
    if (setupDone) return;
    const baseUrl = harness.ready.base_url;

    // 1. Open auth_win as persistent popup with virtual authenticator attached.
    await page.setViewportSize({ width: 1280, height: 900 });
    await page.goto(`${baseUrl}/vaults`, { waitUntil: 'domcontentloaded' });
    await expect(page.getByRole('button', { name: /^(Add secret|添加密钥)$/ }).first()).toBeVisible({ timeout: 30_000 });

    const pageClip = await probeClipboardIsolation(page);
    expect(pageClip.ok, `page clipboard isolation failed: ${JSON.stringify(pageClip)}`).toBe(true);

    const beforePopups = popupPages.length;
    const opened = await page.evaluate(
      (name) => Boolean(window.open('about:blank', name, 'popup,width=1280,height=900')),
      AUTH_WIN_NAME,
    );
    expect(opened, 'auth_win window.open failed').toBe(true);

    await expect.poll(() => popupPages.length, { timeout: 15_000 }).toBeGreaterThan(beforePopups);
    authWin = popupPages[beforePopups];
    await attachVirtualAuth(authWin);
    await authWin.goto(`${baseUrl}/vaults`, { waitUntil: 'domcontentloaded' });
    await expect(authWin.getByRole('button', { name: /^(Add secret|添加密钥)$/ }).first()).toBeVisible({ timeout: 30_000 });

    const authClip = await probeClipboardIsolation(authWin);
    expect(authClip.ok, `auth_win clipboard isolation failed: ${JSON.stringify(authClip)}`).toBe(true);
    evidence.clipboard_isolation = { page: pageClip, auth_win: authClip };

    // 2. Setup Protected Vault passkey in auth_win and commit VMK by creating our long-name Protected static secret!
    await authWin.getByRole('button', { name: /^(Add secret|添加密钥)$/ }).first().click();
    const setupDlg = authWin.getByRole('dialog').last();
    await expect(setupDlg).toBeVisible();
    await setupDlg.getByRole('button', { name: /Protected|保护档/i }).first().click();

    const unlockedBanner = setupDlg.getByText(/Protected vault unlocked|受保护保险库已解锁/i).first();
    const ackCheckbox = setupDlg.getByRole('checkbox', { name: /cannot be recovered|无法恢复|if I lose this passkey/i }).first();
    const addPasskeyBtn = setupDlg.getByRole('button', { name: /^(Add a passkey|添加通行密钥|添加 passkey)$/i }).first();

    await expect
      .poll(async () => (await unlockedBanner.isVisible()) || (await ackCheckbox.isVisible()), { timeout: 30_000 })
      .toBe(true);

    if (!(await unlockedBanner.isVisible())) {
      await ackCheckbox.check();
      await expect(addPasskeyBtn).toBeEnabled({ timeout: 10_000 });
      await addPasskeyBtn.click();

      // Wait for real https://sandbox.avibe.bot/v/... iframe inside auth_win.
      let sandboxFrame = authWin.frames().find((f) => f.url().startsWith('https://sandbox.avibe.bot/v/'));
      const frameDeadline = Date.now() + 45_000;
      while (!sandboxFrame && Date.now() < frameDeadline) {
        await authWin.waitForTimeout(150);
        sandboxFrame = authWin.frames().find((f) => f.url().startsWith('https://sandbox.avibe.bot/v/'));
      }
      expect(sandboxFrame, 'Real sandbox.avibe.bot iframe did not load').toBeTruthy();

      const createPkBtn = sandboxFrame!.locator('button.action.dynamic:not(.secondary)').first();
      await expect(createPkBtn).toBeVisible({ timeout: 30_000 });
      await expect(createPkBtn).toBeEnabled({ timeout: 30_000 });
      await createPkBtn.click();

      // Handle either direct iframe creation OR top-level #mode=setup popup.
      const handledSetupPopups = new Set<Page>();
      let clickedFinish = false;
      const unlockDeadline = Date.now() + 60_000;
      while (Date.now() < unlockDeadline) {
        if (await unlockedBanner.isVisible()) break;
        for (const pop of [...popupPages]) {
          if (pop === authWin || handledSetupPopups.has(pop) || pop.isClosed()) continue;
          if (pop.url().includes('#mode=setup')) {
            handledSetupPopups.add(pop);
            await attachVirtualAuth(pop);
            const popBtn = pop.locator('button.action:not(.secondary)').first();
            await expect(popBtn).toBeVisible({ timeout: 20_000 });
            await expect(popBtn).toBeEnabled({ timeout: 20_000 });
            await popBtn.click();
          }
        }
        if (!clickedFinish && handledSetupPopups.size > 0) {
          try {
            if ((await createPkBtn.isVisible()) && (await createPkBtn.isEnabled())) {
              clickedFinish = true;
              await createPkBtn.click();
            }
          } catch {}
        }
        await authWin.waitForTimeout(150);
      }
      await expect(unlockedBanner, 'Protected vault did not unlock after passkey setup').toBeVisible({ timeout: 10_000 });
    }

    // Create the Protected static secret with the 83-char LONG_SECRET_NAME to commit VMK.
    await setupDlg.getByLabel(/^(Name|名称)/).first().fill(LONG_SECRET_NAME);
    await setupDlg.getByPlaceholder(/Paste the secret value|粘贴密钥值/).first().fill(SYNTHETIC_PLACEHOLDER_VALUE);
    const createBtn = setupDlg.getByRole('button', { name: /^(Create secret|创建密钥)$/ }).first();
    await expect(createBtn).toBeEnabled({ timeout: 15_000 });
    await createBtn.click();
    await expect(setupDlg).toBeHidden({ timeout: 30_000 });

    // 3. Also create Protected secp256k1 signing keypair inside auth_win while VMK is unlocked!
    await authWin.getByRole('button', { name: /^(Add secret|添加密钥)$/ }).first().click();
    const keyDlg = authWin.getByRole('dialog').last();
    await expect(keyDlg).toBeVisible();
    await keyDlg.getByRole('radio', { name: /^(Signing key|签名密钥)$/ }).first().click();
    await keyDlg.getByLabel(/^(Name|名称)/).first().fill(PROTECTED_SIGN_KEY);
    await keyDlg.getByRole('button', { name: /Protected|保护档/i }).first().click();
    await expect(keyDlg.getByText(/Protected vault unlocked|受保护保险库已解锁/i).first()).toBeVisible({ timeout: 20_000 });
    const createKeyBtn = keyDlg.getByRole('button', { name: /^(Create secret|创建密钥)$/ }).first();
    await expect(createKeyBtn).toBeEnabled({ timeout: 15_000 });
    await createKeyBtn.click();
    await expect(keyDlg).toBeHidden({ timeout: 30_000 });

    await parkAuthWindow(authWin);

    // Verify both secrets via real API and extract public key + ETH address of PROTECTED_SIGN_KEY.
    const secretsRes = await page.evaluate(async () => {
      const r = await fetch('/api/vault/secrets', { cache: 'no-store' });
      return r.json();
    });
    const secrets = (secretsRes.secrets ?? []) as Array<Record<string, unknown>>;
    const staticRow = secrets.find((s) => s.name === LONG_SECRET_NAME);
    const keyRow = secrets.find((s) => s.name === PROTECTED_SIGN_KEY);
    expect(staticRow?.protection, 'LONG_SECRET_NAME must be protected').toBe('protected');
    expect(keyRow?.protection, 'PROTECTED_SIGN_KEY must be protected').toBe('protected');
    expect(keyRow?.kind, 'PROTECTED_SIGN_KEY must be keypair').toBe('keypair');

    const pubRes = await ctrlGet<{ public_key?: string; curve?: string }>(
      harness.ready.control_url,
      `/__control/secret-pubkey?name=${encodeURIComponent(PROTECTED_SIGN_KEY)}`,
    );
    const addresses = (keyRow?.signing_addresses ?? {}) as { eth?: string };
    signPublicKeyHex = String(pubRes.public_key ?? '');
    signEthAddress = String(addresses.eth ?? '');
    expect(signPublicKeyHex, 'Protected signing key public_key missing').toMatch(/^(02|03)[0-9a-f]{64}$/);
    expect(signEthAddress, 'Protected signing key eth address missing').toMatch(/^0x[0-9a-fA-F]{40}$/);

    // Verify real production sandbox.avibe.bot assets were loaded (zero stand-in!).
    const liveSandboxUrls = [...new Set(sandboxResponses.filter((r) => r.status === 200).map((r) => r.url))];
    expect(liveSandboxUrls.some((u) => u.includes('/v/') && u.endsWith('/index.html')), 'Must load live sandbox.avibe.bot').toBe(true);
    evidence.sandbox_live_fetches = liveSandboxUrls;
    evidence.setup = {
      wheel_version: harness.ready.meta.version,
      vibe_file: harness.ready.meta.vibe_file,
      avault: harness.ready.meta.avault,
      long_secret_name: LONG_SECRET_NAME,
      sign_key_name: PROTECTED_SIGN_KEY,
      sign_public_key_hex: signPublicKeyHex,
      sign_eth_address: signEthAddress,
    };
    setupDone = true;
  }

  async function openPendingRequestDialog(targetPage: Page, requestId: string, lang: 'zh' | 'en'): Promise<Locator> {
    await ctrlPost(harness.ready.control_url, '/__control/set-language', { language: lang });
    await targetPage.evaluate((code) => {
      window.localStorage.setItem('i18nextLng', code);
      window.localStorage.setItem('avibe.language-picked', code);
    }, lang);
    await targetPage.goto(`${harness.ready.base_url}/vaults?request_id=${encodeURIComponent(requestId)}`, {
      waitUntil: 'domcontentloaded',
    });
    const dialog = targetPage.getByRole('dialog').last();
    await expect(dialog).toBeVisible({ timeout: 25_000 });
    // Wait until full request is loaded and action buttons are visible (and not preparing spinner).
    const denyBtn = dialog.getByRole('button', { name: lang === 'zh' ? /^拒绝$/ : /^Deny$/ }).first();
    await expect(denyBtn).toBeVisible({ timeout: 20_000 });
    const primaryBtn = dialog.getByRole('button', { name: lang === 'zh' ? /^(批准|签名)$/ : /^(Approve|Sign)$/ }).first();
    await expect(primaryBtn).toBeEnabled({ timeout: 25_000 });
    return dialog;
  }

  async function advanceSandboxToReviewCard(win: Page, reviewSelector: string, timeoutMs = 35_000): Promise<void> {
    const deadline = Date.now() + timeoutMs;
    let clickedUnlock = false;
    while (Date.now() < deadline) {
      if (await win.locator(reviewSelector).first().isVisible().catch(() => false)) {
        return;
      }
      if (!clickedUnlock && !win.isClosed() && win.url().includes('#mode=authorize')) {
        const contBtn = win.getByRole('button', { name: /^(Continue|继续)$/ }).first();
        if ((await contBtn.isVisible().catch(() => false)) && (await contBtn.isEnabled().catch(() => false))) {
          clickedUnlock = true;
          await contBtn.click();
          await new Promise((r) => setTimeout(r, 300));
          continue;
        }
      }
      await new Promise((r) => setTimeout(r, 120));
    }
    const debugText = await win.evaluate(() => (document.body?.innerText || '').slice(0, 600)).catch(() => '');
    throw new Error(`Sandbox review selector ${reviewSelector} did not appear (url=${win.url()}, body=${debugText})`);
  }

  async function waitForSandboxAuthReady(timeoutMs = 30_000): Promise<Page> {
    expect(authWin, 'auth_win must exist').toBeTruthy();
    const win = authWin!;
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      if (!win.isClosed() && win.url().includes('#mode=authorize')) {
        const anyBtn = win.locator('button.action.dynamic').first();
        if (await anyBtn.isVisible().catch(() => false)) {
          return win;
        }
      }
      await new Promise((r) => setTimeout(r, 100));
    }
    throw new Error(`Timed out waiting for sandbox authorize window (url=${win.url()})`);
  }

  async function clickSandboxConfirm(
    win: Page,
    expectedLabel: RegExp,
    waitUntilClosed: () => Promise<boolean>,
    timeoutMs = 35_000,
  ): Promise<void> {
    const deadline = Date.now() + timeoutMs;
    let clickedMain = false;
    while (Date.now() < deadline) {
      if (await waitUntilClosed()) return;
      if (!win.isClosed() && win.url().includes('#mode=authorize')) {
        const targetBtn = win.getByRole('button', { name: expectedLabel }).first();
        if ((await targetBtn.isVisible().catch(() => false)) && (await targetBtn.isEnabled().catch(() => false))) {
          await targetBtn.click();
          clickedMain = true;
          await new Promise((r) => setTimeout(r, 250));
          continue;
        }
        // If the vault needed an unlock step first ("Continue" / "继续"), click it once.
        if (!clickedMain) {
          const contBtn = win.getByRole('button', { name: /^(Continue|继续)$/ }).first();
          if ((await contBtn.isVisible().catch(() => false)) && (await contBtn.isEnabled().catch(() => false))) {
            await contBtn.click();
            await new Promise((r) => setTimeout(r, 250));
          }
        }
      }
      await new Promise((r) => setTimeout(r, 100));
    }
    expect(await waitUntilClosed(), 'Sandbox authorization did not complete in time').toBe(true);
  }

  test.beforeAll(async ({ browser }) => {
    await fs.mkdir(ARTIFACT_DIR, { recursive: true });
    harness = await startHarness();
    context = await browser.newContext({
      viewport: { width: 1280, height: 900 },
      locale: 'en-US',
      ignoreHTTPSErrors: true,
    });
    await context.addInitScript(HARNESS_INIT_SCRIPT);
    page = await context.newPage();
    wirePageListeners(page);
    await attachVirtualAuth(page);
    context.on('page', (pop) => {
      if (pop === page) return;
      popupPages.push(pop);
      wirePageListeners(pop);
      void attachVirtualAuth(pop).catch(() => {});
    });
  });

  test.afterAll(async () => {
    evidence.finished_at = new Date().toISOString();
    await fs.mkdir(ARTIFACT_DIR, { recursive: true });
    const evPath = path.join(ARTIFACT_DIR, 'evidence-vault-a6.json');
    let merged: Record<string, unknown> = {};
    try {
      merged = JSON.parse(await fs.readFile(evPath, 'utf-8')) as Record<string, unknown>;
    } catch {}
    for (const [k, v] of Object.entries(evidence)) {
      if (v && typeof v === 'object' && !Array.isArray(v) && Object.keys(v).length === 0 && merged[k]) {
        continue;
      }
      if (Array.isArray(v) && v.length === 0 && Array.isArray(merged[k]) && (merged[k] as unknown[]).length > 0) {
        continue;
      }
      merged[k] = v;
    }
    await fs.writeFile(evPath, JSON.stringify(merged, null, 2), 'utf-8');
    await context?.close().catch(() => {});
    await harness?.stop();
  });

  // =========================================================================
  // ROW 1: Approval card at phone width (390 and 360, zh and en)
  // =========================================================================
  test('Row 1: approval card at 390 & 360 in zh & en (measured + refuse + approve + negative controls)', async () => {
    await ensureProtectedVaultAndKeysReady();

    const cells: Array<{
      id: string;
      width: number;
      height: number;
      lang: 'zh' | 'en';
      action: 'deny' | 'approve';
      reason: string;
    }> = [
      { id: '390-zh', width: 390, height: 844, lang: 'zh', action: 'deny', reason: LONG_REASON_ZH },
      { id: '390-en', width: 390, height: 844, lang: 'en', action: 'approve', reason: LONG_REASON_EN },
      { id: '360-zh', width: 360, height: 800, lang: 'zh', action: 'deny', reason: LONG_REASON_ZH },
      { id: '360-en', width: 360, height: 800, lang: 'en', action: 'approve', reason: LONG_REASON_EN },
    ];

    const cellResults: Record<string, unknown> = {};
    evidence.row1 = {
      inputs: {
        long_name: LONG_SECRET_NAME,
        long_address: LONG_EGRESS_ADDRESS,
        long_reason_zh: LONG_REASON_ZH,
        long_reason_en: LONG_REASON_EN,
      },
      cells: cellResults,
    };

    for (const cell of cells) {
      await parkAuthWindow(authWin);
      // Create a genuine pending access request through the wheel's CLI.
      const cli = await runCli(harness.ready.control_url, [
        'vault',
        'access',
        LONG_SECRET_NAME,
        '--egress',
        LONG_EGRESS_ADDRESS,
        '--reason',
        cell.reason,
        '--no-callback',
      ]);
      expect(cli.returncode, `vibe vault access failed: ${cli.stdout} ${cli.stderr}`).toBe(0);
      const reqId = String(cli.json?.request_id ?? '');
      expect(reqId).toMatch(/^vrq_/);

      await page.setViewportSize({ width: cell.width, height: cell.height });
      const dialog = await openPendingRequestDialog(page, reqId, cell.lang);

      // Verify language really took effect on the card!
      const expectedTitle = cell.lang === 'zh' ? 'Agent 想使用一个密钥' : 'Agent wants to use a secret';
      await expect(dialog.getByText(expectedTitle, { exact: true })).toBeVisible({ timeout: 10_000 });

      // Screenshot top of card before any button scrolling.
      const topShot = await safeScreenshot(page, `row1-${cell.id}.png`);

      const measurement = await measureApprovalCard(page, dialog, {
        name: LONG_SECRET_NAME,
        address: LONG_EGRESS_ADDRESS,
        reason: cell.reason,
        denyLabel: cell.lang === 'zh' ? /^拒绝$/ : /^Deny$/,
        approveLabel: cell.lang === 'zh' ? /^批准$/ : /^Approve$/,
      });

      let buttonsShot: string | null = null;
      if (measurement.buttons.deny.scrolledIntoView || measurement.buttons.approve.scrolledIntoView) {
        buttonsShot = await safeScreenshot(page, `row1-${cell.id}-buttons.png`);
      }

      // Perform the real refuse or approve action by tapping the measured center of the button!
      const chosenBtn = cell.action === 'deny' ? measurement.buttons.deny : measurement.buttons.approve;
      await page.mouse.click(chosenBtn.center.x, chosenBtn.center.y);

      if (cell.action === 'approve') {
        const win = await waitForSandboxAuthReady();
        await clickSandboxConfirm(
          win,
          /^(Confirm release|确认释放|批准|确认)$/i,
          async () => !(await dialog.isVisible().catch(() => false)),
        );
        await parkAuthWindow(authWin);
      } else {
        await expect(dialog).toBeHidden({ timeout: 15_000 });
      }

      // Read back authoritative SQLite status for this request!
      const db = await ctrlGet<{ requests: Array<{ id: string; status: string }> }>(
        harness.ready.control_url,
        `/__control/vault-db?request_id=${encodeURIComponent(reqId)}`,
      );
      const dbStatus = db.requests[0]?.status ?? 'missing';
      const expectedStatus = cell.action === 'deny' ? 'denied' : 'approved';

      cellResults[cell.id] = {
        request_id: reqId,
        action: cell.action,
        db_status: dbStatus,
        expected_status: expectedStatus,
        screenshots: [topShot, ...(buttonsShot ? [buttonsShot] : [])],
        measurement,
      };

      expect(measurement.passed, `Row 1 cell ${cell.id} layout failed: ${measurement.reasons.join('; ')}`).toBe(true);
      expect(dbStatus, `Row 1 cell ${cell.id} DB status mismatch`).toBe(expectedStatus);
    }

    // Row 1 Negative Controls (proving our exact measureApprovalCard helper goes RED on overflow, cut, occlusion!)
    const negCli = await runCli(harness.ready.control_url, [
      'vault',
      'access',
      LONG_SECRET_NAME,
      '--egress',
      LONG_EGRESS_ADDRESS,
      '--reason',
      LONG_REASON_EN,
      '--no-callback',
    ]);
    const negReqId = String(negCli.json?.request_id ?? '');
    await page.setViewportSize({ width: 360, height: 800 });
    const negDlg = await openPendingRequestDialog(page, negReqId, 'en');

    // Neg 1: horizontal overflow
    await negDlg.evaluate((el) => {
      const span = document.createElement('span');
      span.id = '__neg_overflow_probe';
      span.style.display = 'inline-block';
      span.style.width = '540px';
      span.style.whiteSpace = 'nowrap';
      span.textContent = 'OVERFLOW_PROBE_LINE_WIDE_540PX';
      el.appendChild(span);
    });
    const negOverflow = await measureApprovalCard(page, negDlg, {
      name: LONG_SECRET_NAME,
      address: LONG_EGRESS_ADDRESS,
      reason: LONG_REASON_EN,
      denyLabel: /^Deny$/,
      approveLabel: /^Approve$/,
    });
    await negDlg.evaluate(() => document.getElementById('__neg_overflow_probe')?.remove());

    // Neg 2: clipped/truncated text
    await negDlg.evaluate((el, longName) => {
      const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
      for (let n = walker.nextNode(); n; n = walker.nextNode()) {
        if (n.textContent?.includes(longName) && n.parentElement) {
          const p = n.parentElement;
          p.dataset.origStyle = p.getAttribute('style') || '';
          p.style.display = 'block';
          p.style.maxWidth = '110px';
          p.style.overflowX = 'hidden';
          p.style.whiteSpace = 'nowrap';
          p.id = '__neg_cut_probe';
          break;
        }
      }
    }, LONG_SECRET_NAME);
    const negCut = await measureApprovalCard(page, negDlg, {
      name: LONG_SECRET_NAME,
      address: LONG_EGRESS_ADDRESS,
      reason: LONG_REASON_EN,
      denyLabel: /^Deny$/,
      approveLabel: /^Approve$/,
    });
    await negDlg.evaluate(() => {
      const p = document.getElementById('__neg_cut_probe');
      if (p) {
        p.setAttribute('style', p.dataset.origStyle || '');
        p.removeAttribute('id');
      }
    });

    // Neg 3: overlay covering Approve button center
    const approveBox = await negDlg.getByRole('button', { name: /^Approve$/ }).first().boundingBox();
    expect(approveBox).toBeTruthy();
    await page.evaluate((b) => {
      const blocker = document.createElement('div');
      blocker.id = '__neg_occlude_probe';
      blocker.style.position = 'fixed';
      blocker.style.left = `${b.x}px`;
      blocker.style.top = `${b.y}px`;
      blocker.style.width = `${b.width}px`;
      blocker.style.height = `${b.height}px`;
      blocker.style.zIndex = '99999';
      blocker.style.background = 'rgba(255,0,0,0.3)';
      blocker.textContent = 'BLOCKER';
      document.body.appendChild(blocker);
    }, approveBox!);
    const negOcclude = await measureApprovalCard(page, negDlg, {
      name: LONG_SECRET_NAME,
      address: LONG_EGRESS_ADDRESS,
      reason: LONG_REASON_EN,
      denyLabel: /^Deny$/,
      approveLabel: /^Approve$/,
    });
    await page.evaluate(() => document.getElementById('__neg_occlude_probe')?.remove());

    // Cleanly deny the 5th request.
    await negDlg.getByRole('button', { name: /^Deny$/ }).first().click();
    await expect(negDlg).toBeHidden({ timeout: 15_000 });

    (evidence.row1 as Record<string, unknown>).negative_controls = {
      overflow_red: !negOverflow.passed,
      overflow_reasons: negOverflow.reasons,
      cut_red: !negCut.passed,
      cut_reasons: negCut.reasons,
      occlude_red: !negOcclude.passed,
      occlude_reasons: negOcclude.reasons,
    };

    expect(negOverflow.passed, 'Negative control (overflow) must be RED').toBe(false);
    expect(negCut.passed, 'Negative control (cut text) must be RED').toBe(false);
    expect(negOcclude.passed, 'Negative control (occluded button) must be RED').toBe(false);
  });

  // =========================================================================
  // ROW 2: Protected key signs with Chromium's virtual passkey
  // =========================================================================
  test('Row 2: Protected key signs recognised + unrecognised (heavy warning) + cancelled passkey + external pubkey verify', async () => {
    await ensureProtectedVaultAndKeysReady();
    await page.setViewportSize({ width: 1280, height: 900 });

    let signPostCount = 0;
    const onSignReq = (req: { method: () => string; url: () => string }) => {
      if (req.method() === 'POST' && new URL(req.url()).pathname === '/api/vault/sign') {
        signPostCount += 1;
      }
    };
    page.on('request', onSignReq);

    const row2Out: Record<string, unknown> = {};
    evidence.row2 = row2Out;

    const countSignAudit = async (requestId: string): Promise<{ status: string; signEvents: number; events: string[] }> => {
      const db = await ctrlGet<{
        requests: Array<{ id: string; status: string }>;
        audit: Array<{ event: string }>;
      }>(harness.ready.control_url, `/__control/vault-db?request_id=${encodeURIComponent(requestId)}`);
      const events = db.audit.map((a) => a.event);
      const signEvents = events.filter((e) => e === 'signed' || e === 'sign_completed' || e.includes('signed')).length;
      return { status: db.requests[0]?.status ?? 'missing', signEvents, events };
    };

    const verifyExternalBoth = async (
      digestHex: string,
      tamperedDigestHex: string,
      signatureHex: string,
      scheme: 'ecdsa-secp256k1-recoverable' | 'ecdsa-secp256k1-der',
    ) => {
      const nobleOpts = scheme === 'ecdsa-secp256k1-der'
        ? { prehash: false as const, lowS: true, format: 'der' as const }
        : { prehash: false as const, lowS: true };
      const nobleValid = secp256k1.verify(hexToBytes(signatureHex), hexToBytes(digestHex), hexToBytes(signPublicKeyHex), nobleOpts);
      const nobleTampered = secp256k1.verify(
        hexToBytes(signatureHex),
        hexToBytes(tamperedDigestHex),
        hexToBytes(signPublicKeyHex),
        nobleOpts,
      );
      const pyValid = await ctrlPost<{ valid: boolean; error: string | null }>(
        harness.ready.control_url,
        '/__control/verify-secp256k1',
        { public_key_hex: signPublicKeyHex, digest_hex: digestHex, signature_hex: signatureHex, scheme },
      );
      const pyTampered = await ctrlPost<{ valid: boolean; error: string | null }>(
        harness.ready.control_url,
        '/__control/verify-secp256k1',
        { public_key_hex: signPublicKeyHex, digest_hex: tamperedDigestHex, signature_hex: signatureHex, scheme },
      );
      return { nobleValid, nobleTampered, pyValid, pyTampered };
    };

    try {
      // -------------------------------------------------------------------
      // 2A: Recognised content — EIP-4361 SIWE sign-in message (--as eip191)
      // -------------------------------------------------------------------
      const siweMessage = [
        'login.example.test wants you to sign in with your Ethereum account:',
        signEthAddress,
        '',
        'Sign in to verify Avibe 3.3.1rc12 Protected key signing.',
        '',
        'URI: https://login.example.test/auth',
        'Version: 1',
        'Chain ID: 1',
        'Nonce: rc12vaulta6nonce01',
        'Issued At: 2027-01-03T02:00:00Z',
      ].join('\n');

      const siweCli = await runCli(harness.ready.control_url, [
        'vault',
        'sign',
        PROTECTED_SIGN_KEY,
        '--as',
        'eip191',
        '--content-text',
        siweMessage,
        '--reason',
        'Sign in to login.example.test for RC12 verification',
        '--no-callback',
      ]);
      expect(siweCli.returncode, `SIWE sign request failed: ${siweCli.stdout} ${siweCli.stderr}`).toBe(0);
      const siweReqId = String(siweCli.json?.request_id ?? '');
      expect(siweReqId).toMatch(/^vrq_/);

      const siweDlg = await openPendingRequestDialog(page, siweReqId, 'en');
      await expect(siweDlg.getByText('After "Sign" you see the content in the secure window first, and decide there.')).toBeVisible();
      expect(await siweDlg.getByText(/Raw hash: transfer details/).count()).toBe(0);
      const shot2aCard = await safeScreenshot(page, 'row2a-recognised-card.png');

      const postsBefore2a = signPostCount;
      await siweDlg.getByRole('button', { name: /^Sign$/ }).first().click();

      const win2a = await waitForSandboxAuthReady();
      // If page's sandbox iframe is still locked, clear its Unlock step ("Continue") first, then inspect SIWE!
      await advanceSandboxToReviewCard(win2a, '.any-site');
      await expect(win2a.locator('.any-site')).toHaveText('login.example.test', { timeout: 10_000 });
      const sandbox2aInfo = await win2a.evaluate(() => ({
        site: document.querySelector('.any-site')?.textContent?.trim() ?? null,
        over: document.querySelector('.any-over')?.textContent?.trim() ?? null,
        plainEffect: document.querySelector('.review-info')?.textContent?.trim() ?? null,
        heavyCount: document.querySelectorAll('.any-heavy').length,
        warnCount: document.querySelectorAll('.any-warn').length,
        cancelFirst: document.body.classList.contains('any-cancel-first'),
        buttons: [...document.querySelectorAll('button.action.dynamic')].map((b) => (b.textContent || '').trim()),
      }));
      const shot2aSandbox = await safeScreenshot(win2a, 'row2a-recognised-sandbox.png');

      expect(sandbox2aInfo.site).toBe('login.example.test');
      expect(sandbox2aInfo.over).toBe('Ethereum · sign-in message');
      expect(sandbox2aInfo.plainEffect).toBe('This signs you in there with the address below.');
      expect(sandbox2aInfo.heavyCount).toBe(0);
      expect(sandbox2aInfo.warnCount).toBe(0);
      expect(sandbox2aInfo.cancelFirst).toBe(false);
      expect(sandbox2aInfo.buttons).toContain('Confirm sign');

      await clickSandboxConfirm(win2a, /^Confirm sign$/, async () => !(await siweDlg.isVisible().catch(() => false)));
      await parkAuthWindow(authWin);

      const postsDelta2a = signPostCount - postsBefore2a;
      const audit2a = await countSignAudit(siweReqId);
      const await2a = await runCli(harness.ready.control_url, ['vault', 'await', siweReqId]);
      expect(await2a.returncode).toBe(0);
      const sigObj2a = ((await2a.json?.result as Record<string, unknown> | undefined)?.signature ?? {}) as {
        signature?: string;
        recovery_id?: number;
      };
      const sigHex2a = String(sigObj2a.signature ?? '');
      expect(sigHex2a).toMatch(/^[0-9a-f]{128}$/);

      const expectedDigest2a = computeEip191DigestHex(siweMessage);
      const tamperedDigest2a = computeEip191DigestHex(siweMessage.replace('rc12vaulta6nonce01', 'rc12vaulta6nonce02'));
      const verify2a = await verifyExternalBoth(expectedDigest2a, tamperedDigest2a, sigHex2a, 'ecdsa-secp256k1-recoverable');

      row2Out.recognised_siwe = {
        request_id: siweReqId,
        scheme: 'ecdsa-secp256k1-recoverable',
        sandbox_observed: sandbox2aInfo,
        sign_posts_for_one_press: postsDelta2a,
        audit: audit2a,
        signature_prefix: sigHex2a.slice(0, 16),
        recovery_id: sigObj2a.recovery_id ?? null,
        external_verify: verify2a,
        screenshots: [shot2aCard, shot2aSandbox],
      };

      expect(postsDelta2a, 'Recognised SIWE: 1 press must emit exactly 1 POST /api/vault/sign').toBe(1);
      expect(audit2a.status).toBe('approved');
      expect(audit2a.signEvents, 'Recognised SIWE: exactly 1 audit sign event').toBe(1);
      expect(verify2a.nobleValid).toBe(true);
      expect(verify2a.pyValid.valid).toBe(true);
      expect(verify2a.nobleTampered, 'Tampered SIWE must FAIL @noble verify').toBe(false);
      expect(verify2a.pyTampered.valid, 'Tampered SIWE must FAIL Python cryptography verify').toBe(false);

      // -------------------------------------------------------------------
      // 2B: Unrecognised bare digest (--blind-digest, raw-digest-v1) WITH
      //     heavy warning + CANCELLED passkey (signs nothing) + RETRY signs
      // -------------------------------------------------------------------
      const blindDigestHex = bytesToHex(sha256(new TextEncoder().encode('rc12-vault-a6-unrecognised-blind-digest-v1')));
      const tamperedBlindDigestHex = bytesToHex(
        sha256(new TextEncoder().encode('rc12-vault-a6-unrecognised-blind-digest-v2')),
      );

      const blindCli = await runCli(harness.ready.control_url, [
        'vault',
        'sign',
        PROTECTED_SIGN_KEY,
        '--blind-digest',
        '--digest',
        blindDigestHex,
        '--reason',
        'Sign opaque digest for RC12 heavy-warning and cancelled-passkey verification',
        '--no-callback',
      ]);
      expect(blindCli.returncode, `blind-digest sign request failed: ${blindCli.stdout} ${blindCli.stderr}`).toBe(0);
      const blindReqId = String(blindCli.json?.request_id ?? '');
      expect(blindReqId).toMatch(/^vrq_/);

      const blindDlg = await openPendingRequestDialog(page, blindReqId, 'en');
      await expect(blindDlg.getByText(blindDigestHex, { exact: true })).toBeVisible();
      await expect(blindDlg.getByText('Raw hash: transfer details can’t be shown. Approve only requests you recognise.')).toBeVisible();
      const shot2bCard = await safeScreenshot(page, 'row2b-unrecognised-digest-card.png');

      // 2B-1: Reach the heavy-warning signing review card first, THEN set virtual passkey isUserVerified = false
      // right before pressing "Sign anyway" so the signing UV prompt cancels cleanly (signs NOTHING, card retries!).
      const postsBeforeCancel = signPostCount;
      await blindDlg.getByRole('button', { name: /^Sign$/ }).first().click();

      const win2bCancel = await waitForSandboxAuthReady();
      await advanceSandboxToReviewCard(win2bCancel, '.any-heavy');
      await expect(win2bCancel.locator('.any-heavy')).toBeVisible({ timeout: 10_000 });
      const sandbox2bHeavy = await win2bCancel.evaluate(() => ({
        kind: document.querySelector('.review-kind')?.textContent?.trim() ?? null,
        heavyLead: document.querySelector('.any-heavy-lead')?.textContent?.trim() ?? null,
        heavyText: document.querySelector('.any-heavy-text')?.textContent?.trim() ?? null,
        cancelFirst: document.body.classList.contains('any-cancel-first'),
        activeElementText: (document.activeElement?.textContent || '').trim(),
        buttons: [...document.querySelectorAll('button.action.dynamic')].map((b) => (b.textContent || '').trim()),
      }));
      const shot2bSandbox = await safeScreenshot(win2bCancel, 'row2b-unrecognised-digest-sandbox-heavy.png');

      expect(sandbox2bHeavy.kind).toBe('Only a digest, no content');
      expect(sandbox2bHeavy.heavyLead).toBe('Nobody can see what this signs');
      expect(sandbox2bHeavy.heavyText).toBe(
        'It may be a transaction that moves everything out of the addresses below. If you did not ask for it yourself, cancel.',
      );
      expect(sandbox2bHeavy.cancelFirst).toBe(true);
      expect(sandbox2bHeavy.buttons).toContain('Sign anyway');

      // Wait for 500ms anti-clickjacking hold, then disable UV on virtual passkey and click "Sign anyway"!
      const signAnywayCancelBtn = win2bCancel.getByRole('button', { name: /^Sign anyway$/ }).first();
      await expect(signAnywayCancelBtn).toBeEnabled({ timeout: 10_000 });
      await setAllAuthenticatorsUserVerified(false);
      await signAnywayCancelBtn.click();

      // Wait for approval card to surface the cancelled error and re-enable Sign button.
      const cancelErrorTextLoc = blindDlg.getByText('Passkey prompt was cancelled.', { exact: true });
      await expect(cancelErrorTextLoc, 'Card must show localized passkey cancelled message').toBeVisible({ timeout: 25_000 });
      const signBtnAfterCancel = blindDlg.getByRole('button', { name: /^Sign$/ }).first();
      await expect(signBtnAfterCancel, 'Sign button must be enabled again after passkey cancel').toBeEnabled({ timeout: 10_000 });
      const cardTextAfterCancel = await blindDlg.innerText();
      expect(cardTextAfterCancel, 'Raw internal error code must never appear on card').not.toContain('passkey-cancelled');
      const shot2bCancelled = await safeScreenshot(page, 'row2b-cancelled-card.png');

      await parkAuthWindow(authWin);
      const postsAfterCancel = signPostCount - postsBeforeCancel;
      const auditAfterCancel = await countSignAudit(blindReqId);
      const awaitAfterCancel = await runCli(harness.ready.control_url, ['vault', 'await', blindReqId]);

      expect(postsAfterCancel, 'Cancelled passkey must send 0 POST /api/vault/sign').toBe(0);
      expect(auditAfterCancel.status, 'Cancelled passkey request must stay pending').toBe('pending');
      expect(auditAfterCancel.signEvents, 'Cancelled passkey must record 0 sign events').toBe(0);
      expect(awaitAfterCancel.json?.status).toBe('pending');

      // 2B-2: Restore virtual passkey (isUserVerified = true) and press Sign AGAIN on the SAME open card!
      await setAllAuthenticatorsUserVerified(true);
      const postsBeforeRetry = signPostCount;
      await signBtnAfterCancel.click();

      const win2bRetry = await waitForSandboxAuthReady();
      await advanceSandboxToReviewCard(win2bRetry, '.any-heavy');
      await expect(win2bRetry.locator('.any-heavy')).toBeVisible({ timeout: 10_000 });
      await clickSandboxConfirm(win2bRetry, /^Sign anyway$/, async () => !(await blindDlg.isVisible().catch(() => false)));
      await parkAuthWindow(authWin);

      const postsAfterRetry = signPostCount - postsBeforeRetry;
      const auditAfterRetry = await countSignAudit(blindReqId);
      const await2b = await runCli(harness.ready.control_url, ['vault', 'await', blindReqId]);
      expect(await2b.returncode).toBe(0);
      const sigObj2b = ((await2b.json?.result as Record<string, unknown> | undefined)?.signature ?? {}) as {
        signature?: string;
        recovery_id?: number;
      };
      const sigHex2b = String(sigObj2b.signature ?? '');
      expect(sigHex2b).toMatch(/^[0-9a-f]{128}$/);

      const verify2b = await verifyExternalBoth(
        blindDigestHex,
        tamperedBlindDigestHex,
        sigHex2b,
        'ecdsa-secp256k1-recoverable',
      );

      row2Out.unrecognised_blind_digest_and_cancel = {
        request_id: blindReqId,
        scheme: 'ecdsa-secp256k1-recoverable',
        sandbox_heavy_observed: sandbox2bHeavy,
        cancelled_attempt: {
          card_error_shown: 'Passkey prompt was cancelled.',
          raw_code_leaked: cardTextAfterCancel.includes('passkey-cancelled'),
          sign_button_enabled_again: await signBtnAfterCancel.isEnabled().catch(() => false),
          sign_posts: postsAfterCancel,
          db_status: auditAfterCancel.status,
          audit_sign_events: auditAfterCancel.signEvents,
          screenshot: shot2bCancelled,
        },
        retry_attempt: {
          sign_posts_for_one_press: postsAfterRetry,
          audit: auditAfterRetry,
          signature_prefix: sigHex2b.slice(0, 16),
          recovery_id: sigObj2b.recovery_id ?? null,
          external_verify: verify2b,
        },
        screenshots: [shot2bCard, shot2bSandbox, shot2bCancelled],
      };

      expect(postsAfterRetry, 'Retry press must emit exactly 1 POST /api/vault/sign').toBe(1);
      expect(auditAfterRetry.status).toBe('approved');
      expect(auditAfterRetry.signEvents, 'Retry press must record exactly 1 audit sign event').toBe(1);
      expect(verify2b.nobleValid).toBe(true);
      expect(verify2b.pyValid.valid).toBe(true);
      expect(verify2b.nobleTampered, 'Tampered digest must FAIL @noble verify').toBe(false);
      expect(verify2b.pyTampered.valid, 'Tampered digest must FAIL Python cryptography verify').toBe(false);

      // -------------------------------------------------------------------
      // 2C: Unrecognised 32 raw non-UTF-8 bytes (arbitrary-content-v1) WITH
      //     heavy warning -> DER signature verified externally
      // -------------------------------------------------------------------
      const rawBytesHex = '808182838485868788898a8b8c8d8e8f909192939495969798999a9b9c9d9e9f';
      const rawBytesDigestHex = bytesToHex(sha256(hexToBytes(rawBytesHex)));
      const tamperedRawBytesDigestHex = bytesToHex(sha256(hexToBytes(rawBytesHex.replace(/^80/, '81'))));

      const rawCli = await runCli(harness.ready.control_url, [
        'vault',
        'sign',
        PROTECTED_SIGN_KEY,
        '--content-hex',
        rawBytesHex,
        '--reason',
        'Sign 32 unrecognised non-UTF-8 bytes for RC12 arbitrary-content heavy-warning verification',
        '--no-callback',
      ]);
      expect(rawCli.returncode, `arbitrary non-UTF-8 sign request failed: ${rawCli.stdout} ${rawCli.stderr}`).toBe(0);
      const rawReqId = String(rawCli.json?.request_id ?? '');

      const rawDlg = await openPendingRequestDialog(page, rawReqId, 'en');
      await expect(rawDlg.getByText('32 bytes', { exact: true })).toBeVisible();
      const postsBefore2c = signPostCount;
      await rawDlg.getByRole('button', { name: /^Sign$/ }).first().click();

      const win2c = await waitForSandboxAuthReady();
      await advanceSandboxToReviewCard(win2c, '.any-heavy');
      await expect(win2c.locator('.any-heavy')).toBeVisible({ timeout: 10_000 });
      const sandbox2cHeavy = await win2c.evaluate(() => ({
        kind: document.querySelector('.review-kind')?.textContent?.trim() ?? null,
        heavyLead: document.querySelector('.any-heavy-lead')?.textContent?.trim() ?? null,
        heavyText: document.querySelector('.any-heavy-text')?.textContent?.trim() ?? null,
        cancelFirst: document.body.classList.contains('any-cancel-first'),
        buttons: [...document.querySelectorAll('button.action.dynamic')].map((b) => (b.textContent || '').trim()),
      }));
      const shot2cSandbox = await safeScreenshot(win2c, 'row2c-unrecognised-bytes-sandbox-heavy.png');

      await clickSandboxConfirm(win2c, /^Sign anyway$/, async () => !(await rawDlg.isVisible().catch(() => false)));
      await parkAuthWindow(authWin);

      const postsDelta2c = signPostCount - postsBefore2c;
      const audit2c = await countSignAudit(rawReqId);
      const await2c = await runCli(harness.ready.control_url, ['vault', 'await', rawReqId]);
      const sigObj2c = ((await2c.json?.result as Record<string, unknown> | undefined)?.signature ?? {}) as {
        signature?: string;
      };
      const sigHex2c = String(sigObj2c.signature ?? '');
      const verify2c = await verifyExternalBoth(rawBytesDigestHex, tamperedRawBytesDigestHex, sigHex2c, 'ecdsa-secp256k1-der');

      row2Out.unrecognised_arbitrary_bytes = {
        request_id: rawReqId,
        scheme: 'ecdsa-secp256k1-der',
        sandbox_heavy_observed: sandbox2cHeavy,
        sign_posts_for_one_press: postsDelta2c,
        audit: audit2c,
        signature_prefix: sigHex2c.slice(0, 16),
        external_verify: verify2c,
        screenshot: shot2cSandbox,
      };

      expect(sandbox2cHeavy.heavyLead).toBe('Nobody can see what this signs');
      expect(sandbox2cHeavy.cancelFirst).toBe(true);
      expect(postsDelta2c).toBe(1);
      expect(audit2c.status).toBe('approved');
      expect(audit2c.signEvents).toBe(1);
      expect(verify2c.nobleValid).toBe(true);
      expect(verify2c.pyValid.valid).toBe(true);
      expect(verify2c.nobleTampered).toBe(false);
      expect(verify2c.pyTampered.valid).toBe(false);
    } finally {
      await setAllAuthenticatorsUserVerified(true);
      page.off('request', onSignReq);
    }
  });

  // =========================================================================
  // ROW 3 (#7879, from ebbece52f8 on): cut line via real socket-closing proxy
  // =========================================================================
  test('Row 3 (#7879): add Standard secret, open short-form pending request, and press Refresh with line cut', async ({ browser }) => {
    await ensureProtectedVaultAndKeysReady();

    // Real TCP proxy between browser and Avibe service that destroys open sockets & refuses new ones when cut.
    const home = new URL(harness.ready.base_url);
    let down = false;
    const sockets = new Set<net.Socket>();
    const proxy = net.createServer((near) => {
      if (down) {
        near.destroy();
        return;
      }
      const far = net.connect(Number(home.port), home.hostname);
      near.pipe(far).pipe(near);
      for (const s of [near, far]) {
        sockets.add(s);
        s.on('error', () => {});
        s.on('close', () => {
          sockets.delete(s);
          near.destroy();
          far.destroy();
        });
      }
    });
    await new Promise<void>((done) => proxy.listen(0, '127.0.0.1', done));
    const proxyBase = `http://127.0.0.1:${(proxy.address() as net.AddressInfo).port}`;
    const cut = (off: boolean) => {
      down = off;
      if (off) {
        for (const s of [...sockets]) s.destroy();
      }
    };

    const row3Ctx = await browser.newContext({
      viewport: { width: 1280, height: 900 },
      locale: 'zh-CN',
      ignoreHTTPSErrors: true,
    });
    await row3Ctx.addInitScript(HARNESS_INIT_SCRIPT);
    await row3Ctx.addInitScript(() => {
      window.localStorage.setItem('i18nextLng', 'zh');
      window.localStorage.setItem('avibe.language-picked', 'zh');
    });
    const p3 = await row3Ctx.newPage();

    const row3Evidence: Record<string, unknown> = { proxy_base: proxyBase };
    evidence.row3 = row3Evidence;
    const failures: string[] = [];

    const listDirectSecrets = async (): Promise<Array<{ name: string }>> => {
      const r = await fetch(`${harness.ready.base_url}/api/vault/secrets`);
      const j = (await r.json()) as { secrets?: Array<{ name: string }> };
      return j.secrets ?? [];
    };

    try {
      // Switch live instance language to Chinese BEFORE loading /vaults via proxy.
      await ctrlPost(harness.ready.control_url, '/__control/set-language', { language: 'zh' });
      // Load /vaults cleanly in Chinese BEFORE any cut.
      await p3.goto(`${proxyBase}/vaults`, { waitUntil: 'domcontentloaded' });
      await expect(p3.getByRole('button', { name: /^添加密钥$/ }).first()).toBeVisible({ timeout: 25_000 });
      await expect(p3.getByText(LONG_SECRET_NAME, { exact: true }).first()).toBeVisible({ timeout: 20_000 });

      // -----------------------------------------------------------------
      // 3a: Add Standard secret -> fresh cut -> press 创建密钥
      // -----------------------------------------------------------------
      try {
        await p3.getByRole('button', { name: /^添加密钥$/ }).first().click();
        const addDlg = p3.getByRole('dialog').last();
        await expect(addDlg).toBeVisible();
        // Ensure Standard tier is chosen.
        const stdCard = addDlg.getByRole('button', { name: /标准档/ }).first();
        if (await stdCard.isVisible()) await stdCard.click();

        const nameInput = addDlg.getByLabel(/^名称/).first();
        const valInput = addDlg.getByPlaceholder('粘贴密钥值').first();
        await nameInput.fill(CUT_LINE_STD_SECRET);
        await valInput.fill(CUT_LINE_STD_VALUE);
        expect(await valInput.getAttribute('type'), 'Standard value input must be password-masked').toBe('password');

        const createBtn = addDlg.getByRole('button', { name: /^创建密钥$/ }).first();
        const cancelBtn = addDlg.getByRole('button', { name: /^取消$/ }).first();
        await expect(createBtn).toBeEnabled({ timeout: 10_000 });

        // Fresh cut!
        cut(true);
        const t0 = Date.now();
        await createBtn.click();

        // Wait up to 20s for BOTH Create & Cancel to be free again AND an error message to appear.
        let freedMs: number | null = null;
        let errorText = '';
        const deadline = Date.now() + 20_000;
        while (Date.now() < deadline) {
          const cEn = await createBtn.isEnabled().catch(() => false);
          const xEn = await cancelBtn.isEnabled().catch(() => false);
          const errNode = addDlg.locator('.text-destructive-ink, [role="alert"]').first();
          const hasErr = await errNode.isVisible().catch(() => false);
          if (cEn && xEn && hasErr) {
            freedMs = Date.now() - t0;
            errorText = (await errNode.innerText().catch(() => '')).trim();
            break;
          }
          await p3.waitForTimeout(100);
        }

        const createEnabledAfter = await createBtn.isEnabled().catch(() => false);
        const cancelEnabledAfter = await cancelBtn.isEnabled().catch(() => false);
        const keptName = await nameInput.inputValue().catch(() => '');
        const keptValLen = (await valInput.inputValue().catch(() => '')).length;
        const shot3aCut = await safeScreenshot(p3, 'row3a-create-cut.png');

        cut(false);
        const secretsBeforeRetry = (await listDirectSecrets()).filter((s) => s.name === CUT_LINE_STD_SECRET).length;

        let createdOnceAfterReturn = false;
        let shot3aBack: string | null = null;
        if (freedMs !== null && createEnabledAfter && keptName === CUT_LINE_STD_SECRET && keptValLen === CUT_LINE_STD_VALUE.length) {
          await createBtn.click();
          await expect(addDlg).toBeHidden({ timeout: 20_000 });
          const countAfter = (await listDirectSecrets()).filter((s) => s.name === CUT_LINE_STD_SECRET).length;
          createdOnceAfterReturn = countAfter === 1;
          shot3aBack = await safeScreenshot(p3, 'row3a-create-after-return.png');
        } else {
          // Close dialog if stuck so 3b/3c can still run cleanly!
          await p3.reload({ waitUntil: 'domcontentloaded' }).catch(() => {});
        }

        const ok3a =
          freedMs !== null &&
          createEnabledAfter &&
          cancelEnabledAfter &&
          errorText.length > 0 &&
          keptName === CUT_LINE_STD_SECRET &&
          keptValLen === CUT_LINE_STD_VALUE.length &&
          secretsBeforeRetry === 0 &&
          createdOnceAfterReturn;
        row3Evidence.a_add_standard_secret = {
          ok: ok3a,
          held_ms: freedMs ?? Date.now() - t0,
          timed_out_waiting_free: freedMs === null,
          create_enabled: createEnabledAfter,
          cancel_enabled: cancelEnabledAfter,
          error_text: errorText,
          kept_name: keptName,
          kept_value_matches: keptValLen === CUT_LINE_STD_VALUE.length,
          vault_count_before_retry: secretsBeforeRetry,
          stored_once_after_return: createdOnceAfterReturn,
          screenshots: [shot3aCut, ...(shot3aBack ? [shot3aBack] : [])],
        };
        if (!ok3a) failures.push(`3a failed: ${JSON.stringify(row3Evidence.a_add_standard_secret)}`);
      } catch (err) {
        cut(false);
        row3Evidence.a_add_standard_secret = { ok: false, error: String(err) };
        failures.push(`3a threw: ${String(err)}`);
      }

      // -----------------------------------------------------------------
      // 3b: Open a short-form pending request (bitcoin-p2wpkh-v1, card==null) -> fresh cut -> click 审阅
      // -----------------------------------------------------------------
      try {
        cut(false);
        const btcCtx = await ctrlPost<{ digest: string; context: Record<string, unknown> }>(
          harness.ready.control_url,
          '/__control/build-p2wpkh-context',
          { public_key_hex: signPublicKeyHex },
        );
        const btcCli = await runCli(harness.ready.control_url, [
          'vault',
          'sign',
          PROTECTED_SIGN_KEY,
          '--scheme',
          'ecdsa-secp256k1-der',
          '--digest',
          btcCtx.digest,
          '--signing-context-json',
          JSON.stringify(btcCtx.context),
          '--reason',
          'Row 3b short-form pending request check',
          '--no-callback',
        ]);
        expect(btcCli.returncode, `p2wpkh sign request failed: ${btcCli.stdout} ${btcCli.stderr}`).toBe(0);
        const btcReqId = String(btcCli.json?.request_id ?? '');

        // Confirm GET /api/vault/requests really holds this row in short form (card === null)!
        const listRes = await fetch(`${harness.ready.base_url}/api/vault/requests?status=pending`);
        const listJson = (await listRes.json()) as { requests?: Array<Record<string, unknown>> };
        const shortRow = (listJson.requests ?? []).find((r) => r.id === btcReqId);
        const isShortForm = Boolean(shortRow && shortRow.card == null);
        expect(isShortForm, `Expected short-form row (card===null), got ${JSON.stringify(shortRow)}`).toBe(true);

        // Reload /vaults cleanly via proxy so the short-form pending request row is in the DOM before cut.
        await p3.goto(`${proxyBase}/vaults`, { waitUntil: 'domcontentloaded' });
        await expect(p3.getByRole('button', { name: /^添加密钥$/ }).first()).toBeVisible({ timeout: 25_000 });
        const expandPending = p3.locator('button[aria-expanded="false"]').filter({ hasText: /待处理请求/ }).first();
        if (await expandPending.isVisible().catch(() => false)) {
          await expandPending.click();
        }
        const reviewBtn = p3.getByRole('button', { name: /^审阅$/ }).first();
        await expect(reviewBtn).toBeVisible({ timeout: 15_000 });

        // Fresh cut!
        cut(true);
        const t0 = Date.now();
        await reviewBtn.click();

        const reqDlg = p3.getByRole('dialog').last();
        await expect(reqDlg).toBeVisible({ timeout: 10_000 });

        let endedMs: number | null = null;
        let alertText = '';
        let retryVisible = false;
        let spinnerCount = 0;
        const deadline = Date.now() + 20_000;
        while (Date.now() < deadline) {
          const alertLoc = reqDlg.getByRole('alert').first();
          const retryLoc = reqDlg.getByRole('button', { name: /^重试$/ }).first();
          const hasAlert = await alertLoc.isVisible().catch(() => false);
          const hasRetry = await retryLoc.isVisible().catch(() => false);
          spinnerCount = await reqDlg.locator('.animate-spin').count().catch(() => 0);
          if (hasAlert && hasRetry && spinnerCount === 0) {
            endedMs = Date.now() - t0;
            alertText = (await alertLoc.innerText().catch(() => '')).trim();
            retryVisible = true;
            break;
          }
          await p3.waitForTimeout(100);
        }
        const dialogTextWhileCut = (await reqDlg.innerText().catch(() => '')).trim();
        const shot3bCut = await safeScreenshot(p3, 'row3b-open-request-cut.png');

        cut(false);
        let retryLoadedRequest = false;
        let shot3bBack: string | null = null;
        if (retryVisible) {
          await reqDlg.getByRole('button', { name: /^重试$/ }).first().click();
          await expect(reqDlg.getByText(PROTECTED_SIGN_KEY, { exact: true }).first()).toBeVisible({ timeout: 20_000 });
          await expect(reqDlg.getByRole('button', { name: /^拒绝$/ }).first()).toBeVisible({ timeout: 10_000 });
          retryLoadedRequest = true;
          shot3bBack = await safeScreenshot(p3, 'row3b-retry-after-return.png');
          // Cleanly deny the synthetic request.
          await reqDlg.getByRole('button', { name: /^拒绝$/ }).first().click();
          await expect(reqDlg).toBeHidden({ timeout: 15_000 });
        } else {
          // Dismiss stuck dialog and deny via API so page is clean for 3c.
          await p3.keyboard.press('Escape').catch(() => {});
          await runCli(harness.ready.control_url, ['vault', 'withdraw', btcReqId]).catch(() => {});
        }

        const ok3b = endedMs !== null && retryVisible && spinnerCount === 0 && retryLoadedRequest;
        row3Evidence.b_open_short_form_request = {
          ok: ok3b,
          request_id: btcReqId,
          list_row_is_short_form: isShortForm,
          held_ms: endedMs ?? Date.now() - t0,
          timed_out_spinning: endedMs === null,
          spinner_count: spinnerCount,
          alert_text: alertText,
          dialog_text_while_cut: dialogTextWhileCut,
          retry_visible: retryVisible,
          retry_loaded_request: retryLoadedRequest,
          screenshots: [shot3bCut, ...(shot3bBack ? [shot3bBack] : [])],
        };
        if (!ok3b) failures.push(`3b failed: ${JSON.stringify(row3Evidence.b_open_short_form_request)}`);
      } catch (err) {
        cut(false);
        row3Evidence.b_open_short_form_request = { ok: false, error: String(err) };
        failures.push(`3b threw: ${String(err)}`);
      }

      // -----------------------------------------------------------------
      // 3c: Press 刷新 on loaded /vaults -> fresh cut -> note heldMs & exact words
      // -----------------------------------------------------------------
      try {
        cut(false);
        await p3.goto(`${proxyBase}/vaults`, { waitUntil: 'domcontentloaded' });
        await expect(p3.getByRole('button', { name: /^添加密钥$/ }).first()).toBeVisible({ timeout: 25_000 });
        await expect(p3.getByText(LONG_SECRET_NAME, { exact: true }).first()).toBeVisible({ timeout: 20_000 });

        const refreshBtn = p3.getByRole('button', { name: /^刷新$/ }).first();
        await expect(refreshBtn).toBeEnabled({ timeout: 10_000 });

        let secretsReqCountDuringCut = 0;
        const onReq3c = (req: { url: () => string }) => {
          if (new URL(req.url()).pathname === '/api/vault/secrets') secretsReqCountDuringCut += 1;
        };
        p3.on('request', onReq3c);

        // Fresh cut!
        cut(true);
        const t0 = Date.now();
        await refreshBtn.click();

        // Give React a beat to enter busy/disabled state if it does, then wait until free (up to 20s).
        await p3.waitForTimeout(150);
        const becameBusy =
          !(await refreshBtn.isEnabled().catch(() => true)) ||
          (await refreshBtn.locator('.animate-spin').count().catch(() => 0)) > 0;

        let freeMs: number | null = null;
        const deadline = Date.now() + 20_000;
        while (Date.now() < deadline) {
          const en = await refreshBtn.isEnabled().catch(() => false);
          const spin = await refreshBtn.locator('.animate-spin').count().catch(() => 0);
          if (en && spin === 0) {
            freeMs = Date.now() - t0;
            break;
          }
          await p3.waitForTimeout(100);
        }

        // Wait 4s while line stays cut so any delayed alert / toast / list status settles.
        await p3.waitForTimeout(4_000);
        const pageState3c = await p3.evaluate(() => {
          const alerts = [...document.querySelectorAll('[role="alert"], [role="status"]')].map((n) =>
            (n.textContent || '').trim(),
          );
          const bodyLines = (document.body.innerText || '')
            .split('\n')
            .map((s) => s.trim())
            .filter(Boolean);
          return {
            alerts: alerts.filter(Boolean),
            matchingLines: bodyLines.filter((l) =>
              /失败|无法|重试|加载|刷新|最新|网络|连接|读不到|没能|错误|个密钥|共/.test(l),
            ),
            hasSecretsVisible: bodyLines.some((l) => l.includes('ANALYTICS_PRODUCTION_WAREHOUSE')),
          };
        });
        const shot3cCut = await safeScreenshot(p3, 'row3c-refresh-cut.png');
        p3.off('request', onReq3c);
        cut(false);

        const ok3c = freeMs !== null;
        row3Evidence.c_press_refresh = {
          ok: ok3c,
          became_busy_or_spinning: becameBusy,
          held_ms: freeMs ?? Date.now() - t0,
          secrets_requests_attempted_while_cut: secretsReqCountDuringCut,
          alerts_and_statuses: pageState3c.alerts,
          list_related_lines: pageState3c.matchingLines,
          previous_list_kept_visible: pageState3c.hasSecretsVisible,
          screenshot: shot3cCut,
        };
        if (!ok3c) failures.push(`3c failed: ${JSON.stringify(row3Evidence.c_press_refresh)}`);
      } catch (err) {
        cut(false);
        row3Evidence.c_press_refresh = { ok: false, error: String(err) };
        failures.push(`3c threw: ${String(err)}`);
      }
    } finally {
      cut(false);
      proxy.close();
      for (const s of [...sockets]) s.destroy();
      await row3Ctx.close().catch(() => {});
    }

    expect(failures, `Row 3 failures:\n${failures.join('\n')}`).toEqual([]);
  });
});
