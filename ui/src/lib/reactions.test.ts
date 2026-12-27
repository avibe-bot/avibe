import { describe, expect, it, vi } from 'vitest';

import type { MessageMark, MessageReaction, WorkbenchMessage } from '../context/ApiContext';
import { applyMessageUpdateById, fenceWindowAgainstHeld, inPlaceOf, patchReadProvenance, withStanding } from './messageRevision';
import { keyOf, ReactionTaps, withTapped, type Stands, type Tapped } from './reactions';
import { mergeById } from './transcriptOrder';

const his = (emoji: string): MessageReaction => ({ emoji, by: 'user', mine: true });
const partners: MessageReaction = { emoji: '🎉', by: 'agent' };
const settle = () => new Promise((done) => { setTimeout(done); });

/** A message on the page, and an instance that answers when it is told to. */
function chat() {
  const taps = new ReactionTaps();
  let row = { id: 'm' } as WorkbenchMessage;
  let over: readonly Tapped[] = [];
  const sent: Array<string | null> = [];
  const answer: Array<{ ok: (stands: Stands) => void; no: (error: Error) => void }> = [];
  const failed = vi.fn();
  const now = () => over.reduce(withTapped, row);
  const seen = () => [...(now().reactions ?? []).map((each) => each.emoji), ...(now().marks ?? []).map((each) => `${each.emoji} ${each.text}`)].join(' ');
  return {
    seen, sent, failed,
    tap: async (emoji: string, text?: string, ...gone: string[]) => {
      taps.put(now(), emoji, text ? { text, nth: 0 } : null, {
        gone: gone.map((each) => keyOf({ text: each, nth: 0 })),
        send: (mine) => { sent.push(text ? `${mine} ${text}` : mine); return new Promise((ok, no) => { answer.push({ ok, no }); }); },
        show: (tapped) => { over = tapped; },
        saved: (stands) => { row = withStanding(row, stands); },
        failed,
      });
      await settle();
    },
    comes: (reactions: MessageReaction[], reactions_count: number, marks: MessageMark[] = []) => { row = inPlaceOf(row, { ...row, reactions, marks, reactions_count }); },
    ok: async (at: number, reactions: MessageReaction[], reactions_count: number, marks: MessageMark[] = []) => { answer[at].ok({ reactions, marks, reactions_count }); await settle(); },
    no: async (at: number) => { answer[at].no(new Error('busy')); await settle(); },
  };
}

describe('his taps on one message', () => {
  it('go out one after the other, and of those tapped meanwhile only the last', async () => {
    const page = chat();
    await page.tap('✅');
    await page.tap('👍'); await page.tap('❤️'); await page.tap('❤️');
    expect(page.sent).toEqual(['✅']);
    expect(page.seen()).toBe('');
    await page.ok(0, [his('✅')], 1);
    expect(page.sent).toEqual(['✅', null]);
    expect(page.seen()).toBe('');
    await page.ok(1, [], 2);
    expect(page.seen()).toBe('');
    await page.tap('👍');
    expect(page.sent).toEqual(['✅', null, '👍']);
  });

  it('go on standing there while something comes in that tells of the time before', async () => {
    const page = chat();
    await page.tap('✅'); await page.tap('👍');
    page.comes([his('✅')], 1);
    expect(page.seen()).toBe('👍');
    await page.ok(0, [his('✅')], 1);
    await page.ok(1, [partners, his('👍')], 3);
    expect(page.seen()).toBe('🎉 👍');
    // Asked before the tap, and answered only now.
    page.comes([his('✅')], 1);
    page.comes([], 0);
    expect(page.seen()).toBe('🎉 👍');
    page.comes([partners], 4);
    expect(page.seen()).toBe('🎉');
  });

  it('fall back to what the instance told last when the last one fails, and he is told once', async () => {
    const page = chat();
    await page.tap('✅'); await page.tap('👍');
    await page.ok(0, [his('✅')], 1);
    page.comes([his('✅'), partners], 2);
    expect(page.seen()).toBe('🎉 👍');
    await page.no(1);
    expect(page.seen()).toBe('✅ 🎉');
    expect(page.failed).toHaveBeenCalledTimes(1);
  });

  it('on several words all go out, one after the other, and all stand there until the last is answered', async () => {
    const page = chat();
    const on = (emoji: string, text: string): MessageMark => ({ ...his(emoji), text, nth: 0 });
    await page.tap('✅', 'title'); await page.tap('✅', 'hint'); await page.tap('👍'); await page.tap('❤️', 'hint'); await page.tap('✅', 'end');
    expect(page.sent).toEqual(['✅ title']);
    const all = '👍 ✅ title ❤️ hint ✅ end';
    expect(page.seen()).toBe(all);
    await page.ok(0, [], 1, [on('✅', 'title')]);
    await page.ok(1, [his('👍')], 2, [on('✅', 'title')]);
    expect(page.seen()).toBe(all);
    await page.ok(2, [his('👍')], 3, [on('✅', 'title'), on('❤️', 'hint')]);
    await page.no(3);
    expect(page.sent).toEqual(['✅ title', '👍', '❤️ hint', '✅ end']);
    expect(page.seen()).toBe('👍 ✅ title ❤️ hint');
    expect(page.failed).toHaveBeenCalledTimes(1);
  });

  it('each fall back alone, and hide nothing that comes in meanwhile', async () => {
    const page = chat();
    const on = (each: MessageReaction, text: string): MessageMark => ({ ...each, text, nth: 0 });
    await page.tap('✅', 'title'); await page.tap('❤️', 'hint');
    await page.no(0);
    expect([page.seen(), page.failed.mock.calls.length]).toEqual(['❤️ hint', 1]);
    page.comes([partners], 1, [on({ emoji: '🔥', by: 'user' }, 'end')]);
    expect(page.seen()).toBe('🎉 🔥 end ❤️ hint');
    await page.ok(1, [partners], 2, [on({ emoji: '🔥', by: 'user' }, 'end'), on(his('❤️'), 'hint')]);
    expect(page.seen()).toBe('🎉 🔥 end ❤️ hint');
  });

  it('on words that gave way a moment ago put it there again, and take nothing back', async () => {
    const page = chat();
    const on = (each: MessageReaction, text: string): MessageMark => ({ ...each, text, nth: 0 });
    page.comes([], 1, [on(his('✅'), 'two words')]);
    await page.tap('❤️', 'only two words', 'two words');
    expect(page.seen()).toBe('❤️ only two words');
    await page.tap('✅', 'two words', 'only two words');
    expect(page.seen()).toBe('✅ two words');
    await page.ok(0, [], 2, [on(his('❤️'), 'only two words')]);
    await page.ok(1, [], 3, [on(his('✅'), 'two words')]);
    expect([page.sent, page.seen()]).toEqual([['❤️ only two words', '✅ two words'], '✅ two words']);
  });

  it('go on after one that failed, without a word about it', async () => {
    const page = chat();
    await page.tap('✅'); await page.tap('👍');
    await page.no(0);
    expect(page.sent).toEqual(['✅', '👍']);
    await page.ok(1, [his('👍')], 1);
    expect(page.seen()).toBe('👍');
    expect(page.failed).not.toHaveBeenCalled();
  });
});

describe.each([['its words may change', 1], ['a message of his', null]])('a copy of a row from before a change, %s', (_kind, revision) => {
  const row = (reactions: MessageReaction[], reactions_count?: number, over: Partial<WorkbenchMessage> = {}) => ({
    id: 'm', session_id: 's', author: 'agent', type: 'result', text: 'Now?', content: {}, metadata: {}, created_at: '2026-12-27T01:00:00Z', reactions, reactions_count, ...over,
  }) as unknown as WorkbenchMessage;
  const same = (revision === null ? { author: 'user', type: 'user' } : { revision }) as Partial<WorkbenchMessage>;
  const held = row([his('✅')], 3, same);
  it.each<[string, (next: WorkbenchMessage) => WorkbenchMessage]>([
    ['an event', (next) => applyMessageUpdateById([held], next)[0]],
    ['a read', (next) => mergeById([held], [next])[0]],
    ['what a read adds', (next) => patchReadProvenance(held, next)],
    ['a window swapped in', (next) => fenceWindowAgainstHeld([held], [next])[0]],
  ])('brings no emoji back and takes none away: %s', (_, put) => {
    for (const old of [row([], undefined, same), row([his('👍')], 2, same)]) expect(put(old)).toMatchObject({ reactions: [his('✅')], reactions_count: 3 });
    expect(put(row([], 4, same)).reactions).toEqual([]);
    // Nothing changed but the count: a copy older than that one is still told apart.
    expect(put(row([his('✅')], 5, same)).reactions_count).toBe(5);
  });
});

describe('emojis on words, when the message changes', () => {
  const on = (text: string): MessageMark => ({ ...his('✅'), text, nth: 0 });
  const row = (revision: number, marks: MessageMark[], reactions_count = 2) => ({
    id: 'm', session_id: 's', author: 'agent', type: 'result', text: `Version ${revision}`, content: {}, metadata: {}, created_at: '2026-12-27T01:00:00Z', revision, marks, reactions_count,
  }) as unknown as WorkbenchMessage;
  const marks = (each: WorkbenchMessage) => each.marks?.map(({ text }) => text);

  it('go with the words of the version that stays', () => {
    const held = row(2, [on('title')]);
    expect(marks(applyMessageUpdateById([held], row(3, []))[0])).toEqual([]);
    // An older version is not taken, nor what was found in it.
    expect(marks(mergeById([held], [row(1, [on('title'), on('gone')])])[0])).toEqual(['title']);
    expect(marks(fenceWindowAgainstHeld([held], [row(1, [on('title'), on('gone')])])[0])).toEqual(['title']);
    expect(marks(applyMessageUpdateById([held], row(2, [on('title'), on('hint')], 3))[0])).toEqual(['title', 'hint']);
    expect(marks(withStanding(held, { marks: [], reactions_count: 1 }))).toEqual(['title']);
  });
});
