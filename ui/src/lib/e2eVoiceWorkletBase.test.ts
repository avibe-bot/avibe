// Static PR-gate invariant (runs in Vitest with no browser) for the Playwright
// voice-worklet stub contract documented in `ui/e2e/support/browserTest.ts`
// (#3224, #3293):
//   1. No Playwright suite directory under `ui/e2e/<suite>/` may mix files on
//      `support/browserTest` with files importing `test` directly from
//      `@playwright/test`.
//   2. Inside any suite on `support/browserTest`, every `browser.newContext(...)`
//      call must pass that context to `stubVoiceWorklet(...)` before opening a
//      page, unless preceded by an explicit `// voice-worklet-opt-out: <reason>`
//      comment.

import { readdirSync, readFileSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

const UI_ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '../..');
const E2E_ROOT = join(UI_ROOT, 'e2e');
const IGNORED_DIRS = new Set(['support', '.artifacts']);

const VALUE_IMPORT_RE =
  /^[ \t]*import\s+(?!type\b)(?:\{([\s\S]*?)\}|[^'";\n]+)\s+from\s+['"]([^'"]+)['"]/gm;
const NEW_CONTEXT_RE =
  /(?:(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*)?(?:await\s+)?\b\w+\.newContext\s*\(/;
const OPT_OUT_RE = /\/\/\s*voice-worklet-opt-out:\s*\S+/;

function importsTestValue(specifiers: string | undefined): boolean {
  if (!specifiers) return false;
  return specifiers.split(',').some((raw) => {
    const token = raw.trim();
    if (!token || token.startsWith('type ')) return false;
    const imported = token.split(/\s+as\s+/)[0]?.trim();
    return imported === 'test';
  });
}

function lineNumberAt(source: string, index: number): number {
  let line = 1;
  for (let i = 0; i < index; i += 1) {
    if (source.charCodeAt(i) === 10) line += 1;
  }
  return line;
}

function classifyTestImport(source: string): {
  supportBaseLine: number | null;
  directPlaywrightLine: number | null;
} {
  let supportBaseLine: number | null = null;
  let directPlaywrightLine: number | null = null;
  VALUE_IMPORT_RE.lastIndex = 0;
  for (const match of source.matchAll(VALUE_IMPORT_RE)) {
    const [, named, specifier] = match;
    if (!importsTestValue(named)) continue;
    const line = lineNumberAt(source, match.index ?? 0);
    if (/(?:^|\/)support\/browserTest(?:\.ts)?$/.test(specifier)) {
      supportBaseLine ??= line;
    } else if (specifier === '@playwright/test') {
      directPlaywrightLine ??= line;
    }
  }
  return { supportBaseLine, directPlaywrightLine };
}

function hasOptOutComment(lines: string[], callIndex: number): boolean {
  if (OPT_OUT_RE.test(lines[callIndex])) return true;
  for (let i = callIndex - 1; i >= Math.max(0, callIndex - 3); i -= 1) {
    const trimmed = lines[i].trim();
    if (!trimmed) continue;
    if (OPT_OUT_RE.test(trimmed)) return true;
    if (!trimmed.startsWith('//')) break;
  }
  return false;
}

function hasStubCallAfter(lines: string[], callIndex: number, varName: string | undefined): boolean {
  const windowEnd = Math.min(lines.length, callIndex + 25);
  const stubPattern = varName
    ? new RegExp(`\\bstubVoiceWorklet\\s*\\(\\s*${varName}\\b`)
    : /\bstubVoiceWorklet\s*\(/;
  const pagePattern = varName
    ? new RegExp(`\\b${varName}\\.newPage\\s*\\(`)
    : /\.newPage\s*\(/;
  for (let i = callIndex; i < windowEnd; i += 1) {
    const line = lines[i];
    if (stubPattern.test(line)) return true;
    if (i > callIndex && pagePattern.test(line)) return false;
  }
  return false;
}

describe('e2e voice-worklet base invariants', () => {
  it('keeps Playwright suites consistent on support/browserTest and stubs every manual browser.newContext()', () => {
    const suiteDirs = readdirSync(E2E_ROOT, { withFileTypes: true })
      .filter((entry) => entry.isDirectory() && !entry.name.startsWith('.') && !IGNORED_DIRS.has(entry.name))
      .map((entry) => entry.name)
      .sort();

    expect(suiteDirs.length).toBeGreaterThan(0);

    const violations: string[] = [];

    for (const suite of suiteDirs) {
      const dir = join(E2E_ROOT, suite);
      const entries = readdirSync(dir, { withFileTypes: true })
        .filter((entry) => entry.isFile() && /\.tsx?$/.test(entry.name))
        .map((entry) => entry.name)
        .sort();

      const supportBaseFiles: string[] = [];
      const directPlaywrightFiles: { file: string; line: number }[] = [];

      for (const file of entries) {
        const source = readFileSync(join(dir, file), 'utf8');
        const { supportBaseLine, directPlaywrightLine } = classifyTestImport(source);
        if (supportBaseLine !== null) supportBaseFiles.push(file);
        if (directPlaywrightLine !== null) {
          directPlaywrightFiles.push({ file, line: directPlaywrightLine });
        }
      }

      if (supportBaseFiles.length === 0) continue;

      for (const { file, line } of directPlaywrightFiles) {
        violations.push(
          `${suite}/${file}:${line}: imports \`test\` directly from '@playwright/test' inside suite '${suite}' (which uses support/browserTest)`,
        );
      }

      for (const file of entries) {
        const source = readFileSync(join(dir, file), 'utf8');
        const lines = source.split('\n');
        for (let i = 0; i < lines.length; i += 1) {
          const line = lines[i];
          if (line.trim().startsWith('//') || line.trim().startsWith('*')) continue;
          const match = NEW_CONTEXT_RE.exec(line);
          if (!match) continue;
          const varName = match[1];
          if (hasOptOutComment(lines, i)) continue;
          if (hasStubCallAfter(lines, i, varName)) continue;
          violations.push(
            `${suite}/${file}:${i + 1}: calls \`newContext(\` without \`stubVoiceWorklet(${varName ?? 'context'})\` or a \`// voice-worklet-opt-out: <reason>\` comment`,
          );
        }
      }
    }

    expect(violations, violations.join('\n')).toEqual([]);
  });
});
