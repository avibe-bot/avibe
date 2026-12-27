import { afterEach, describe, expect, it } from 'vitest';

import { markWords, markedPassages, passages, passagesOf, placed, type QuotedPassage } from './passages';

const from = (message_id: string, text: string): QuotedPassage => ({ message_id, text });

describe('passages', () => {
  afterEach(() => passages.discardAll());

  it('puts the words between the marks of the page, and those inside into their other form', () => {
    expect(markWords(' 他说「好」和“行” ', 'zh-CN').marked).toBe('「他说『好』和“行”」');
    expect(markWords('He said “don’t”', 'en').marked).toBe('“He said ‘don’t’”');
  });

  it('knows only what still stands there as it was put in', () => {
    passages.add('s', from('a', 'one'));
    passages.add('s', from('b', 'two'));
    expect(passages.in('s', 'x 「two」 y 「one」')).toEqual([from('a', 'one'), from('b', 'two')]);
    expect(passages.in('s', '「one」 and two')).toEqual([from('a', 'one')]);
    expect(passages.in('s', '「ones」')).toEqual([]);
    expect(passages.in('other', '「one」')).toEqual([]);
  });

  it('tells the same words from two messages apart by their order, and not at all once one is gone', () => {
    passages.add('s', from('a', 'yes'));
    passages.add('s', from('b', 'yes'), ''); // Before the first.
    passages.add('s', from('c', 'yes'), '「yes」 「yes」 ');
    expect(placed('「yes」 「yes」 “yes”', passages.in('s', '「yes」 「yes」 “yes”')).map((each) => each.message_id)).toEqual(['b', 'a', 'c']);
    expect(passages.in('s', '「yes」 「yes」')).toEqual([]);
  });

  it('counts the same words from one message as often as they stand there', () => {
    passages.add('s', from('a', 'yes'));
    passages.add('s', from('a', 'yes'));
    expect(passages.in('s', 'only 「yes」')).toHaveLength(1);
  });

  it('keeps which of the same words of one message he picked, and says none once one of them is gone', () => {
    const [first, second] = [0, 1].map((nth) => ({ ...from('a', 'yes'), nth }));
    passages.read('s', [first, second]);
    passages.read('s', [second]);
    const text = '「yes」 and 「yes」';
    expect(passages.in('s', text)).toEqual([first, second]);
    const row = { text, passages: placed(text, [first, second]) };
    expect(passagesOf(row as never)).toEqual([first, second]);
    expect(markedPassages(text, row.passages)!.found.map((each) => each.nth)).toEqual([0, 1]);
    expect(passages.in('s', 'only 「yes」')).toEqual([]);
  });

  it('forgets those that went out, and keeps what he put in meanwhile', () => {
    passages.add('s', from('a', 'one'));
    const gone = passages.in('s', '「one」');
    passages.add('s', from('b', 'one'));
    passages.sent('s', gone);
    expect(passages.in('s', '「one」')).toEqual([from('b', 'one')]);
  });

  it('takes from a saved draft what it does not know yet', () => {
    passages.add('s', from('a', 'one'));
    passages.read('s', [from('a', 'one'), from('b', 'two'), from('b', 'two')]);
    passages.read('s', [from('b', 'two')]);
    passages.read('s', undefined);
    expect(passages.in('s', '「one」「two」「two」')).toHaveLength(3);
  });

  it('gives them back with the message they stand in', () => {
    const text = '🍵 「one」, “two”';
    const row = { text, passages: placed(text, [from('b', 'two'), from('a', 'one')]) };
    expect(passagesOf(row as never)).toEqual([from('a', 'one'), from('b', 'two')]);
    expect(markedPassages(text, row.passages)!.found[1]).toMatchObject({ open: '“', close: '”', first: 0, last: 0, words: 'two' });
  });
});
