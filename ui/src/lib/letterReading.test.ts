import { describe, expect, it } from 'vitest';

import cases from './letterReading.cases.json';
import {
  readLetter,
  type LetterMdastNode,
} from './letterReading';

/** Flatten all visible text inside a repaired `LetterMdastNode` tree (including code info, image alt/title, link URLs). */
function collectVisibleLetterText(node: LetterMdastNode): string {
  const parts: string[] = [];
  const stack: LetterMdastNode[] = [node];
  while (stack.length > 0) {
    const cur = stack.pop()!;
    const hProps = cur.data?.hProperties;
    if (typeof hProps?.['data-code-info'] === 'string' && hProps['data-code-info']) {
      parts.push(hProps['data-code-info']);
    }
    if (cur.type === 'image' || cur.type === 'imageReference') {
      if (typeof cur.alt === 'string' && cur.alt) parts.push(cur.alt);
      if (typeof cur.title === 'string' && cur.title) parts.push(cur.title);
      else if (typeof hProps?.['data-image-title'] === 'string' && hProps['data-image-title']) {
        parts.push(hProps['data-image-title']);
      }
    }
    if (typeof cur.value === 'string' && cur.value) {
      parts.push(cur.value);
    }
    const children = cur.children;
    if (children) {
      for (let i = children.length - 1; i >= 0; i -= 1) {
        stack.push(children[i]);
      }
    }
  }
  return parts.join(' ');
}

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

  const payloads: Array<[string, string, 'plain' | 'markdown']> = [
    ['quotes (32k >)', `${'>'.repeat(K - 2)} a`, 'plain'],
    ['emph (4000 nested * **)', `${'*a **b '.repeat(2000)}${' c** d*'.repeat(2000)}`, 'plain'],
    ['table (32 KiB wide empty rows)', tab(K), 'plain'],
    ['foot (8192 footnote marks)', `${'[^a]'.repeat(K / 4)}\n\n[^a]: x`, 'plain'],
    ['links (8192 unclosed [a]()', '[a]('.repeat(K / 4), 'plain'],
    ['lists (16k nested - )', `${'- '.repeat(K / 2 - 1)}a`, 'plain'],
    ['nums (10k nested 1. )', `${'1. '.repeat(10000)}a`, 'plain'],
    ['lines (780 x 20 markers)', `${'- '.repeat(20)}a\n`.repeat(780), 'plain'],
    ['stair (175 indented list levels)', Array.from({ length: 175 }, (_, i) => `${'  '.repeat(i)}- a`).join('\n'), 'plain'],
    ['table8k (8 KiB wide empty rows)', tab(8192), 'plain'],
    ['emph500 (1000 nested * **)', `${'*a **b '.repeat(500)}${' c** d*'.repeat(500)}`, 'plain'],
    ['stars1990 (1990 runs)', '*a '.repeat(1990), 'plain'],
    ['rule (60 hyphens)', `${'-'.repeat(60)}\n\ntext`, 'markdown'],
    ['normal (300-row 2-col table)', `| a | b |\n|---|---|\n${'| 1 | 2 |\n'.repeat(300)}\n> hi\n\n- a\n  - b\n    - c`, 'markdown'],
  ];

  it.each(payloads)('handles %s without hanging', (_label, input, expectedMode) => {
    const start = performance.now();
    const result = readLetter(input);
    const elapsed = performance.now() - start;
    expect(result.mode).toBe(expectedMode);
    expect(elapsed).toBeLessThan(1000);
  });

  it('bounds expanded table cells before padding rows when a narrow header has one wide body row', () => {
    // Header has 1 column, one body row has 1,000 cells, and 100 body rows have 1 cell:
    // header-width count is 102, but padding every row to 1,000 columns would allocate 102,000 cells.
    const narrowWide = `| a |\n|---|\n|${'x|'.repeat(1000)}\n${'|1|\n'.repeat(100)}`;
    const start = performance.now();
    const result = readLetter(narrowWide);
    const elapsed = performance.now() - start;
    expect(result.mode).toBe('plain');
    if (result.mode === 'plain') {
      expect(result.reason).toBe('table-cells');
    }
    expect(elapsed).toBeLessThan(1000);
  });

  it('bounds repeated reference-title expansion before rendering to prevent multi-megabyte amplification', () => {
    // ~31.5 KB input: 1,900 [x] references to one 22,000-char definition title would expand to >41 MB.
    const amplified = `${'[x]\n\n'.repeat(1900)}[x]: https://example.com "${'a'.repeat(22_000)}"`;
    const start = performance.now();
    const result = readLetter(amplified);
    const elapsed = performance.now() - start;
    expect(result.mode).toBe('plain');
    if (result.mode === 'plain') {
      expect(result.reason).toBe('chars');
    }
    expect(elapsed).toBeLessThan(1000);
  });
});
