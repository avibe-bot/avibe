import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

import { STATIC_CHECKS, runStaticChecks } from './ui-static-checks.mjs';

const UI_ROOT = fileURLToPath(new URL('../', import.meta.url));
const PACKAGE_JSON = JSON.parse(fs.readFileSync(path.join(UI_ROOT, 'package.json'), 'utf8'));

describe('ui static checks orchestrator', () => {
  it('registers all six required read-only static checks defined in ui/package.json', () => {
    const expected = [
      'validate:theme',
      'lint',
      'typecheck:tests',
      'typecheck:design',
      'typecheck:e2e',
      'test:dev-event-proxy',
    ];
    const registered = STATIC_CHECKS.map((check) => check.script);
    expect([...registered].sort()).toEqual([...expected].sort());
    for (const script of expected) {
      expect(PACKAGE_JSON.scripts[script]).toBeTypeOf('string');
      expect(PACKAGE_JSON.scripts[script].length).toBeGreaterThan(0);
    }
    expect(PACKAGE_JSON.scripts['check:static']).toBe('node scripts/ui-static-checks.mjs');
  });

  it('schedules all checks concurrently within the configured CPU weight budget', async () => {
    let activeWeight = 0;
    let peakWeight = 0;
    let peakConcurrent = 0;
    let activeCount = 0;
    const executed = [];

    const checks = [
      { name: 'heavy-a', script: 'heavy-a', weight: 2 },
      { name: 'heavy-b', script: 'heavy-b', weight: 2 },
      { name: 'light-1', script: 'light-1', weight: 1 },
      { name: 'light-2', script: 'light-2', weight: 1 },
      { name: 'light-3', script: 'light-3', weight: 1 },
      { name: 'light-4', script: 'light-4', weight: 1 },
    ];

    const passed = [];
    const { results } = await runStaticChecks({
      checks,
      budget: 4,
      onPass: (result) => passed.push(result.name),
      runner: async (check) => {
        activeWeight += check.weight;
        activeCount += 1;
        peakWeight = Math.max(peakWeight, activeWeight);
        peakConcurrent = Math.max(peakConcurrent, activeCount);
        executed.push(check.name);
        await new Promise((resolve) => setTimeout(resolve, check.weight === 2 ? 35 : 15));
        activeWeight -= check.weight;
        activeCount -= 1;
        return { name: check.name, code: 0, signal: null, stdout: `${check.name} ok\n`, stderr: '', seconds: 0.02 };
      },
    });

    expect(results).toHaveLength(checks.length);
    expect(results.every((r) => r.code === 0)).toBe(true);
    expect(passed.sort()).toEqual(checks.map((c) => c.name).sort());
    expect(executed.sort()).toEqual(checks.map((c) => c.name).sort());
    expect(peakWeight).toBeLessThanOrEqual(4);
    expect(peakConcurrent).toBeGreaterThanOrEqual(2);
  });

  it('prevents lint and typecheck:e2e from oversubscribing a 4-vCPU runner while overlapping lighter checks', async () => {
    const active = new Set();
    let lintAndE2eOverlapped = false;
    let lightChecksOverlapped = false;
    const lighterNames = new Set(['typecheck:design', 'typecheck:tests', 'validate:theme', 'test:dev-event-proxy']);

    const { results } = await runStaticChecks({
      checks: STATIC_CHECKS,
      budget: 4,
      runner: async (check) => {
        active.add(check.name);
        if (active.has('lint') && active.has('typecheck:e2e')) lintAndE2eOverlapped = true;
        const activeLight = [...active].filter((name) => lighterNames.has(name));
        if (activeLight.length >= 2) lightChecksOverlapped = true;
        await new Promise((resolve) => setTimeout(resolve, 20));
        active.delete(check.name);
        return { name: check.name, code: 0, signal: null, stdout: '', stderr: '', seconds: 0.02 };
      },
    });

    expect(results).toHaveLength(STATIC_CHECKS.length);
    expect(results.every((r) => r.code === 0)).toBe(true);
    expect(lintAndE2eOverlapped).toBe(false);
    expect(lightChecksOverlapped).toBe(true);
  });

  it('fails closed on non-zero exit codes, signals, and thrown runner errors while completing remaining checks', async () => {
    const checks = [
      { name: 'alpha', script: 'alpha', weight: 1 },
      { name: 'beta', script: 'beta', weight: 1 },
      { name: 'gamma', script: 'gamma', weight: 1 },
      { name: 'delta', script: 'delta', weight: 1 },
    ];

    const { results } = await runStaticChecks({
      checks,
      budget: 2,
      runner: async (check) => {
        await new Promise((resolve) => setTimeout(resolve, 10));
        if (check.name === 'alpha') {
          return { name: check.name, code: 1, signal: null, stdout: '', stderr: 'alpha failed\n', seconds: 0.01 };
        }
        if (check.name === 'beta') {
          return { name: check.name, code: 1, signal: 'SIGKILL', stdout: '', stderr: '', seconds: 0.01 };
        }
        if (check.name === 'gamma') {
          throw new Error('gamma boom');
        }
        return { name: check.name, code: 0, signal: null, stdout: 'delta ok\n', stderr: '', seconds: 0.01 };
      },
    });

    expect(results.map((r) => r.name)).toEqual(['alpha', 'beta', 'gamma', 'delta']);
    expect(results[0].code).toBe(1);
    expect(results[1].signal).toBe('SIGKILL');
    expect(results[2].code).toBe(1);
    expect(results[2].stderr).toContain('gamma boom');
    expect(results[3].code).toBe(0);
  });

  it('aborts active child process trees and skips remaining pending checks when signaled', async () => {
    const controller = new AbortController();
    const startedChecks = [];
    let spawnedPid = null;
    let markReady;
    const ready = new Promise((resolve) => { markReady = resolve; });

    const checks = [
      { name: 'sleeper', script: 'sleeper', weight: 1 },
      { name: 'never-started', script: 'never-started', weight: 1 },
    ];

    const runPromise = runStaticChecks({
      checks,
      budget: 1,
      signal: controller.signal,
      runner: (check, ctx) => new Promise((resolve) => {
        startedChecks.push(check.name);
        const child = spawn(process.execPath, ['-e', 'setInterval(() => {}, 1000)'], {
          stdio: 'ignore',
          detached: process.platform !== 'win32',
        });
        ctx.activeChildren.add(child);
        spawnedPid = child.pid;
        markReady();
        child.on('close', (code, sig) => {
          ctx.activeChildren.delete(child);
          resolve({ name: check.name, code: sig ? 1 : (code ?? 1), signal: sig ?? null, stdout: '', stderr: '', seconds: 0 });
        });
      }),
    });

    await ready;
    expect(spawnedPid).toBeGreaterThan(0);
    controller.abort('SIGTERM');

    const { results, aborted } = await runPromise;
    expect(aborted).toBe(true);
    expect(startedChecks).toEqual(['sleeper']);
    expect(results).toHaveLength(1);
    expect(results[0].code).not.toBe(0);

    let alive = true;
    for (let attempt = 0; attempt < 20; attempt += 1) {
      try {
        process.kill(spawnedPid, 0);
        await new Promise((resolve) => setTimeout(resolve, 50));
      } catch {
        alive = false;
        break;
      }
    }
    expect(alive).toBe(false);
  });

  it('executes real npm scripts in an isolated package directory and fails closed on non-zero exit', async () => {
    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'ui-static-real-'));
    try {
      fs.writeFileSync(
        path.join(tmpDir, 'package.json'),
        JSON.stringify({
          name: 'static-check-fixture',
          private: true,
          scripts: {
            'check-ok': `${JSON.stringify(process.execPath)} -e "console.log('ok-output')"`,
            'check-fail': `${JSON.stringify(process.execPath)} -e "console.error('boom-output'); process.exit(2)"`,
          },
        }),
      );
      const checks = [
        { name: 'check-ok', script: 'check-ok', weight: 1 },
        { name: 'check-fail', script: 'check-fail', weight: 1 },
      ];
      const { results } = await runStaticChecks({ checks, budget: 2, cwd: tmpDir });
      expect(results).toHaveLength(2);
      expect(results[0].code).toBe(0);
      expect(results[0].stdout).toContain('ok-output');
      expect(results[1].code).toBe(2);
      expect(results[1].stderr).toContain('boom-output');
    } finally {
      fs.rmSync(tmpDir, { recursive: true, force: true });
    }
  }, 15_000);
});
