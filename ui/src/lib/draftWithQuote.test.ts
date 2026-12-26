import { describe, expect, it } from 'vitest';

import { joinDraft, readStoredDraft, splitDraft, storedDraft } from './draftWithQuote';

describe('a draft with a quote', () => {
  const quote = { message_id: 'one', text: 'picked "words"' };

  it.each([
    ['typed', quote],
    ['', { message_id: 'one', text: null }],
    ['two\nlines', null],
  ])('is one string on its way and two things at both ends (%j)', (text, target) => {
    expect(splitDraft(joinDraft(text, target))).toEqual({ text, quote: target });
    const record = { version: 1, text: joinDraft(text, target) };
    // An older page reads `text` alone.
    expect(storedDraft(record).text).toBe(text);
    expect(readStoredDraft(JSON.parse(JSON.stringify(storedDraft(record))))).toEqual(record);
  });

  it('is another draft when only the quote is another one', () => {
    expect(joinDraft('typed', quote)).not.toBe(joinDraft('typed', { ...quote, text: null }));
    expect(joinDraft('typed', quote)).not.toBe('typed');
  });

  it('leaves text alone that only looks like one', () => {
    expect(splitDraft('a\u0000b')).toEqual({ text: 'a\u0000b', quote: null });
  });
});
