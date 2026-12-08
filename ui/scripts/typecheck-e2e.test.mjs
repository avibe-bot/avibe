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

function check(root) {
  const result = spawnSync(process.execPath, [CHECKER, root], { encoding: 'utf8', timeout: 60000 });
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
  });

  it('fails on a suite with specs but no tsconfig, naming it', () => {
    const result = check(tree('untyped', {
      good: clean,
      untyped: { 'a.spec.ts': 'export {};\n' },
      'untyped-tsx': { 'a.spec.tsx': 'export {};\n' },
    }));
    expect(result.output).toMatch(/untyped has browser specs but no tsconfig\.json/);
    expect(result.output).toMatch(/untyped-tsx has browser specs but no tsconfig\.json/);
    expect(result.status).not.toBe(0);
  });

  it('passes when every suite checks, leaving out helpers without specs and hidden output', () => {
    const result = check(tree('passing', {
      good: clean,
      support: { 'helper.ts': "export const count: number = 'one';\n" },
      '.artifacts': { 'a.spec.ts': 'export {};\n' },
    }));
    expect(result.output).toContain('1 e2e suites type-check');
    expect(result.status).toBe(0);
  });

  it('fails when it finds no suite at all', () => {
    const result = check(tree('empty', {}));
    expect(result.output).toContain('No e2e suite found');
    expect(result.status).not.toBe(0);
  });

  it('batches compatible suites into one shared tsc run and cleans up temp configs', () => {
    const root = tree('shared-batch', {
      alpha: clean,
      beta: { 'b.spec.ts': 'export const total: number = 2;\n', 'tsconfig.json': tsconfig('b.spec.ts') },
    });
    const result = check(root);
    expect(result.status).toBe(0);
    expect(result.output).toContain('2 e2e suites type-check (1 tsc runs)');
    expect(fs.readdirSync(root).filter((name) => name.startsWith('.typecheck-e2e-'))).toEqual([]);
  });

  it('catches a shared-dependency prop regression in a grouped suite and isolates only the broken suite', () => {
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
    expect(fs.readdirSync(root).filter((name) => name.startsWith('.typecheck-e2e-'))).toEqual([]);
  });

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
  });

  it('isolates a Window global referenced by another suite, while sharing strictly private Window augmentations', () => {
    const domTsconfig = (spec) => JSON.stringify({
      compilerOptions: { strict: true, noEmit: true, types: [], lib: ['ES2022', 'DOM'], moduleDetection: 'force' },
      files: [spec],
    });
    const leaked = check(tree('window-leak', {
      declarer: {
        'a.spec.ts': 'export {};\ndeclare global { interface Window { leakedFlag: boolean; } }\nexport const ok = window.leakedFlag;\n',
        'tsconfig.json': domTsconfig('a.spec.ts'),
      },
      consumer: {
        'b.spec.ts': 'export const broken = window.leakedFlag;\n',
        'tsconfig.json': domTsconfig('b.spec.ts'),
      },
    }));
    expect(leaked.status).not.toBe(0);
    expect(leaked.output).toMatch(/ok {4}.*declarer/);
    expect(leaked.output).toMatch(/FAIL {2}.*consumer/);
    expect(leaked.output).toContain("Property 'leakedFlag' does not exist");

    const isolated = check(tree('window-private', {
      declarer: {
        'a.spec.ts': 'export {};\ndeclare global { interface Window { privateToDeclarerOnly: boolean; } }\nexport const ok = window.privateToDeclarerOnly;\n',
        'tsconfig.json': domTsconfig('a.spec.ts'),
      },
      unrelated: {
        'b.spec.ts': 'export const ok: number = 42;\n',
        'tsconfig.json': domTsconfig('b.spec.ts'),
      },
    }));
    expect(isolated.status).toBe(0);
    expect(isolated.output).toContain('2 e2e suites type-check (1 tsc runs)');
  });

  it('inspects transitive dependencies so an imported ambient declaration cannot mask errors in another suite', () => {
    const domTsconfig = (spec) => JSON.stringify({
      compilerOptions: { strict: true, noEmit: true, types: [], lib: ['ES2022', 'DOM'], moduleDetection: 'force' },
      files: [spec],
    });
    const transitiveWindow = check(tree('transitive-window-leak', {
      support: {
        'global.ts': 'export const init = 1;\ndeclare global { interface Window { onlyFromAlpha: boolean; } }\n',
      },
      alpha: {
        'a.spec.ts': "import { init } from '../support/global';\nexport const ok = init && window.onlyFromAlpha;\n",
        'tsconfig.json': domTsconfig('a.spec.ts'),
      },
      beta: {
        'b.spec.ts': 'export const broken = window.onlyFromAlpha;\n',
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
      },
      alpha: {
        'a.spec.ts': "import { init } from '../support/augment';\nimport type { Config } from '../support/base';\nexport const read = (c: Config) => `${init}:${c.onlyFromAlpha}`;\n",
        'tsconfig.json': domTsconfig('a.spec.ts'),
      },
      beta: {
        'b.spec.ts': "import type { Config } from '../support/base';\nexport const read = (c: Config) => c.onlyFromAlpha;\n",
        'tsconfig.json': domTsconfig('b.spec.ts'),
      },
    }));
    expect(transitiveModule.status).not.toBe(0);
    expect(transitiveModule.output).toMatch(/ok {4}.*alpha/);
    expect(transitiveModule.output).toMatch(/FAIL {2}.*beta/);
    expect(transitiveModule.output).toContain("Property 'onlyFromAlpha' does not exist");

    const escapedAccess = check(tree('escaped-window-leak', {
      alpha: {
        'a.spec.ts': 'export {};\ndeclare global { interface Window { onlyFromAlpha: boolean; } }\nexport const ok = window.onlyFromAlpha;\n',
        'tsconfig.json': domTsconfig('a.spec.ts'),
      },
      beta: {
        'b.spec.ts': "export const broken = window['only\\u0046romAlpha'];\n",
        'tsconfig.json': domTsconfig('b.spec.ts'),
      },
    }));
    expect(escapedAccess.status).not.toBe(0);
    expect(escapedAccess.output).toMatch(/ok {4}.*alpha/);
    expect(escapedAccess.output).toMatch(/FAIL {2}.*beta/);
    expect(escapedAccess.output).toMatch(/TS7015|TS7053|onlyFromAlpha/);
  });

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
  });

  it('does not merge suites whose relative paths alias resolves against different directories', () => {
    const pathConfig = (spec) => JSON.stringify({
      compilerOptions: {
        strict: true, noEmit: true, types: [], moduleResolution: 'bundler',
        paths: { '@local/*': ['./local/*'] },
      },
      files: [spec],
    });
    const root = tree('paths-origin', {
      'has-local': {
        'local/mod.ts': 'export const answer = 42;\n',
        'a.spec.ts': "import { answer } from '@local/mod';\nexport const n: number = answer;\n",
        'tsconfig.json': pathConfig('a.spec.ts'),
      },
      'missing-local': {
        'b.spec.ts': "import { answer } from '@local/mod';\nexport const n: number = answer;\n",
        'tsconfig.json': pathConfig('b.spec.ts'),
      },
    });
    const result = check(root);
    expect(result.status).not.toBe(0);
    expect(result.output).toMatch(/ok {4}.*has-local/);
    expect(result.output).toMatch(/FAIL {2}.*missing-local/);
  });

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
  });
});
