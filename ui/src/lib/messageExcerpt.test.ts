import { describe, expect, it } from 'vitest';

import { markdownToPlainText } from './messageExcerpt';

// A message read as plain text: the pet and a quote show it so.
describe('markdownToPlainText', () => {
  it.each([
    ['headings, lists, quotes and emphasis', '# Plan\n\n1. **Ship** it\n2. _Then_ rest\n\n> soon', 'Plan Ship it Then rest soon'],
    ['code keeps its text and its lines', 'Run:\n```sh\nnpm ci\nnpm test\n```\nand `vibe status`', 'Run: npm ci\nnpm test and vibe status'],
    ['links and images keep their labels', 'See [the PR](https://x.test/1) and ![chart](c.png)', 'See the PR and chart'],
    ['runs of whitespace become one space', '  one\n\n\ttwo   three  ', 'one two three'],
    ['nothing said', '', ''],
  ])('reads %s as plain text', (_case, text, excerpt) => {
    expect(markdownToPlainText(text)).toBe(excerpt);
  });
});
