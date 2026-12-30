// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest';
import { renderHook } from '@testing-library/react';

import type { WorkbenchMessage } from '../context/ApiContext';
import { seenChats, useSeenChat } from './seenChats';

const at = (second: number) => `2026-12-27T08:00:${String(second).padStart(2, '0')}.000000Z`;
const his = (second: number, over: Partial<WorkbenchMessage> = {}) => (
  { id: 'his', session_id: 'chat', author: 'user', type: 'user', source: 'user', created_at: at(0), seen_at: at(second), content: {}, metadata: {}, ...over } as WorkbenchMessage
);
const its = (second: number, type = 'result') => (
  { id: `its${second}`, session_id: 'chat', author: 'agent', type, source: 'agent', created_at: at(second), content: {}, metadata: {} } as WorkbenchMessage
);
const stands = (chat = 'chat') => renderHook(() => useSeenChat(chat)).result.current;
const emoji = { reactions: [{ emoji: '👍', by: 'agent' as const }], reactions_count: 1 };
const back = { reactions: [], reactions_count: 2 };

describe('the chats whose eyes stand', () => {
  afterEach(() => {
    seenChats.clear();
    vi.useRealTimers();
  });

  it.each<[string, WorkbenchMessage[], boolean]>([
    ['read', [his(1)], true],
    ['sent, and the instance has not said that it has it', [his(1, { seen_at: undefined })], false],
    ['waits', [his(1, { seen_waits: true })], true],
    ['waits, while the partner says something else', [his(1, { seen_waits: true }), its(2)], true],
    ['waits, and those words came before the event about it', [its(2), his(1, { seen_waits: true })], true],
    ['waited, was read, and is answered', [his(1, { seen_waits: true }), its(2), his(3, { seen_read: true }), its(4)], false],
    ['was read and answered, and an older copy comes late', [his(3), its(4), his(1, { seen_waits: true })], false],
    ['waited until the Turn was over that it had been put into', [his(1, { seen_waits: true }), its(2), his(1, { seen_waits: true, seen_over: true })], false],
    ['waits, given an emoji', [his(1, { seen_waits: true, ...emoji })], false],
    ['answered', [his(1), its(2)], false],
    ['answered to an older message, while this one was on its way', [its(1), his(2)], true],
    ['a notice about the Turn', [his(1), its(2, 'notify')], true],
    ['its Turn over', [his(1), his(1, { seen_over: true })], false],
    ['over, and an older copy after it', [his(1, { seen_over: true }), his(1)], false],
    ['put back by a Stop and read anew', [his(1, { seen_over: true }), his(3)], true],
    ['read anew, and the end of the Turn before comes late', [his(3), his(1, { seen_over: true })], true],
    ['read anew, and an older copy comes late', [his(3), his(1), its(2)], true],
    ['read anew, and an emoji on the message before comes late', [his(3), his(1, { id: 'before', ...emoji })], true],
    ['read anew, and then given an emoji for the time before', [his(3), his(1, emoji)], false],
    ['at work on it, with what it thinks and does shown', [his(1), its(2, 'assistant'), its(3, 'tool_call')], true],
    ['given an emoji', [his(1), his(1, emoji)], false],
    ['given an emoji, and an older copy comes late', [his(1), his(1, emoji), his(1)], false],
    ['given an emoji, and a copy of the message before comes late', [his(1, { id: 'before' }), his(2), his(2, emoji), his(1, { id: 'before' })], false],
    ['given an emoji that was taken back', [his(1), his(1, emoji), his(1, back)], true],
    ['answered, and an emoji taken back after that', [his(1), its(2), his(1, emoji), his(1, back)], false],
  ])('%s', (_, events, standing) => {
    for (const event of events) seenChats.hear(event);
    expect(stands()).toBe(standing);
    expect(stands('another')).toBe(false);
  });

  it('takes the whole map of a read, but not over what an event said after it was asked for', () => {
    vi.useFakeTimers({ now: 10_000 });
    seenChats.read({ chat: at(1), other: at(1) }, 10_000);
    expect([stands(), stands('other')]).toEqual([true, true]);
    vi.setSystemTime(12_000);
    seenChats.hear(its(2));
    seenChats.read({ chat: at(1) }, 11_000); // Asked for before the answer came.
    expect([stands(), stands('other')]).toEqual([false, false]);
    seenChats.read({ chat: at(5) }, 13_000);
    expect(stands()).toBe(true);
    seenChats.read(undefined, 14_000); // An instance that does not tell.
    expect(stands()).toBe(true);
    // Two reads that overtake each other: the one asked for later counts, whichever comes first.
    const late = { chat: at(5) };
    seenChats.read({}, 16_000);
    seenChats.read(late, 15_000);
    expect(stands()).toBe(false);
    seenChats.read(late, 17_000); // And from the cache it is no newer.
    expect(stands()).toBe(false);
  });

  it('knows from a read which of them wait', () => {
    seenChats.read({ chat: at(1), other: at(1) }, 10_000, undefined, ['chat']);
    seenChats.hear(its(2));
    seenChats.hear({ ...its(2), session_id: 'other' });
    expect([stands(), stands('other')]).toEqual([true, false]);
  });

  it('believes the open chat, and shows a message that waits where nobody works for an hour', () => {
    vi.useFakeTimers({ now: Date.parse(at(0)) + 61 * 60_000 });
    seenChats.shown('chat', at(0), true, false);
    seenChats.shown('other', at(0), true, true);
    expect([stands(), stands('other')]).toEqual([false, true]);
    seenChats.shown('chat', at(50), true, false);
    expect(stands()).toBe(false);
    vi.setSystemTime(Date.parse(at(0)) + 60 * 60_000);
    seenChats.shown('chat', at(50), true, false);
    expect(stands()).toBe(true);
    seenChats.shown('chat', null, false, false);
    expect(stands()).toBe(false);
    // Taken in, and no Turn is at it: a crash took it along.
    seenChats.shown('chat', at(50), false, true);
    expect(stands()).toBe(true);
    seenChats.shown('chat', at(50), false, false);
    expect(stands()).toBe(false);
  });

  it('lets no read bring back what is over, and counts an answer that is handed out twice once', () => {
    vi.useFakeTimers({ now: 10_000 });
    const shared = { chat: at(1) };
    seenChats.read(shared, 10_000);
    seenChats.hear(its(2)); // In the same millisecond.
    seenChats.read({ chat: at(1) }, 10_000);
    seenChats.read({ chat: at(1) }, 11_000);
    expect(stands()).toBe(false);
    vi.setSystemTime(12_000);
    seenChats.hear(his(3));
    seenChats.read(shared, 13_000);
    expect(stands()).toBe(true);
    seenChats.read({}, 13_000);
    expect(stands()).toBe(false);
  });
});
