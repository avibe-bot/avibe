import { type ChildProcess, spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import https from 'node:https';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import { expect, test as base, type BrowserContext, type Page } from '../support/browserTest';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(HERE, '..', '..', '..');
const HARNESS_SCRIPT = path.join(REPO_ROOT, 'tests', 'e2e', 'drivers', 'browser_main_flow_harness.py');

export type InstanceMetadata = {
  tag: string;
  origin: string;
  host: string;
  port: number;
  /** The same Avibe as the person at the computer opens it: no tunnel, no sign-in. */
  local_origin: string;
  instance_id: string;
  subject: string;
  email: string;
};

export type HarnessInfo = {
  tls_spki_sha256: string;
  control_url: string;
  idp_origin: string;
  instances: Record<string, InstanceMetadata>;
};

export type EvidenceRecord = {
  id: string;
  kind: 'positive' | 'negative';
  engine: string;
  status: 'passed' | 'failed';
  observed: Record<string, unknown>;
};

export type EgressViolation = {
  method: string;
  host: string;
  path: string;
};

export const LOOPBACK_HOSTS = new Set([
  '127.0.0.1',
  '::1',
  '[::1]',
  'localhost',
  'inst-a.localhost',
  'inst-b.localhost',
]);

export function sha256Prefix8(input: string): string {
  return createHash('sha256').update(input, 'utf8').digest('hex').slice(0, 8);
}

export function expectedAgentReply(turnSeq: number, probeToken: string): string {
  return `SMOKE_AGENT_REPLY::turn-${turnSeq}::${sha256Prefix8(probeToken)}`;
}

// _wait_ready reports one merged child tail and up to two service logs. Each
// Python character can take two UTF-16 units; reserve 256 for headings and IDs.
const CHILD_EXIT_LIMIT = 3 * 3000 * 2 + 256;

export class ManagedHarness {
  private child: ChildProcess | null = null;
  private tempDir: string | null = null;
  info!: HarnessInfo;

  // The worker's browser is first requested after beforeAll starts this harness.
  // Give each harness its own browser: the next spec has a different ephemeral key.
  // Chromium's per-page ignoreHTTPSErrors resumes a *failed* TLS job and can
  // exhaust its restart limit under contention. Match this key at verification.
  readonly test = base.extend({
    browser: async ({ playwright, browserName, launchOptions }, provide) => {
      const args = [...(launchOptions.args ?? [])];
      if (browserName === 'chromium') {
        args.push(`--ignore-certificate-errors-spki-list=${this.info.tls_spki_sha256}`);
      }
      const browser = await playwright[browserName].launch({ args });
      try {
        await provide(browser);
      } finally {
        await browser.close();
      }
    },
  });

  async start(options: { hostA: string; hostB?: string }): Promise<HarnessInfo> {
    this.tempDir = await mkdtemp(path.join(tmpdir(), 'avibe-smoke-ready-'));
    const readyFile = path.join(this.tempDir, 'ready.json');
    const python = process.env.AVIBE_SMOKE_PYTHON || 'python3';
    const args = [HARNESS_SCRIPT, '--host-a', options.hostA, '--ready-file', readyFile];
    if (options.hostB) args.push('--host-b', options.hostB);

    let stderr = '';
    const child = spawn(python, args, {
      cwd: REPO_ROOT,
      stdio: ['ignore', 'ignore', 'pipe'],
      env: { ...process.env },
    });
    this.child = child;
    child.stderr?.setEncoding('utf8').on('data', (chunk: string) => {
      stderr = (stderr + chunk).slice(-CHILD_EXIT_LIMIT);
    });

    const deadline = Date.now() + 45_000;
    while (Date.now() < deadline) {
      if (child.exitCode !== null) {
        await this.stop();
        const start = stderr.indexOf('RuntimeError: Child process exited prematurely (pid=');
        const diagnostic = stderr.slice(start === -1 ? -1200 : start);
        throw new Error(`Harness exited prematurely with code ${child.exitCode}: ${diagnostic}`);
      }
      try {
        const raw = await readFile(readyFile, 'utf8');
        if (raw.trim()) {
          this.info = JSON.parse(raw) as HarnessInfo;
          return this.info;
        }
      } catch {
        // Not ready yet.
      }
      await new Promise((resolve) => setTimeout(resolve, 150));
    }
    await this.stop();
    throw new Error(`Harness did not become ready within 45s: ${stderr.slice(-1200)}`);
  }

  async setIdpMode(mode: 'normal' | 'wrong_nonce' | 'wrong_instance' | 'reject_token', consentUi = true): Promise<void> {
    const res = await fetch(`${this.info.control_url}/__control/idp-mode`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ mode, consent_ui: consentUi }),
    });
    if (!res.ok) throw new Error(`Failed to set IdP mode (${res.status})`);
  }

  /** What avibe.bot says of the owner's passkeys from now on. */
  async setOwnerPasskeys(passkeys: Array<{ credential_id: string; public_key: string; name: string; created_at: string }>): Promise<void> {
    const res = await fetch(`${this.info.control_url}/__control/owner-passkeys`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ passkeys }),
    });
    if (!res.ok) throw new Error(`Failed to set the owner's passkeys (${res.status})`);
  }

  async setAgentMode(instanceTag: string, mode: 'reply' | 'error'): Promise<void> {
    const res = await fetch(`${this.info.control_url}/__control/agent-mode`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ instance: instanceTag, mode }),
    });
    if (!res.ok) throw new Error(`Failed to set agent mode (${res.status})`);
  }

  /** Run `vibe …` by hand at a terminal of that computer and answer the one question it asks. */
  async terminal(instanceTag: string, argv: string[], say: string): Promise<string> {
    const res = await fetch(`${this.info.control_url}/__control/terminal`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ instance: instanceTag, argv, say }),
    });
    if (!res.ok) throw new Error(`Failed to run at the terminal (${res.status})`);
    return (await res.json() as { shown: string }).shown;
  }

  async dropEventStreams(instanceTag: string): Promise<number> {
    const res = await fetch(`${this.info.control_url}/__control/drop-events`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ instance: instanceTag }),
    });
    if (!res.ok) throw new Error(`Failed to drop event streams (${res.status})`);
    const body = await res.json() as { dropped: number };
    return body.dropped;
  }

  async eventStreamStats(instanceTag: string): Promise<{
    active: number;
    active_stream_ids: number[];
    total_opened: number;
    total_closed: number;
  }> {
    const res = await fetch(
      `${this.info.control_url}/__control/event-stream-stats?instance=${encodeURIComponent(instanceTag)}`,
    );
    if (!res.ok) throw new Error(`Failed to read event stream stats (${res.status})`);
    return await res.json() as {
      active: number;
      active_stream_ids: number[];
      total_opened: number;
      total_closed: number;
    };
  }

  async idpStats(): Promise<{
    authorize_count: number;
    token_exchange_count: number;
    token_exchange_succeeded_count: number;
  }> {
    const res = await fetch(`${this.info.control_url}/__control/idp-stats`);
    if (!res.ok) throw new Error(`Failed to read IdP stats (${res.status})`);
    return await res.json() as {
      authorize_count: number;
      token_exchange_count: number;
      token_exchange_succeeded_count: number;
    };
  }

  async egressAudit(): Promise<{ count: number; attempts: Array<Record<string, unknown>> }> {
    const res = await fetch(`${this.info.control_url}/__control/egress-audit`);
    if (!res.ok) throw new Error(`Failed to read egress audit (${res.status})`);
    return await res.json() as { count: number; attempts: Array<Record<string, unknown>> };
  }

  async stop(): Promise<void> {
    const child = this.child;
    this.child = null;
    if (child && child.exitCode === null) {
      child.kill('SIGTERM');
      await new Promise<void>((resolve) => {
        const timer = setTimeout(() => {
          if (child.exitCode === null) child.kill('SIGKILL');
          resolve();
        }, 8_000);
        child.once('exit', () => {
          clearTimeout(timer);
          resolve();
        });
      });
    }
    if (this.tempDir) {
      await rm(this.tempDir, { recursive: true, force: true });
      this.tempDir = null;
    }
  }
}

export async function installBrowserLoopbackGuard(
  context: BrowserContext,
  allowedHosts: ReadonlySet<string> = LOOPBACK_HOSTS,
): Promise<EgressViolation[]> {
  const violations: EgressViolation[] = [];
  await context.route('**/*', (route) => {
    const request = route.request();
    const rawUrl = request.url();
    let parsed: URL;
    try {
      parsed = new URL(rawUrl);
    } catch {
      violations.push({ method: request.method(), host: '<unparseable>', path: '' });
      return route.abort('blockedbyclient');
    }
    if (parsed.protocol === 'data:' || parsed.protocol === 'blob:' || parsed.protocol === 'about:') {
      return route.continue();
    }
    const host = parsed.hostname.toLowerCase();
    if (allowedHosts.has(host)) {
      return route.continue();
    }
    violations.push({ method: request.method(), host, path: parsed.pathname });
    return route.abort('blockedbyclient');
  });
  await context.routeWebSocket(
    (url) => !allowedHosts.has(url.hostname.toLowerCase()),
    (ws) => {
      let host = '<unparseable>';
      let pathname = '';
      try {
        const parsed = new URL(ws.url());
        host = parsed.hostname.toLowerCase();
        pathname = parsed.pathname;
      } catch {
        // Keep fallback host marker.
      }
      violations.push({ method: 'WEBSOCKET', host, path: pathname });
      void ws.close({ code: 1008, reason: 'non-loopback WebSocket blocked' });
    },
  );
  return violations;
}

export async function assertZeroLoopbackViolations(
  harness: ManagedHarness,
  browserViolations: EgressViolation[],
): Promise<{ browser_non_loopback_attempts: number; backend_non_loopback_attempts: number }> {
  const backendAudit = await harness.egressAudit();
  expect(browserViolations, 'browser attempted non-loopback egress').toEqual([]);
  expect(backendAudit.attempts, 'backend attempted non-loopback egress').toEqual([]);
  expect(backendAudit.count).toBe(0);
  return {
    browser_non_loopback_attempts: browserViolations.length,
    backend_non_loopback_attempts: backendAudit.count,
  };
}

export async function approveSyntheticIdpLogin(page: Page, expectedOrigin: string): Promise<void> {
  const approveLink = page.locator('#approve-login');
  await expect(approveLink).toBeVisible({ timeout: 20_000 });
  await Promise.all([
    page.waitForURL((url) => url.origin === expectedOrigin, { timeout: 20_000 }),
    approveLink.click(),
  ]);
}

export async function writeEvidenceArtifact(
  filename: string,
  payload: Record<string, unknown>,
): Promise<void> {
  const outDir = process.env.AVIBE_TEST_ARTIFACT_DIR
    ? path.resolve(process.env.AVIBE_TEST_ARTIFACT_DIR)
    : path.join(REPO_ROOT, 'ui', 'e2e', '.artifacts', 'main-flow-smoke');
  await mkdir(outDir, { recursive: true });
  await writeFile(path.join(outDir, filename), JSON.stringify(payload, null, 2) + '\n', 'utf8');
}

export type LoopbackHttpsResponse = {
  status: number;
  body: string;
  remoteAddress: string;
};

const LOOPBACK_IPS = new Set(['127.0.0.1', '::1', '::ffff:127.0.0.1']);

/**
 * Direct Node-side HTTPS GET strictly to loopback 127.0.0.1 with explicit
 * TLS SNI and Host header for ``*.localhost`` hostnames. Never depends on OS
 * DNS resolving ``*.localhost`` and asserts the connected peer is loopback.
 */
export function loopbackHttpsGet(options: {
  host: string;
  port: number;
  pathname: string;
  cookieHeader?: string;
}): Promise<LoopbackHttpsResponse> {
  const normalizedHost = options.host.trim().toLowerCase();
  if (!LOOPBACK_HOSTS.has(normalizedHost)) {
    return Promise.reject(new Error(`Refusing non-loopback host: ${normalizedHost}`));
  }
  return new Promise((resolve, reject) => {
    const headers: Record<string, string> = {
      Host: `${normalizedHost}:${options.port}`,
    };
    if (options.cookieHeader) headers.Cookie = options.cookieHeader;
    const req = https.request(
      {
        host: '127.0.0.1',
        port: options.port,
        path: options.pathname,
        method: 'GET',
        servername: normalizedHost,
        rejectUnauthorized: false,
        headers,
      },
      (res) => {
        const remoteAddress = res.socket.remoteAddress ?? '';
        const chunks: Buffer[] = [];
        res.on('data', (chunk: Buffer) => chunks.push(chunk));
        res.on('end', () => {
          if (!LOOPBACK_IPS.has(remoteAddress)) {
            reject(new Error(`Connected peer is not loopback: ${remoteAddress}`));
            return;
          }
          resolve({
            status: res.statusCode ?? 0,
            body: Buffer.concat(chunks).toString('utf8'),
            remoteAddress,
          });
        });
      },
    );
    req.setTimeout(15_000, () => req.destroy(new Error('loopbackHttpsGet timed out')));
    req.on('error', reject);
    req.end();
  });
}
