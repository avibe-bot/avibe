/**
 * Managed harness client for rc35 Row 6 (Points 1, 3, 4, 5) specs.
 * Reuses Rc34Row7 utilities with zero .evaluate(...click()) fallbacks and explicit retry tracking.
 */

import { spawn, type ChildProcess } from 'node:child_process';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { REPO_ROOT, type Row7Info } from './rc34Row7Client';

export type Row6Profile = 'r6_chat_on' | 'r6_chat_off' | 'r6_contacts' | 'r6_media16' | 'r6_withdraw';

export class Rc35Row6ManagedHarness<T = Record<string, unknown>> {
  private child: ChildProcess | null = null;
  private tempDir: string | null = null;
  private stderrChunks: string[] = [];
  info!: Row7Info<T>;

  async start(profile: Row6Profile): Promise<Row7Info<T>> {
    this.tempDir = await mkdtemp(path.join(tmpdir(), `avibe-rc35-r6-${profile}-`));
    const readyFile = path.join(this.tempDir, 'ready.json');
    const python = process.env.AVIBE_SMOKE_PYTHON || 'python3';
    const driver = path.join(REPO_ROOT, 'tests', 'e2e', 'drivers', 'rc35_row6_harness.py');

    const child = spawn(
      python,
      [driver, '--host-a', 'inst-a.localhost', '--profile', profile, '--ready-file', readyFile],
      { cwd: REPO_ROOT, stdio: ['ignore', 'pipe', 'pipe'] },
    );
    this.child = child;
    child.stderr?.on('data', (chunk: Buffer) => this.stderrChunks.push(chunk.toString('utf8')));

    const deadline = Date.now() + 90_000;
    while (Date.now() < deadline) {
      if (child.exitCode !== null) {
        await this.stop();
        throw new Error(`rc35(${profile}) harness exited (${child.exitCode}): ${this.stderrChunks.join('').slice(-2500)}`);
      }
      try {
        const raw = await readFile(readyFile, 'utf8');
        if (raw.trim()) {
          this.info = JSON.parse(raw) as Row7Info<T>;
          await this.controlPost('/__control/idp-mode', { mode: 'normal', consent_ui: true });
          return this.info;
        }
      } catch {
        // waiting
      }
      await new Promise((r) => setTimeout(r, 250));
    }
    await this.stop();
    throw new Error(`rc35(${profile}) harness timed out: ${this.stderrChunks.join('').slice(-2500)}`);
  }

  async controlGet<R = Record<string, unknown>>(route: string): Promise<R> {
    const res = await fetch(`${this.info.control_url}${route}`);
    const text = await res.text();
    if (!res.ok) throw new Error(`control GET ${route} failed (${res.status}): ${text}`);
    return JSON.parse(text) as R;
  }

  async controlPost<R = Record<string, unknown>>(route: string, body: Record<string, unknown>): Promise<R> {
    const res = await fetch(`${this.info.control_url}${route}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const text = await res.text();
    if (!res.ok) throw new Error(`control POST ${route} failed (${res.status}): ${text}`);
    return JSON.parse(text) as R;
  }

  async egressAudit(): Promise<{ entries: unknown[]; count: number }> {
    return this.controlGet('/__control/egress-audit');
  }

  async stop(): Promise<void> {
    if (this.child && this.child.exitCode === null) {
      this.child.kill('SIGTERM');
      await new Promise((r) => setTimeout(r, 600));
    }
    this.child = null;
    if (this.tempDir) {
      await rm(this.tempDir, { recursive: true, force: true }).catch(() => {});
      this.tempDir = null;
    }
  }
}
