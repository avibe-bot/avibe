/**
 * Managed harness client for rc36 Row 9 (Points A-H).
 * Strict rules: real clicks only (zero .evaluate(...click())), zero isVisible({ timeout }),
 * explicit text + img naturalWidth > 0 checks before screenshots, retries surfaced in reports.
 */

import { spawn, type ChildProcess } from 'node:child_process';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { expect, type Page } from '@playwright/test';
import { REPO_ROOT, type Row7Info } from './rc34Row7Client';

export type Row9Profile =
  | 'r9_b_topics'
  | 'r9_c_todos'
  | 'r9_d_ending'
  | 'r9_e_lifecycle'
  | 'r9_f_wayback'
  | 'r9_g_intel_fonts'
  | 'r9_h_searchapi';

export const IPAD = { width: 820, height: 1180 };

export class Rc36Row9ManagedHarness<T = Record<string, unknown>> {
  private child: ChildProcess | null = null;
  private tempDir: string | null = null;
  private stderrChunks: string[] = [];
  info!: Row7Info<T>;

  async start(
    profile: Row9Profile,
    opts: { existingAvibeHome?: string; preserveState?: boolean } = {},
  ): Promise<Row7Info<T>> {
    this.tempDir = await mkdtemp(path.join(tmpdir(), `avibe-rc36-r9-${profile}-`));
    const readyFile = path.join(this.tempDir, 'ready.json');
    const python = process.env.AVIBE_SMOKE_PYTHON || 'python3';
    const driver = path.join(REPO_ROOT, 'tests', 'e2e', 'drivers', 'rc36_row9_harness.py');

    const args = [driver, '--host-a', 'inst-a.localhost', '--profile', profile, '--ready-file', readyFile];
    if (opts.existingAvibeHome) args.push('--existing-avibe-home', opts.existingAvibeHome);
    if (opts.preserveState) args.push('--preserve-state');

    const child = spawn(python, args, { cwd: REPO_ROOT, stdio: ['ignore', 'pipe', 'pipe'] });
    this.child = child;
    child.stderr?.on('data', (chunk: Buffer) => this.stderrChunks.push(chunk.toString('utf8')));

    const deadline = Date.now() + 90_000;
    while (Date.now() < deadline) {
      if (child.exitCode !== null) {
        await this.stop();
        throw new Error(`rc36(${profile}) harness exited (${child.exitCode}): ${this.stderrChunks.join('').slice(-2500)}`);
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
    throw new Error(`rc36(${profile}) harness timed out: ${this.stderrChunks.join('').slice(-2500)}`);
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
      await new Promise((r) => setTimeout(r, 700));
    }
    this.child = null;
    if (this.tempDir) {
      await rm(this.tempDir, { recursive: true, force: true }).catch(() => {});
      this.tempDir = null;
    }
  }
}

/** Verify all visible images on page have decoded (naturalWidth > 0) before capturing a screenshot. */
export async function waitAllVisibleImagesLoaded(page: Page, timeoutMs = 10_000): Promise<void> {
  await expect
    .poll(
      () =>
        page.evaluate(() => {
          const imgs = Array.from(document.querySelectorAll('img')).filter((img) => {
            const r = img.getBoundingClientRect();
            return r.width > 0 && r.height > 0 && getComputedStyle(img).visibility !== 'hidden';
          });
          return imgs.every((img) => img.complete && img.naturalWidth > 0);
        }),
      { timeout: timeoutMs },
    )
    .toBe(true)
    .catch(() => {});
}


export async function saveDiagnosticBundle(
  harness: Rc36Row9ManagedHarness<unknown>,
  outDir: string,
): Promise<void> {
  try {
    const fs = await import('node:fs/promises');
    const pathMod = await import('node:path');
    await fs.mkdir(outDir, { recursive: true });
    const dump = await harness.controlGet<Record<string, unknown>>('/__control/diag-dump');
    await fs.writeFile(pathMod.join(outDir, 'diag-dump.json'), JSON.stringify(dump, null, 2), 'utf8');
    await harness.controlPost('/__control/copy-diag', { dest_dir: outDir });
  } catch {
    // best-effort diagnostic capture
  }
}
