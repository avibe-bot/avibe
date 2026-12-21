import { describe, expect, it } from 'vitest';

import {
  askCounts,
  askMessagePath,
  askTail,
  filterAsksByBot,
  formatAskAuthor,
  formatAskCount,
  groupAsks,
  listed,
  open,
  tail,
  tierOf,
  tierOfAsk,
  type EnvelopeRow,
} from './index';

function makeRow(overrides: Partial<EnvelopeRow> = {}): EnvelopeRow {
  return {
    message_id: 'msg_1',
    session_id: 'ses_1',
    session_title: 'Release signing',
    lane_bot_handle: 'pm',
    bot_handle: null,
    dispatched_by_session_id: null,
    dispatched_by_title: null,
    subject: 'Move the signing password to Protected',
    expects: 'reply',
    when: 'whenever',
    created_at: '2026-12-20T10:00:00Z',
    answered_at: null,
    buttons: [],
    chosen: null,
    ...overrides,
  };
}

describe('tierOfAsk', () => {
  it('classifies every envelope rule cleanly', () => {
    expect(tierOfAsk(makeRow({ when: 'blocked', expects: 'reply', answered_at: null }))).toBe('blocked');
    expect(tierOfAsk(makeRow({ when: 'today', expects: 'reply', answered_at: null }))).toBe('today');
    expect(tierOfAsk(makeRow({ when: 'whenever', expects: 'reply', answered_at: null }))).toBe('whenever');
    expect(tierOfAsk(makeRow({ when: 'whenever', expects: 'read', answered_at: null }))).toBe('read');
    // expects=read stays in 看一眼 even if when=blocked or when=today
    expect(tierOfAsk(makeRow({ when: 'blocked', expects: 'read', answered_at: null }))).toBe('read');
    expect(tierOfAsk(makeRow({ when: 'today', expects: 'read', answered_at: null }))).toBe('read');
    // answered_at wins over every other field
    expect(tierOfAsk(makeRow({ when: 'blocked', expects: 'reply', answered_at: '2026-12-20T11:00:00Z' }))).toBe('answered');
    expect(tierOfAsk(makeRow({ when: 'whenever', expects: 'read', answered_at: '2026-12-20T11:00:00Z' }))).toBe('answered');
  });
});

describe('groupAsks', () => {
  it('groups into the five tiers in order, omits empty tiers, and sorts newest-first inside each group', () => {
    const rows: EnvelopeRow[] = [
      makeRow({ message_id: 'w_old', when: 'whenever', created_at: '2026-12-19T08:00:00Z' }),
      makeRow({ message_id: 'ans_old', when: 'today', created_at: '2026-12-19T09:00:00Z', answered_at: '2026-12-20T01:00:00Z' }),
      makeRow({ message_id: 'r_old', expects: 'read', created_at: '2026-12-20T05:00:00Z' }),
      makeRow({ message_id: 'b_old', when: 'blocked', created_at: '2026-12-20T06:00:00Z' }),
      makeRow({ message_id: 't_new', when: 'today', created_at: '2026-12-20T10:00:00Z' }),
      makeRow({ message_id: 'b_new', when: 'blocked', created_at: '2026-12-20T09:00:00Z' }),
      makeRow({ message_id: 'w_new', when: 'whenever', created_at: '2026-12-20T11:00:00Z' }),
      makeRow({ message_id: 'r_new', expects: 'read', created_at: '2026-12-20T12:00:00Z' }),
      makeRow({ message_id: 'ans_new', when: 'blocked', created_at: '2026-12-20T07:00:00Z', answered_at: '2026-12-20T08:00:00Z' }),
    ];

    const groups = groupAsks(rows, Date.parse('2026-12-20T12:30:00Z'));
    expect(groups.map((g) => g.tier)).toEqual(['blocked', 'today', 'whenever', 'read', 'answered']);
    expect(groups[0]!.rows.map((r) => r.message_id)).toEqual(['b_new', 'b_old']);
    expect(groups[1]!.rows.map((r) => r.message_id)).toEqual(['t_new']);
    expect(groups[2]!.rows.map((r) => r.message_id)).toEqual(['w_new', 'w_old']);
    expect(groups[3]!.rows.map((r) => r.message_id)).toEqual(['r_new', 'r_old']);
    expect(groups[4]!.rows.map((r) => r.message_id)).toEqual(['ans_new', 'ans_old']);
  });

  it('omits empty groups and returns an empty array for no rows', () => {
    expect(groupAsks([])).toEqual([]);
    const onlyRead = groupAsks([makeRow({ message_id: 'r1', expects: 'read' })]);
    expect(onlyRead.map((g) => g.tier)).toEqual(['read']);
  });

  it('holds a recently tapped row in its original tier while heldTiers names it', () => {
    const row = makeRow({
      message_id: 'm1',
      when: 'today',
      answered_at: '2026-12-20T12:00:00Z',
      chosen: 'Do it',
    });
    const held = groupAsks([row], undefined, new Map([['m1', 'today']]));
    expect(held.map((g) => g.tier)).toEqual(['today']);

    const released = groupAsks([row]);
    expect(released.map((g) => g.tier)).toEqual(['answered']);
  });
});

describe('askCounts and askTail', () => {
  it('counts only unanswered reply rows in reply, separating read and answered', () => {
    const rows = [
      makeRow({ message_id: 'b1', when: 'blocked' }),
      makeRow({ message_id: 't1', when: 'today' }),
      makeRow({ message_id: 'w1', when: 'whenever' }),
      makeRow({ message_id: 'w2', when: 'whenever' }),
      makeRow({ message_id: 'r1', expects: 'read' }),
      makeRow({ message_id: 'a1', when: 'blocked', answered_at: '2026-12-20T11:00:00Z' }),
    ];
    const counts = askCounts(rows);
    expect(counts).toEqual({
      reply: 4,
      blocked: 1,
      today: 1,
      whenever: 2,
      read: 1,
      answered: 1,
      total: 6,
      truncated: false,
    });
    expect(askTail(counts)).toEqual({ kind: 'reply', count: 4, truncated: false });
  });

  it('picks the summary tail fallback order: reply -> read -> answered -> null', () => {
    expect(askTail([])).toBeNull();
    expect(
      askTail([
        makeRow({ message_id: 'r1', expects: 'read' }),
        makeRow({ message_id: 'r2', expects: 'read' }),
        makeRow({ message_id: 'a1', answered_at: '2026-12-20T11:00:00Z' }),
      ]),
    ).toEqual({ kind: 'read', count: 2, truncated: false });
    expect(
      askTail([
        makeRow({ message_id: 'a1', answered_at: '2026-12-20T11:00:00Z' }),
      ]),
    ).toEqual({ kind: 'answered', count: 1, truncated: false });
  });

  it('subtracts already-shown reply lines in tail(rows, shown) and falls back to read/answered when none remain', () => {
    const rows = [
      makeRow({ message_id: 'b1', when: 'blocked' }),
      makeRow({ message_id: 't1', when: 'today' }),
      makeRow({ message_id: 'w1', when: 'whenever' }),
      makeRow({ message_id: 'r1', expects: 'read' }),
      makeRow({ message_id: 'a1', answered_at: '2026-12-20T11:00:00Z' }),
    ];
    expect(tail(rows, 2)).toEqual({ kind: 'reply', count: 1, truncated: false });
    expect(tail(rows, 3)).toEqual({ kind: 'read', count: 1, truncated: false });
    expect(open(rows).map((r) => r.message_id)).toEqual(['b1', 't1', 'w1']);
    expect(tierOf(rows[0]!)).toBe('blocked');
    expect(listed(rows).map((r) => r.message_id)).toEqual(['b1', 't1', 'w1', 'r1', 'a1']);
  });

  it('threads truncated through askCounts, askTail, and formatAskCount without inventing a tail for zero counts', () => {
    const replyRows = [
      makeRow({ message_id: 'b1', when: 'blocked' }),
      makeRow({ message_id: 't1', when: 'today' }),
      makeRow({ message_id: 'w1', when: 'whenever' }),
    ];
    const counts = askCounts(replyRows, true);
    expect(counts.truncated).toBe(true);
    expect(askTail(counts, 2)).toEqual({ kind: 'reply', count: 1, truncated: true });
    expect(askTail(replyRows, 2, true)).toEqual({ kind: 'reply', count: 1, truncated: true });
    expect(askTail(replyRows, 3, true)).toBeNull();

    const readCounts = askCounts([makeRow({ message_id: 'r1', expects: 'read' })], true);
    expect(askTail(readCounts)).toEqual({ kind: 'read', count: 1, truncated: true });

    const answeredCounts = askCounts(
      [makeRow({ message_id: 'a1', answered_at: '2026-12-20T11:00:00Z' })],
      true,
    );
    expect(askTail(answeredCounts)).toEqual({ kind: 'answered', count: 1, truncated: true });

    expect(askTail([], 0, true)).toBeNull();
    expect(formatAskCount(12, false)).toBe('12');
    expect(formatAskCount(12, true)).toBe('12+');
  });
});

describe('filterAsksByBot, askMessagePath, and formatAskAuthor', () => {
  it('filters rows by Bot handle, scopes null to no-Bot lane rows, and keeps undefined unscoped', () => {
    const rows = [
      makeRow({ message_id: '1', lane_bot_handle: 'pm', bot_handle: 'pm' }),
      makeRow({ message_id: '2', lane_bot_handle: 'pm', bot_handle: null }),
      makeRow({ message_id: '3', lane_bot_handle: null, bot_handle: 'main' }),
      makeRow({ message_id: '4', lane_bot_handle: 'main', bot_handle: null }),
      makeRow({ message_id: '5', lane_bot_handle: null, bot_handle: null, session_title: 'CDN purge' }),
    ];
    expect(filterAsksByBot(rows, 'pm').map((r) => r.message_id)).toEqual(['1', '2']);
    expect(filterAsksByBot(rows, 'main').map((r) => r.message_id)).toEqual(['3', '4']);
    expect(filterAsksByBot(rows, null).map((r) => r.message_id)).toEqual(['5']);
    expect(filterAsksByBot(rows, undefined).map((r) => r.message_id)).toEqual(['1', '2', '3', '4', '5']);
    expect(listed(rows, null).map((r) => r.message_id)).toEqual(['5']);
  });

  it('builds the chat deep-link path with ?msg=<message_id>', () => {
    expect(askMessagePath({ session_id: 'ses/1', message_id: 'msg 2' })).toBe('/chat/ses%2F1?msg=msg%202');
  });

  it('formats who raised the ask for single-Bot, 其他会话 (null lane), and all-Bots scopes', () => {
    const botOwn = makeRow({ lane_bot_handle: 'pm', bot_handle: 'pm', session_title: 'Product' });
    const dispatched = makeRow({ lane_bot_handle: 'pm', bot_handle: null, session_title: 'Release signing' });
    const otherLane = makeRow({ lane_bot_handle: null, bot_handle: null, session_title: 'CDN purge' });
    const names = (handle: string | null) => (handle === 'pm' ? '产品伙伴' : handle);

    expect(formatAskAuthor(botOwn, { scopedBotHandle: 'pm', botNameFor: names })).toBeNull();
    expect(formatAskAuthor(dispatched, { scopedBotHandle: 'pm', botNameFor: names })).toBe('Release signing');
    expect(formatAskAuthor(otherLane, { scopedBotHandle: null, botNameFor: names })).toBe('CDN purge');
    expect(formatAskAuthor(botOwn, { botNameFor: names })).toBe('产品伙伴');
    expect(formatAskAuthor(dispatched, { botNameFor: names })).toBe('产品伙伴 › Release signing');
    expect(formatAskAuthor(otherLane, { botNameFor: names })).toBe('CDN purge');
  });
});
