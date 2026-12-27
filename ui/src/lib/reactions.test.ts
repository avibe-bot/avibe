import { describe, expect, it, vi } from 'vitest';

import type { MessageReaction } from '../context/ApiContext';
import { ReactionTaps } from './reactions';

const his = (emoji: string): MessageReaction => ({ emoji, by: 'user', mine: true });
const partners: MessageReaction = { emoji: '🎉', by: 'agent' };

/** A message on the page, and an instance that answers when it is told to. */
function chat() {
  const taps = new ReactionTaps();
  const row: { id: string; reactions?: MessageReaction[] } = { id: 'm' };
  const sent: Array<string | null> = [];
  const answer: Array<{ ok: (reactions: MessageReaction[]) => void; no: (error: Error) => void }> = [];
  const failed = vi.fn();
  return {
    row, sent, failed, taps,
    tap: (emoji: string) => taps.put(row, emoji, {
      send: (mine) => { sent.push(mine); return new Promise((ok, no) => { answer.push({ ok, no }); }); },
      show: (reactions) => { row.reactions = reactions; },
      failed,
    }),
    live: (reactions: MessageReaction[] | undefined) => { row.reactions = taps.incoming({ ...row, reactions }).reactions; },
    ok: async (at: number, reactions: MessageReaction[]) => { answer[at].ok(reactions); await new Promise((done) => { setTimeout(done); }); },
    no: async (at: number) => { answer[at].no(new Error('busy')); await new Promise((done) => { setTimeout(done); }); },
  };
}
const start = () => new Promise((done) => { setTimeout(done); });

describe('his taps on one message', () => {
  it('go out one after the other, and of those tapped meanwhile only the last', async () => {
    const page = chat();
    page.tap('✅'); await start();
    page.tap('👍'); page.tap('❤️'); page.tap('❤️'); await start();
    expect(page.sent).toEqual(['✅']);
    expect(page.row.reactions).toEqual([]);
    await page.ok(0, [his('✅')]);
    expect(page.sent).toEqual(['✅', null]);
    expect(page.row.reactions).toEqual([]);
    await page.ok(1, []);
    expect(page.row.reactions).toEqual([]);
    page.tap('👍'); await start();
    expect(page.sent).toEqual(['✅', null, '👍']);
  });

  it('are not overwritten by a live row that tells of the time before', async () => {
    const page = chat();
    page.tap('✅'); await start(); page.tap('👍');
    page.live([his('✅')]);
    expect(page.row.reactions).toEqual([his('👍')]);
    await page.ok(0, [his('✅')]);
    await page.ok(1, [partners, his('👍')]);
    expect(page.row.reactions).toEqual([partners, his('👍')]);
    page.live([partners]);
    expect(page.row.reactions).toEqual([partners]);
  });

  it('fall back to what the instance told last when the last one fails, and he is told once', async () => {
    const page = chat();
    page.tap('✅'); await start(); page.tap('👍');
    await page.ok(0, [his('✅')]);
    page.live([his('✅'), partners]);
    expect(page.row.reactions).toEqual([his('👍')]);
    await page.no(1);
    expect(page.row.reactions).toEqual([his('✅'), partners]);
    expect(page.failed).toHaveBeenCalledTimes(1);
  });

  it('go on after one that failed, without a word about it', async () => {
    const page = chat();
    page.tap('✅'); await start(); page.tap('👍');
    await page.no(0);
    expect(page.sent).toEqual(['✅', '👍']);
    await page.ok(1, [his('👍')]);
    expect(page.row.reactions).toEqual([his('👍')]);
    expect(page.failed).not.toHaveBeenCalled();
  });
});
