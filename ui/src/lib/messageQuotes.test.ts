import { describe, expect, it } from 'vitest';

import type { WorkbenchMessage } from '../context/ApiContext';
import { canBeQuoted, closeQuotes, quoteOf } from './messageQuotes';

const message = (over: object) => ({
  id: 'one', platform: 'avibe', author: 'agent', type: 'result', text: 'Words', content: {}, created_at: '2026-12-26T12:00:00Z', ...over,
}) as unknown as WorkbenchMessage;
const sentence = (line: number, lines = 1) => ({ line, lines, text: '', message_id: 'one' });

describe('pointing at a message', () => {
  it('says of the whole message its first line, and that there is more', () => {
    expect(quoteOf(message({ text: '\n## The **page**\n\nis green' }))).toMatchObject({ text: 'The page', more: true, selection: null });
    expect(quoteOf(message({ text: 'All of it' }))).not.toHaveProperty('more');
    expect(quoteOf(message({ text: 'a\nb c' }), 'a\n b')).toMatchObject({ text: 'a b', selection: 'a b', picked: true });
  });

  it('names a picture or a file where there are no words', () => {
    expect(quoteOf(message({ text: '', content: { attachments: [{ kind: 'image' }] } }))).toMatchObject({ kind: 'image', text: '' });
    expect(quoteOf(message({ text: '', content: { attachments: [{ kind: 'file', name: 'plan.pdf' }] } }))).toMatchObject({ kind: 'file', name: 'plan.pdf' });
  });

  it.each([
    [true, {}],
    [true, { author: 'user', type: 'user' }],
    [true, { type: 'output' }],
    [true, { text: '', content: { attachments: [{ kind: 'image' }] } }],
    [false, { text: '' }],
    [false, { withdrawn: true }],
    [false, { author: 'user', type: 'user', delivery_pending: true }],
    [false, { author: 'user', type: 'user', unsent: true }],
    [false, { author: 'harness', type: 'harness' }],
    [false, { type: 'notify' }],
    [false, { platform: 'slack' }],
  ])('is possible (%s) with %o', (possible, over) => {
    expect(canBeQuoted(message(over))).toBe(possible);
  });
});

describe('the end of a quote in an answer', () => {
  it('stands where its own lines end, and is found again by its line', () => {
    const { text, edits, at } = closeQuotes('> one\nFirst.\n> two\n> more\n\nSecond.\n> three', [sentence(0), sentence(2, 2), sentence(6)]);
    expect(text).toBe('> one\n\nFirst.\n> two\n> more\n\nSecond.\n> three');
    expect(edits).toEqual([{ start: 6, end: 6, inserted: 1 }]);
    expect([...at.keys()]).toEqual([1, 4, 8]);
  });

  it('leaves every other quote as Markdown has it', () => {
    const plain = '> not his\nruns on';
    expect(closeQuotes(plain, [])).toMatchObject({ text: plain, edits: [] });
    expect(closeQuotes(plain, [sentence(1)]).text).toBe(plain); // The text changed since the instance read it.
  });
});
