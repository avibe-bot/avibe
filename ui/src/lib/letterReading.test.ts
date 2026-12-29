import { describe, expect, it } from 'vitest';

import cases from './letterReading.cases.json';
import {
  collectVisibleLetterText,
  readLetter,
  type LetterMdastNode,
} from './letterReading';

interface LetterCase {
  name: string;
  input: string;
  mode: 'markdown' | 'plain';
  mustContain?: string[];
  mustNotContain?: string[];
  mustHaveTypes?: string[];
  mustNotHaveTypes?: string[];
}

function collectNodeTypes(root: LetterMdastNode): Set<string> {
  const types = new Set<string>();
  const stack: LetterMdastNode[] = [root];
  while (stack.length > 0) {
    const cur = stack.pop()!;
    types.add(cur.type);
    if (cur.children) {
      for (const child of cur.children) stack.push(child);
    }
  }
  return types;
}

describe('letterReading table of cases', () => {
  it.each((cases as LetterCase[]).map((entry) => [entry.name, entry]))('%s', (_name, entry) => {
    const result = readLetter(entry.input);
    expect(result.mode).toBe(entry.mode);
    const visible = result.mode === 'plain' ? result.text : collectVisibleLetterText(result.tree);
    for (const needle of entry.mustContain ?? []) {
      expect(visible).toContain(needle);
    }
    for (const forbidden of entry.mustNotContain ?? []) {
      expect(visible).not.toContain(forbidden);
      if (result.mode === 'markdown') {
        expect(JSON.stringify(result.tree)).not.toContain(forbidden);
      }
    }
    if (result.mode === 'markdown') {
      const types = collectNodeTypes(result.tree);
      for (const t of entry.mustHaveTypes ?? []) {
        expect(types.has(t)).toBe(true);
      }
      for (const t of entry.mustNotHaveTypes ?? []) {
        expect(types.has(t)).toBe(false);
      }
    }
  });
});

describe('letterReading bounds against pathological 32 KiB inputs (gate deputy bounds.mjs)', () => {
  const K = 32768;
  const cols = (n: number) => `${'|a'.repeat(n)}|\n${'|-'.repeat(n)}|\n`;
  const tab = (k: number) => {
    const n = Math.floor(k / 8);
    const h = cols(n);
    return h + '|\n'.repeat(Math.floor((k - h.length) / 2));
  };

  const payloads: Array<[string, string, 'plain' | 'markdown', string | null]> = [
    ['quotes (32k >)', `${'>'.repeat(K - 2)} a`, 'plain', 'markers'],
    ['emph (4000 nested * **)', `${'*a **b '.repeat(2000)}${' c** d*'.repeat(2000)}`, 'plain', 'runs'],
    ['table (32 KiB wide empty rows)', tab(K), 'plain', 'cells'],
    ['foot (8192 footnote marks)', `${'[^a]'.repeat(K / 4)}\n\n[^a]: x`, 'plain', 'marks'],
    ['links (8192 unclosed [a]()', '[a]('.repeat(K / 4), 'markdown', null],
    ['lists (16k nested - )', `${'- '.repeat(K / 2 - 1)}a`, 'plain', 'markers'],
    ['nums (10k nested 1. )', `${'1. '.repeat(10000)}a`, 'plain', 'markers'],
    ['lines (780 x 20 markers)', `${'- '.repeat(20)}a\n`.repeat(780), 'plain', 'deep'],
    ['stair (175 indented list levels)', Array.from({ length: 175 }, (_, i) => `${'  '.repeat(i)}- a`).join('\n'), 'plain', 'deep'],
    ['table8k (8 KiB wide empty rows)', tab(8192), 'plain', 'cells'],
    ['emph500 (1000 nested * **)', `${'*a **b '.repeat(500)}${' c** d*'.repeat(500)}`, 'plain', 'deep'],
    ['stars1990 (1990 runs)', '*a '.repeat(1990), 'markdown', null],
    ['rule (60 hyphens)', `${'-'.repeat(60)}\n\ntext`, 'markdown', null],
    ['normal (300-row 2-col table)', `| a | b |\n|---|---|\n${'| 1 | 2 |\n'.repeat(300)}\n> hi\n\n- a\n  - b\n    - c`, 'markdown', null],
  ];

  it.each(payloads)('handles %s without hanging', (_label, input, expectedMode, expectedReason) => {
    const start = performance.now();
    const result = readLetter(input);
    const elapsed = performance.now() - start;
    expect(result.mode).toBe(expectedMode);
    if (result.mode === 'plain' && expectedReason) {
      expect(result.reason).toBe(expectedReason);
    }
    expect(elapsed).toBeLessThan(5000);
  });
});
