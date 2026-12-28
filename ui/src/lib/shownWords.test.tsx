/* @vitest-environment jsdom */

import { cleanup, render } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { Markdown } from '../components/ui/markdown';
import { spanOf, wordsOf } from './letters';
import cases from './shownWords.fixture.json';

vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));

// `storage/shown_words.py` tells the words of a bubble without drawing it. A quote is found by them, so both sides
// read one list. The browser separates blocks and cells in its own way: only what is no space and no `|` counts.
const letters = (text: string) => text.replace(/[\s|]/g, '');

describe('the words a bubble shows', () => {
  afterEach(cleanup);

  it.each(cases)('are the ones the instance counts in %j', ({ markdown, words }) => {
    const { container } = render(<Markdown content={markdown} />);
    expect(letters(container.textContent ?? '')).toBe(letters(words));
  });

  it.each(cases.flatMap(({ markdown, places = [] }) => places.map(([words, nth, before]) => ({ markdown, words: String(words), nth, before }))))(
    'stand at the same places: %j', ({ markdown, words, nth, before }) => {
      const { container } = render(<Markdown content={markdown} />);
      const all = wordsOf(container);
      // Counted as Python counts: an emoji is one, or as many as it has parts.
      expect(Array.from(all.text.slice(0, spanOf(all, { text: words, nth: Number(nth) })?.start))).toHaveLength(Number(before));
    },
  );
});
