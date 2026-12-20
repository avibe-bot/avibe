import { describe, expect, it } from 'vitest';

import type { BoardBot, BoardPhase, BoardSession } from './boardFeed';
import { DEFAULT_QUIET_FOLD, deriveBoard, firstNonEmptyPhase } from './deriveBoard';
import type { EnvelopeRow } from './types';

function bot(handle: string, name: string, sentence: string | null = null): BoardBot {
  return { handle, name, sentence };
}

function session(
  session_id: string,
  lane_bot_handle: string | null,
  state: BoardPhase,
  overrides: Partial<BoardSession> = {},
): BoardSession {
  return {
    session_id,
    title: session_id,
    lane_bot_handle,
    dispatched_by_title: null,
    state,
    state_source: 'system',
    state_at: '2026-12-20T10:00:00Z',
    line: null,
    waits_on: null,
    blocked: false,
    ...overrides,
  };
}

function ask(
  message_id: string,
  lane_bot_handle: string,
  overrides: Partial<EnvelopeRow> = {},
): EnvelopeRow {
  return {
    message_id,
    session_id: `ses_${message_id}`,
    session_title: null,
    lane_bot_handle,
    bot_handle: lane_bot_handle,
    dispatched_by_session_id: null,
    dispatched_by_title: null,
    subject: `Subject ${message_id}`,
    expects: 'reply',
    when: 'whenever',
    created_at: '2026-12-20T10:00:00Z',
    answered_at: null,
    buttons: [],
    chosen: null,
    ...overrides,
  };
}

describe('deriveBoard', () => {
  it('groups Sessions into the four columns and computes per-column and total counts', () => {
    const vm = deriveBoard({
      bots: [bot('pm', '产品经理', '2.4 已发布'), bot('cso', '首席安全官', null)],
      sessions: [
        session('s_stuck', 'cso', 'stuck', { line: '演练被拦下', waits_on: '门禁规则' }),
        session('s_go_1', 'pm', 'go', { line: '索引重建到一半' }),
        session('s_go_2', 'cso', 'go', { line: '核对后续合入' }),
        session('s_wait_1', 'pm', 'wait', { waits_on: '审读和 CI' }),
        session('s_done_1', 'pm', 'done', { line: '已合入' }),
        // Sessions with no Bot lane (null or unknown handle) are omitted until #5903 is decided.
        session('s_orphan', 'unknown_bot', 'stuck'),
        session('s_null_lane', null, 'go'),
      ],
      asks: [],
    });

    expect(vm.visible).toBe(true);
    expect(vm.botCount).toBe(2);
    expect(vm.totalSessions).toBe(5);
    expect(vm.counts).toEqual({ stuck: 1, go: 2, wait: 1, done: 1 });
    expect(vm.firstNonEmptyPhase).toBe('stuck');
    expect(vm.lanes.map((l) => l.bot)).toEqual(['pm', 'cso']);
    expect(vm.lanes[1]!.sentence).toBeNull();
    expect(vm.lanes[1]!.columns.stuck.sessions[0]).toMatchObject({
      id: 's_stuck',
      line: '演练被拦下',
      waitsOn: '门禁规则',
      hold: false,
      hasAsk: false,
    });
  });

  it('orders stopped (blocked) first, then open-ask, then plain Sessions inside each column', () => {
    const vm = deriveBoard({
      bots: [bot('pm', '产品经理', '在带 2.5')],
      sessions: [
        session('w_plain_1', 'pm', 'wait'),
        session('w_ask', 'pm', 'wait', { asks_open: 1 }),
        session('w_plain_2', 'pm', 'wait'),
        session('w_blocked', 'pm', 'wait', { blocked: true, asks_open: 1 }),
        session('w_read_only', 'pm', 'wait', { asks_open: 0 }),
        session('w_answered', 'pm', 'wait', { asks_open: 0 }),
        // A running Session with an open ask stays in `go`, sits ahead of plain `go` Sessions,
        // keeps the working dot (`hold: false`), and shows 「找你」 (`hasAsk: true`).
        session('g_plain', 'pm', 'go'),
        session('g_with_ask', 'pm', 'go', { blocked: false, asks_open: 1 }),
      ],
      asks: [
        ask('a_open', 'pm', { session_id: 'w_ask', expects: 'reply', when: 'today' }),
        ask('a_read', 'pm', { session_id: 'w_read_only', expects: 'read', when: 'whenever' }),
        ask('a_ans', 'pm', {
          session_id: 'w_answered',
          expects: 'reply',
          when: 'today',
          answered_at: '2026-12-20T11:00:00Z',
        }),
        // Even if an ask has when='blocked', warm dot (`hold`) comes strictly from session.blocked.
        ask('a_unblocked_session', 'pm', {
          session_id: 'w_plain_2',
          expects: 'reply',
          when: 'blocked',
        }),
      ],
    });

    const waitCards = vm.lanes[0]!.columns.wait.sessions;
    expect(waitCards.map((c) => [c.id, c.hold, c.hasAsk])).toEqual([
      ['w_blocked', true, true],
      ['w_ask', false, true],
      ['w_plain_2', false, true],
      ['w_plain_1', false, false],
      ['w_read_only', false, false],
      ['w_answered', false, false],
    ]);

    const goCards = vm.lanes[0]!.columns.go.sessions;
    expect(goCards.map((c) => [c.id, c.hold, c.hasAsk])).toEqual([
      ['g_with_ask', false, true],
      ['g_plain', false, false],
    ]);

    // Lane head askCount counts only open asks wanting a reply (a_open + a_unblocked_session = 2).
    expect(vm.lanes[0]!.askCount).toBe(2);
  });

  it('derives 「找你」 from session.asks_open (> 0) on full and dense cards while keeping warm dot on blocked alone', () => {
    const vm = deriveBoard({
      bots: [bot('pm', '产品经理')],
      sessions: [
        session('s_stuck_ask', 'pm', 'stuck', { blocked: false, asks_open: 1 }),
        session('s_go_ask', 'pm', 'go', { blocked: false, asks_open: 2 }),
        session('s_wait_ask', 'pm', 'wait', { blocked: false, asks_open: 1 }),
        session('s_done_ask', 'pm', 'done', { blocked: false, asks_open: 1 }),
        session('s_done_zero', 'pm', 'done', { blocked: false, asks_open: 0 }),
        session('s_done_absent', 'pm', 'done'),
      ],
      asks: [
        // Answered ask does NOT trigger 「找你」 when asks_open is 0.
        ask('a_done_ans', 'pm', {
          session_id: 's_done_zero',
          expects: 'reply',
          when: 'today',
          answered_at: '2026-12-20T11:30:00Z',
        }),
      ],
    });

    const lane = vm.lanes[0]!;
    expect(lane.columns.stuck.sessions[0]).toMatchObject({ id: 's_stuck_ask', hold: false, hasAsk: true });
    expect(lane.columns.go.sessions[0]).toMatchObject({ id: 's_go_ask', hold: false, hasAsk: true });
    expect(lane.columns.wait.sessions[0]).toMatchObject({ id: 's_wait_ask', hold: false, hasAsk: true });
    expect(lane.columns.done.sessions.map((c) => [c.id, c.hold, c.hasAsk])).toEqual([
      ['s_done_ask', false, true],
      ['s_done_zero', false, false],
      ['s_done_absent', false, false],
    ]);
  });

  it('folds quiet columns (wait, done) at 5 per lane on desktop while keeping active columns unfolded and full lists for phone', () => {
    const sessions: BoardSession[] = [
      ...Array.from({ length: 7 }, (_, i) => session(`g_${i}`, 'pm', 'go')),
      ...Array.from({ length: 8 }, (_, i) =>
        session(`w_${i}`, 'pm', 'wait', { blocked: i === 6 }),
      ),
      ...Array.from({ length: 5 }, (_, i) => session(`d_${i}`, 'pm', 'done')),
      ...Array.from({ length: 6 }, (_, i) => session(`d_cso_${i}`, 'cso', 'done')),
    ];

    const vm = deriveBoard({
      bots: [bot('pm', '产品经理'), bot('cso', '首席安全官')],
      sessions,
      asks: [],
    });

    expect(DEFAULT_QUIET_FOLD).toBe(5);
    const pm = vm.lanes[0]!;
    expect(pm.columns.go.quiet).toBe(false);
    expect(pm.columns.go.shown).toHaveLength(7);
    expect(pm.columns.go.overflowCount).toBe(0);

    expect(pm.columns.wait.quiet).toBe(true);
    expect(pm.columns.wait.sessions).toHaveLength(8);
    expect(pm.columns.wait.shown).toHaveLength(5);
    expect(pm.columns.wait.overflowCount).toBe(3);
    // The blocked session (w_6) was promoted to index 0 so it is always visible above the 5-card fold.
    expect(pm.columns.wait.shown[0]!.id).toBe('w_6');
    expect(pm.columns.wait.shown[0]!.hold).toBe(true);

    // Exactly 5 cards does not overflow.
    expect(pm.columns.done.shown).toHaveLength(5);
    expect(pm.columns.done.overflowCount).toBe(0);

    // 6 cards overflows by 1.
    const cso = vm.lanes[1]!;
    expect(cso.columns.done.shown).toHaveLength(5);
    expect(cso.columns.done.overflowCount).toBe(1);
  });

  it('selects the first non-empty column for phone landing and falls back to stuck when all columns are empty', () => {
    expect(firstNonEmptyPhase({ stuck: 1, go: 5, wait: 3, done: 2 })).toBe('stuck');
    expect(firstNonEmptyPhase({ stuck: 0, go: 3, wait: 5, done: 2 })).toBe('go');
    expect(firstNonEmptyPhase({ stuck: 0, go: 0, wait: 2, done: 4 })).toBe('wait');
    expect(firstNonEmptyPhase({ stuck: 0, go: 0, wait: 0, done: 1 })).toBe('done');
    expect(firstNonEmptyPhase({ stuck: 0, go: 0, wait: 0, done: 0 })).toBe('stuck');
  });

  it('preserves null self-description fields cleanly so non-Vibey cards render title alone', () => {
    const vm = deriveBoard({
      bots: [bot('pm', '产品经理', '  ')],
      sessions: [
        session('s_codex', 'pm', 'go', {
          title: 'Codex session',
          line: '   ',
          waits_on: null,
          dispatched_by_title: null,
        }),
      ],
      asks: [],
    });

    expect(vm.lanes[0]!.sentence).toBeNull();
    expect(vm.lanes[0]!.columns.go.sessions[0]).toMatchObject({
      id: 's_codex',
      title: 'Codex session',
      line: null,
      waitsOn: null,
      parent: null,
    });
  });
});
