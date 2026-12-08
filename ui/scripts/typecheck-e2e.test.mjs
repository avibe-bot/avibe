import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { afterAll, describe, expect, it } from 'vitest';

const CHECKER = fileURLToPath(new URL('./typecheck-e2e.mjs', import.meta.url));
const directory = fs.mkdtempSync(path.join(os.tmpdir(), 'typecheck-e2e-'));
afterAll(() => fs.rmSync(directory, { recursive: true, force: true }));

// One e2e directory per call, each holding the named files.
function tree(name, suites) {
  const root = path.join(directory, name);
  for (const [suite, files] of Object.entries(suites)) {
    fs.mkdirSync(path.join(root, suite), { recursive: true });
    for (const [file, source] of Object.entries(files)) {
      const target = path.join(root, suite, file);
      fs.mkdirSync(path.dirname(target), { recursive: true });
      fs.writeFileSync(target, source);
    }
  }
  fs.mkdirSync(root, { recursive: true });
  return root;
}
const tsconfig = (spec) => JSON.stringify({ compilerOptions: { strict: true, noEmit: true, types: [] }, files: [spec] });
const clean = { 'a.spec.ts': 'export const count: number = 1;\n', 'tsconfig.json': tsconfig('a.spec.ts') };
const broken = { 'a.spec.ts': "export const count: number = 'one';\n", 'tsconfig.json': tsconfig('a.spec.ts') };

const TEST_TIMEOUT_MS = 30_000;

function check(root, env = {}) {
  const result = spawnSync(process.execPath, [CHECKER, root], {
    encoding: 'utf8',
    timeout: 60000,
    env: { ...process.env, ...env },
  });
  if (result.error) throw result.error;
  return { status: result.status, output: `${result.stdout}\n${result.stderr}` };
}

// CI runs browser cases for only some suites; this check is what keeps the rest compiling.
describe('the e2e type check', () => {
  it('fails on a type error in any suite, and prints it', () => {
    const result = check(tree('one-broken', { good: clean, bad: broken }));
    expect(result.output).toMatch(/ok {4}.*good/);
    expect(result.output).toMatch(/FAIL {2}.*bad/);
    expect(result.output).toContain("Type 'string' is not assignable to type 'number'");
    expect(result.status).not.toBe(0);
  }, TEST_TIMEOUT_MS);

  it('fails on a suite with specs but no tsconfig, naming it', () => {
    const result = check(tree('untyped', {
      good: clean,
      untyped: { 'a.spec.ts': 'export {};\n' },
      'untyped-tsx': { 'a.spec.tsx': 'export {};\n' },
    }));
    expect(result.output).toMatch(/untyped has browser specs but no tsconfig\.json/);
    expect(result.output).toMatch(/untyped-tsx has browser specs but no tsconfig\.json/);
    expect(result.status).not.toBe(0);
  }, TEST_TIMEOUT_MS);

  it('passes when every suite checks, leaving out helpers without specs and hidden output', () => {
    const result = check(tree('passing', {
      good: clean,
      support: { 'helper.ts': "export const count: number = 'one';\n" },
      '.artifacts': { 'a.spec.ts': 'export {};\n' },
    }));
    expect(result.output).toContain('1 e2e suites type-check');
    expect(result.status).toBe(0);
  }, TEST_TIMEOUT_MS);

  it('fails when it finds no suite at all', () => {
    const result = check(tree('empty', {}));
    expect(result.output).toContain('No e2e suite found');
    expect(result.status).not.toBe(0);
  }, TEST_TIMEOUT_MS);

  it('checks multiple compatible suites cleanly without leaving buildinfo files in the e2e root', () => {
    const root = tree('seeded-clean', {
      alpha: clean,
      beta: { 'b.spec.ts': 'export const total: number = 2;\n', 'tsconfig.json': tsconfig('b.spec.ts') },
    });
    const result = check(root);
    expect(result.status).toBe(0);
    expect(result.output).toContain('2 e2e suites type-check');
    expect(fs.readdirSync(root).sort()).toEqual(['alpha', 'beta']);
  }, TEST_TIMEOUT_MS);

  it('catches a shared-dependency prop regression and isolates only the broken suite', () => {
    const root = tree('shared-dep-break', {
      support: { 'widget.ts': 'export function renderWidget(props: { label: string; requiredFlag: boolean }): string { return `${props.label}:${props.requiredFlag}`; }\n' },
      good: {
        'a.spec.ts': "import { renderWidget } from '../support/widget';\nexport const out = renderWidget({ label: 'ok', requiredFlag: true });\n",
        'tsconfig.json': tsconfig('a.spec.ts'),
      },
      bad: {
        'b.spec.ts': "import { renderWidget } from '../support/widget';\nexport const out = renderWidget({ label: 'missing' });\n",
        'tsconfig.json': tsconfig('b.spec.ts'),
      },
    });
    const result = check(root);
    expect(result.status).not.toBe(0);
    expect(result.output).toMatch(/ok {4}.*good/);
    expect(result.output).toMatch(/FAIL {2}.*bad/);
    expect(result.output).toContain("Property 'requiredFlag' is missing");
  }, TEST_TIMEOUT_MS);

  it('keeps suites with different .d.ts declarations isolated so ambient modules cannot leak', () => {
    const root = tree('dts-isolation', {
      'with-dts': {
        'only-a.d.ts': "declare module 'virtual:only-a' { export const value: number; }\n",
        'a.spec.ts': "import { value } from 'virtual:only-a';\nexport const doubled: number = value * 2;\n",
        'tsconfig.json': JSON.stringify({ compilerOptions: { strict: true, noEmit: true, types: [] }, files: ['a.spec.ts', 'only-a.d.ts'] }),
      },
      'without-dts': {
        'b.spec.ts': "import { value } from 'virtual:only-a';\nexport const doubled: number = value * 2;\n",
        'tsconfig.json': tsconfig('b.spec.ts'),
      },
    });
    const result = check(root);
    expect(result.status).not.toBe(0);
    expect(result.output).toMatch(/ok {4}.*with-dts/);
    expect(result.output).toMatch(/FAIL {2}.*without-dts/);
    expect(result.output).toContain("Cannot find module 'virtual:only-a'");
  }, TEST_TIMEOUT_MS);

  it('does not leak direct, transitive, escaped, or synthesized Window/module augmentations across seeded suites', () => {
    const domTsconfig = (spec) => JSON.stringify({
      compilerOptions: { strict: true, noEmit: true, types: [], lib: ['ES2022', 'DOM'], moduleDetection: 'force' },
      files: [spec],
    });

    const transitiveWindow = check(tree('transitive-window-leak', {
      support: {
        'global.ts': 'export const init = 1;\ndeclare global { interface Window { onlyFromAlpha: boolean; } }\n',
        'consumer.ts': 'export const readFlag = () => window.onlyFromAlpha;\n',
        'extra1.ts': 'export const e1 = 1;\n',
        'extra2.ts': 'export const e2 = 2;\n',
      },
      // Keep `alpha` smaller than `beta` so `alpha` runs first as the leader
      // and exercises the `affectsGlobalScope` subset guard when `beta` checks.
      alpha: {
        'a.spec.ts': "import { init } from '../support/global';\nimport { readFlag } from '../support/consumer';\nexport const ok = init && readFlag();\n",
        'tsconfig.json': domTsconfig('a.spec.ts'),
      },
      beta: {
        'b.spec.ts': "import { readFlag } from '../support/consumer';\nimport { e1 } from '../support/extra1';\nimport { e2 } from '../support/extra2';\nexport const broken = [readFlag(), e1, e2];\n",
        'tsconfig.json': domTsconfig('b.spec.ts'),
      },
    }));
    expect(transitiveWindow.status).not.toBe(0);
    expect(transitiveWindow.output).toMatch(/ok {4}.*alpha/);
    expect(transitiveWindow.output).toMatch(/FAIL {2}.*beta/);
    expect(transitiveWindow.output).toContain("Property 'onlyFromAlpha' does not exist");

    const transitiveModule = check(tree('transitive-module-leak', {
      support: {
        'base.ts': 'export interface Config { base: number; }\n',
        'augment.ts': "export const init = 1;\ndeclare module './base' { interface Config { onlyFromAlpha: string; } }\n",
        'use.ts': "import type { Config } from './base';\nexport const read = (c: Config) => c.onlyFromAlpha;\n",
      },
      alpha: {
        'a.spec.ts': "import { init } from '../support/augment';\nimport { read } from '../support/use';\nexport const ok = [init, read];\n",
        'tsconfig.json': domTsconfig('a.spec.ts'),
      },
      beta: {
        'b.spec.ts': "import { read } from '../support/use';\nexport const broken = read;\n",
        'tsconfig.json': domTsconfig('b.spec.ts'),
      },
    }));
    expect(transitiveModule.status).not.toBe(0);
    expect(transitiveModule.output).toMatch(/ok {4}.*alpha/);
    expect(transitiveModule.output).toMatch(/FAIL {2}.*beta/);
    expect(transitiveModule.output).toContain("Property 'onlyFromAlpha' does not exist");

    const escapedAndSynthesized = check(tree('escaped-and-synthesized-window-leak', {
      alpha: {
        'a.spec.ts': 'export {};\ndeclare global { interface Window { onlyFromAlpha: boolean; } }\nexport const ok = window.onlyFromAlpha;\n',
        'tsconfig.json': domTsconfig('a.spec.ts'),
      },
      beta: {
        'b.spec.ts': "export const escaped = window['only\\u0046romAlpha'];\n",
        'tsconfig.json': domTsconfig('b.spec.ts'),
      },
      gamma: {
        'c.spec.ts': 'export const synth: keyof Window = `only${"FromAlpha"}`;\n',
        'tsconfig.json': domTsconfig('c.spec.ts'),
      },
    }));
    expect(escapedAndSynthesized.status).not.toBe(0);
    expect(escapedAndSynthesized.output).toMatch(/ok {4}.*alpha/);
    expect(escapedAndSynthesized.output).toMatch(/FAIL {2}.*beta/);
    expect(escapedAndSynthesized.output).toMatch(/FAIL {2}.*gamma/);
    expect(escapedAndSynthesized.output).toContain('keyof Window');
  }, TEST_TIMEOUT_MS);

  it('keeps noResolve suites isolated so another suite root cannot satisfy an unresolved import', () => {
    const noResolveConfig = (spec) => JSON.stringify({
      compilerOptions: { strict: true, noEmit: true, types: [], noResolve: true },
      files: [spec],
    });
    const result = check(tree('no-resolve-isolation', {
      alpha: {
        'a.spec.ts': "import { value } from '../beta/b.spec';\nexport const out: number = value;\n",
        'tsconfig.json': noResolveConfig('a.spec.ts'),
      },
      beta: {
        'b.spec.ts': 'export const value: number = 1;\n',
        'tsconfig.json': noResolveConfig('b.spec.ts'),
      },
    }));
    expect(result.status).not.toBe(0);
    expect(result.output).toMatch(/FAIL {2}.*alpha/);
    expect(result.output).toMatch(/ok {4}.*beta/);
    expect(result.output).toContain("Cannot find module '../beta/b.spec'");
  }, TEST_TIMEOUT_MS);

  it('invalidates cached diagnostics when a shared file resolves a relative paths alias differently', () => {
    const pathConfig = (spec) => JSON.stringify({
      compilerOptions: {
        strict: true, noEmit: true, types: [], moduleResolution: 'bundler',
        paths: { '@local/*': ['./local/*'] },
      },
      files: [spec],
    });
    const root = tree('paths-origin', {
      support: {
        'use.ts': "import { answer } from '@local/mod';\nexport const n: number = answer;\n",
      },
      'good-local': {
        'local/mod.ts': 'export const answer: number = 42;\n',
        'a.spec.ts': "import { n } from '../support/use';\nexport const ok: number = n;\n",
        'tsconfig.json': pathConfig('a.spec.ts'),
      },
      'bad-local': {
        'local/mod.ts': "export const answer: string = 'wrong';\n",
        'b.spec.ts': "import { n } from '../support/use';\nexport const bad: number = n;\n",
        'tsconfig.json': pathConfig('b.spec.ts'),
      },
    });
    const result = check(root);
    expect(result.status).not.toBe(0);
    expect(result.output).toMatch(/ok {4}.*good-local/);
    expect(result.output).toMatch(/FAIL {2}.*bad-local/);
    expect(result.output).toContain("Type 'string' is not assignable to type 'number'");
  }, TEST_TIMEOUT_MS);

  it('fails when a suite tsconfig matches zero input files', () => {
    const root = tree('zero-inputs', {
      good: clean,
      empty: {
        'tsconfig.json': JSON.stringify({ compilerOptions: { strict: true, noEmit: true, types: [] }, include: ['*.spec.ts'] }),
      },
    });
    const result = check(root);
    expect(result.status).not.toBe(0);
    expect(result.output).toMatch(/ok {4}.*good/);
    expect(result.output).toMatch(/FAIL {2}.*empty/);
  }, TEST_TIMEOUT_MS);

  it('preserves strict affectsGlobalScope isolation across concurrent cluster fan-out', () => {
    const domTsconfig = (spec, extraOptions = {}) => JSON.stringify({
      compilerOptions: { strict: true, noEmit: true, types: [], lib: ['ES2022', 'DOM'], moduleDetection: 'force', ...extraOptions },
      files: [spec],
    });
    const root = tree('parallel-global-isolation', {
      support: {
        'shared.ts': 'export const sharedValue = 42;\n',
        'global-only.ts': 'export const flag = 1;\ndeclare global { interface Window { parallelOnlyFlag: boolean; } }\n',
      },
      alpha: {
        'a.spec.ts': "import { sharedValue } from '../support/shared';\nimport { flag } from '../support/global-only';\nexport const ok = sharedValue + flag + Number(window.parallelOnlyFlag);\n",
        'tsconfig.json': domTsconfig('a.spec.ts'),
      },
      beta: {
        'b.spec.ts': "import { sharedValue } from '../support/shared';\nexport const ok: number = sharedValue;\n",
        'tsconfig.json': domTsconfig('b.spec.ts'),
      },
      gamma: {
        'c.spec.ts': "import { sharedValue } from '../support/shared';\nexport const leak = sharedValue && window.parallelOnlyFlag;\n",
        'tsconfig.json': domTsconfig('c.spec.ts'),
      },
      delta: {
        'd.spec.ts': "import { sharedValue } from '../support/shared';\nexport const ok: number = sharedValue + 1;\n",
        'tsconfig.json': domTsconfig('d.spec.ts'),
      },
      'other-cluster': {
        'e.spec.ts': "import { sharedValue } from '../support/shared';\nexport const ok: number = sharedValue + 2;\n",
        'tsconfig.json': domTsconfig('e.spec.ts', { resolveJsonModule: true }),
      },
    });
    const result = check(root, { AVIBE_E2E_TYPECHECK_CONCURRENCY: '4' });
    expect(result.status).not.toBe(0);
    expect(result.output).toMatch(/ok {4}.*alpha/);
    expect(result.output).toMatch(/ok {4}.*beta/);
    expect(result.output).toMatch(/ok {4}.*delta/);
    expect(result.output).toMatch(/ok {4}.*other-cluster/);
    expect(result.output).toMatch(/FAIL {2}.*gamma/);
    expect(result.output).toContain("Property 'parallelOnlyFlag' does not exist");
    expect(fs.readdirSync(root).sort()).toEqual(['alpha', 'beta', 'delta', 'gamma', 'other-cluster', 'support']);
  }, TEST_TIMEOUT_MS);

  it('reports multiple concurrent suite failures in deterministic sorted order', () => {
    const root = tree('deterministic-failures', {
      'z-broken': broken,
      'm-clean': clean,
      'a-broken': broken,
      'b-broken': broken,
    });
    const result = check(root, { AVIBE_E2E_TYPECHECK_CONCURRENCY: '4' });
    expect(result.status).not.toBe(0);
    expect(result.output).toMatch(/ok {4}.*m-clean/);
    const idxA = result.output.search(/FAIL {2}.*a-broken/);
    const idxB = result.output.search(/FAIL {2}.*b-broken/);
    const idxZ = result.output.search(/FAIL {2}.*z-broken/);
    expect(idxA).toBeGreaterThan(-1);
    expect(idxB).toBeGreaterThan(idxA);
    expect(idxZ).toBeGreaterThan(idxB);
    expect(result.output).toContain('3 of 4 e2e suites failed their type check');
  }, TEST_TIMEOUT_MS);
});
