import { describe, expect, it } from 'vitest';
import { unified } from 'unified';
import remarkParse from 'remark-parse';
import remarkGfm from 'remark-gfm';
import remarkCjkFriendly from 'remark-cjk-friendly/parseOnly';

import {
  MARKDOWN_BOUNDS,
  exceededMarkdownBound,
  shouldShowPlainMarkdown,
} from './markdownBounds';

function makeTable(cols: number, bodyRows: number, cell = 'v'): string {
  const header = `|${Array.from({ length: cols }, (_, i) => `c${i}`).join('|')}|\n`;
  const sep = `|${Array.from({ length: cols }, () => '---').join('|')}|\n`;
  const row = `|${Array.from({ length: cols }, () => cell).join('|')}|\n`;
  return header + sep + row.repeat(bodyRows);
}

function makeSparseTable(cols: number, bodyRows: number): string {
  const header = `${'|a'.repeat(cols)}|\n${'|-'.repeat(cols)}|\n`;
  return header + '|\n'.repeat(bodyRows);
}

describe('exceededMarkdownBound', () => {
  it('flags very large tables and allows tables just under the cell limit', () => {
    expect(exceededMarkdownBound(makeSparseTable(1_000, 2_000))).toBe('table-cells');
    expect(exceededMarkdownBound(makeTable(50, 399, 'x'))).toBeNull();
    expect(exceededMarkdownBound(makeTable(50, 400, 'x'))).toBe('table-cells');
    expect(exceededMarkdownBound(makeTable(30, 500, '123'))).toBeNull();
  });

  it('flags deeply nested blockquotes and allows nesting just under the limit', () => {
    expect(exceededMarkdownBound(`${'>'.repeat(MARKDOWN_BOUNDS.maxBlockDepth)} text`)).toBeNull();
    expect(exceededMarkdownBound(`${'>'.repeat(MARKDOWN_BOUNDS.maxBlockDepth + 1)} text`)).toBe('block-depth');
    expect(exceededMarkdownBound(`${'>'.repeat(32_000)} text`)).toBe('block-depth');
  });

  it('flags deeply nested lists and allows nesting just under the limit', () => {
    const depth = MARKDOWN_BOUNDS.maxBlockDepth;
    expect(exceededMarkdownBound(`${'- '.repeat(depth)}item`)).toBeNull();
    expect(exceededMarkdownBound(`${'- '.repeat(depth + 1)}item`)).toBe('block-depth');
    expect(exceededMarkdownBound(`${'- '.repeat(16_000)}item`)).toBe('block-depth');

    const stairUnder = Array.from({ length: depth }, (_, i) => `${'  '.repeat(i)}- item`).join('\n');
    const stairOver = Array.from({ length: depth + 1 }, (_, i) => `${'  '.repeat(i)}- item`).join('\n');
    expect(exceededMarkdownBound(stairUnder)).toBeNull();
    expect(exceededMarkdownBound(stairOver)).toBe('block-depth');
  });

  it('keeps fenced and indented code blocks with many quote or pipe lines within bounds', () => {
    const quotedCode = `\`\`\`\n${'> line\n'.repeat(5_000)}\`\`\`\n`;
    const pipedCode = `\`\`\`\n${'|a|b|c|d|\n'.repeat(5_000)}\`\`\`\n`;
    const unclosedCode = `\`\`\`sh\n${'> line\n'.repeat(5_000)}`;
    const blockquoteCode = `> \`\`\`\n${'> > line\n'.repeat(5_000)}> \`\`\`\n`;
    const indentedCode = '    > line\n'.repeat(5_000);

    expect(shouldShowPlainMarkdown(quotedCode)).toBe(false);
    expect(shouldShowPlainMarkdown(pipedCode)).toBe(false);
    expect(shouldShowPlainMarkdown(unclosedCode)).toBe(false);
    expect(shouldShowPlainMarkdown(blockquoteCode)).toBe(false);
    expect(shouldShowPlainMarkdown(indentedCode)).toBe(false);
  });

  it('respects closing code fence indentation limits and skips matched inline code spans', () => {
    const indentedFakeClose = `\`\`\`\n    \`\`\`\n${'>'.repeat(30)} still inside code\n\`\`\`\n`;
    const validIndentedClose = `\`\`\`\n   \`\`\`\n${'>'.repeat(30)} outside code\n`;
    const listIndentedFakeClose = `- item\n  \`\`\`\n      \`\`\`\n  ${'>'.repeat(30)} still inside list code\n  \`\`\`\n`;
    const listDedentedAfterCode = `- item\n  \`\`\`\n  code\n${'>'.repeat(30)} outside list\n`;
    const listFirstLineIndentedCode = `-     ${'['.repeat(25)}0${']'.repeat(25)}`;

    expect(exceededMarkdownBound(indentedFakeClose)).toBeNull();
    expect(exceededMarkdownBound(validIndentedClose)).toBe('block-depth');
    expect(exceededMarkdownBound(listIndentedFakeClose)).toBeNull();
    expect(exceededMarkdownBound(listDedentedAfterCode)).toBe('block-depth');
    expect(exceededMarkdownBound(listFirstLineIndentedCode)).toBeNull();

    const inlineBracketCode = `**Example**: \`${'['.repeat(25)}0${']'.repeat(25)}\``;
    const inlineDoubleTickCode = `\`\`${'*a **b '.repeat(300)}${' c** d*'.repeat(300)}\`\``;
    const unclosedTickOver = `\`${'['.repeat(30)}0${']'.repeat(30)}`;
    const distinctUnmatchedTicks = `Example ${Array.from({ length: 600 }, (_, i) => '`'.repeat(i + 1)).join(' x ')}`;

    expect(exceededMarkdownBound(inlineBracketCode)).toBeNull();
    expect(exceededMarkdownBound(inlineDoubleTickCode)).toBeNull();
    expect(exceededMarkdownBound(unclosedTickOver)).toBe('bracket-depth');

    const t0 = performance.now();
    expect(exceededMarkdownBound(distinctUnmatchedTicks)).toBeNull();
    expect(performance.now() - t0).toBeLessThan(100);
  });

  it('keeps ordinary long answers within bounds', () => {
    const deepSaneList = Array.from({ length: 12 }, (_, i) => `${'  '.repeat(i)}- level ${i}`).join('\n');
    const diff = (
      '--- a/src/example.ts\n' +
      '+++ b/src/example.ts\n' +
      '@@ -1,4 +1,4 @@\n' +
      '-const old_var_name = a * b;\n' +
      '+const new_var_name = a * b + 1;\n'
    ).repeat(100);
    const log = '2026-12-30 INFO [worker_pool] task_runner_id_123: a * b = ok_status\n'.repeat(100);
    const prose = 'Here is **bold** and *italic* prose with `code`, a_b_c, and [a link](https://example.com).\n\n'.repeat(1_000);
    const rule = `${'-'.repeat(60)}\n\ntext`;

    expect(shouldShowPlainMarkdown(deepSaneList)).toBe(false);
    expect(shouldShowPlainMarkdown(diff)).toBe(false);
    expect(shouldShowPlainMarkdown(log)).toBe(false);
    expect(shouldShowPlainMarkdown(prose)).toBe(false);
    expect(shouldShowPlainMarkdown(rule)).toBe(false);
  });

  it('flags very high emphasis, bracket, link, footnote, container, and length counts', () => {
    expect(exceededMarkdownBound('*a '.repeat(MARKDOWN_BOUNDS.maxEmphasisUnitsPerBlock))).toBeNull();
    expect(exceededMarkdownBound('*a '.repeat(MARKDOWN_BOUNDS.maxEmphasisUnitsPerBlock + 1))).toBe('emphasis');
    expect(exceededMarkdownBound(`${'*'.repeat(2_000)}a${'*'.repeat(2_000)}`)).toBe('emphasis');

    expect(exceededMarkdownBound(`${'['.repeat(MARKDOWN_BOUNDS.maxBracketDepth)}a${']'.repeat(MARKDOWN_BOUNDS.maxBracketDepth)}`)).toBeNull();
    expect(exceededMarkdownBound(`${'['.repeat(MARKDOWN_BOUNDS.maxBracketDepth + 1)}a`)).toBe('bracket-depth');

    expect(exceededMarkdownBound('[a]('.repeat(MARKDOWN_BOUNDS.maxLinkOpenersPerBlock))).toBeNull();
    expect(exceededMarkdownBound('[a]('.repeat(MARKDOWN_BOUNDS.maxLinkOpenersPerBlock + 1))).toBe('link-openers');

    expect(exceededMarkdownBound(`${'[^a]'.repeat(MARKDOWN_BOUNDS.maxFootnoteRefs)}\n\nnote`)).toBeNull();
    expect(exceededMarkdownBound(`${'[^a]'.repeat(MARKDOWN_BOUNDS.maxFootnoteRefs + 1)}\n\n[^a]: x`)).toBe('footnotes');

    expect(exceededMarkdownBound(`${'- '.repeat(20)}a\n`.repeat(400))).toBe('block-containers');
    expect(exceededMarkdownBound('a'.repeat(MARKDOWN_BOUNDS.maxChars + 1))).toBe('chars');
  });

  it('does not flip back from plain text to Markdown while streaming prefixes', () => {
    const samples = [
      makeTable(100, 250, 'v'),
      `Intro\n\n${'>'.repeat(35)} quote\n\nmore`,
      `Intro\n\n${'- '.repeat(30)}item\n\nmore`,
      `Before:\n\`\`\`sh\n${'> line\n'.repeat(400)}\`\`\`\nAfter`,
      `Start ${'*a **b '.repeat(140)}${' c** d*'.repeat(140)} end`,
      `Text ${'[^a]'.repeat(240)}\n\n[^a]: note`,
      `Text ${'[a]('.repeat(430)}tail`,
      `${'- '.repeat(MARKDOWN_BOUNDS.maxBlockDepth)}-word`,
      `> \t${']'.repeat(1_600)} tail`,
      `x${']'.repeat(1_600)} tail`,
    ];

    for (const full of samples) {
      let tripped = false;
      const step = full.length > 4_000 ? 19 : 1;
      for (let end = 1; end <= full.length; end += step) {
        const over = shouldShowPlainMarkdown(full.slice(0, end));
        if (over) {
          tripped = true;
        } else {
          expect(tripped).toBe(false);
        }
      }
    }
  });
});

describe('one paragraph holds a bounded number of marks', () => {
  const long = (unit: string) => unit.repeat(Math.floor(60_000 / unit.length));
  it.each([['closers', ']'], ['instructions', '<?'], ['dashes', 'a---'], ['open code', '``\\\n'], ['addresses', '__a@b.c'], ['pipes', '|a ']])('shows %s as plain text', (_name, unit) => {
    expect(exceededMarkdownBound(`x${long(unit)}`)).not.toBeNull();
  });
  it('counts a paragraph, not the message, and nothing inside a fence', () => {
    expect(exceededMarkdownBound('see [a](https://a.example) and `b` - **c**\n\n'.repeat(2_000))).toBeNull();
    expect(exceededMarkdownBound(`\`\`\`\n${long('a[0] | b < c - d\n')}\`\`\`\n`)).toBeNull();
  });
  it.each(['> \t', 'x\n0)\t~~~', 'x\n10) \t'])('skips nothing as code after a tab it cannot be sure of: %j', lead => {
    expect(exceededMarkdownBound(lead + ']'.repeat(1_600))).toBe('marks');
  });

  it('agrees with the parser across fixed-seed prefixes so prose paragraphs stay within the mark bound', () => {
    const parser = unified().use(remarkParse).use(remarkGfm).use(remarkCjkFriendly);
    const atoms = [
      '> ', '>', '- ', '-', '* ', '1. ', '10) ', '+ ', ' ', '  ', '    ', '\t',
      '```', '```js', '~~~', '````', '\n', '\n\n', '\r', '\r\n', 'a',
      '| a | b |\n|---|---|\n', '`', '``', '# ', '---', '<div>', '</div>',
      '<!--', '-->', '[a]: b', '[^1]: ', '\\', '<pre>', '\u00a0', '\f', '\v', '0',
    ];
    const suffixes = ['', '\n', '\nx'];
    const payload = ']'.repeat(MARKDOWN_BOUNDS.maxMarksPerBlock + 100);

    type AstNode = { type?: string; value?: string; children?: AstNode[] };
    const hasProsePayload = (node: AstNode): boolean =>
      (node.type === 'text' && typeof node.value === 'string' && node.value.includes(payload)) ||
      (Array.isArray(node.children) && node.children.some(hasProsePayload));

    for (const seed of [1, 2, 3]) {
      let state = seed;
      const next = () => {
        state = (state * 1103515245 + 12345) & 0x7fffffff;
        return state / 0x7fffffff;
      };
      const pick = <T,>(items: readonly T[]): T => items[Math.floor(next() * items.length)];

      for (let trial = 0; trial < 1_000; trial += 1) {
        const count = 1 + Math.floor(next() * 7);
        let prefix = '';
        for (let i = 0; i < count; i += 1) prefix += pick(atoms);
        const sample = prefix + payload + pick(suffixes);
        if (exceededMarkdownBound(sample) !== null) continue;
        expect(hasProsePayload(parser.parse(sample) as AstNode), JSON.stringify(prefix)).toBe(false);
      }
    }
  }, 20_000);
});
