import { describe, expect, it } from 'vitest';

import type { BoardBot, BoardSession } from './boardFeed';
import { deriveGlance } from './deriveGlance';
import type { EnvelopeRow } from './types';

function bot(handle: string, name: string, sentence: string | null = null): BoardBot {
  return { handle, name, sentence };
}

function session(
  session_id: string,
  lane_bot_handle: string,
  state: BoardSession['state'],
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

describe('deriveGlance', () => {
  it('orders dot columns as stuck -> go -> wait -> done, omits empty columns, and puts warm dots first', () => {
    const vm = deriveGlance({
      bots: [bot('pm', '产品经理', '在带 2.5')],
      sessions: [
        session('s_done_1', 'pm', 'done'),
        session('s_wait_normal', 'pm', 'wait'),
        session('s_wait_blocked', 'pm', 'wait', { blocked: true }),
        session('s_go_1', 'pm', 'go'),
        session('s_stuck_1', 'pm', 'stuck'),
      ],
      asks: [],
    });

    expect(vm.visible).toBe(true);
    expect(vm.lanes).toHaveLength(1);
    const lane = vm.lanes[0]!;
    expect(lane.columns.map((c) => c.phase)).toEqual(['stuck', 'go', 'wait', 'done']);
    expect(lane.columns[2]!.dots.map((d) => [d.sessionId, d.hold])).toEqual([
      ['s_wait_blocked', true],
      ['s_wait_normal', false],
    ]);

    // Empty columns are omitted so states with no Sessions leave no gap.
    const sparse = deriveGlance({
      bots: [bot('cso', '首席安全官', null)],
      sessions: [session('s_done', 'cso', 'done')],
      asks: [],
    });
    expect(sparse.lanes[0]!.columns.map((c) => c.phase)).toEqual(['done']);
    expect(sparse.lanes[0]!.sentence).toBeNull();
  });

  it('derives the warm session set strictly from session.blocked, never from the asks list', () => {
    const vm = deriveGlance({
      bots: [bot('pm', '产品经理')],
      sessions: [
        session('s_blocked_no_ask', 'pm', 'wait', { blocked: true }),
        session('s_unblocked_with_ask', 'pm', 'wait', { blocked: false }),
      ],
      asks: [
        ask('a1', 'pm', {
          session_id: 's_unblocked_with_ask',
          when: 'blocked',
          expects: 'reply',
        }),
      ],
    });

    expect([...vm.warmSessionIds]).toEqual(['s_blocked_no_ask']);
    const waitDots = vm.lanes[0]!.columns[0]!.dots;
    expect(waitDots.map((d) => [d.sessionId, d.hold])).toEqual([
      ['s_blocked_no_ask', true],
      ['s_unblocked_with_ask', false],
    ]);
  });

  it('picks the two most pressing asks per Bot (blocked -> today -> whenever, newest first) and computes all tail kinds', () => {
    const busy = deriveGlance({
      bots: [
        bot('pm', '产品经理', '2.4 已发布'),
        bot('cso', '首席安全官', '安全收尾'),
        bot('quiet_bot', '安静伙伴', '  '),
      ],
      sessions: [session('s1', 'pm', 'go')],
      asks: [
        // pm: 1 blocked, 2 today, 1 whenever, 1 read, 1 answered -> top 2 are blocked + newest today; tail = reply 2
        ask('pm_whenever', 'pm', { when: 'whenever', created_at: '2026-12-20T12:00:00Z' }),
        ask('pm_today_old', 'pm', { when: 'today', created_at: '2026-12-20T09:00:00Z' }),
        ask('pm_today_new', 'pm', { when: 'today', created_at: '2026-12-20T11:00:00Z' }),
        ask('pm_blocked', 'pm', { when: 'blocked', created_at: '2026-12-20T08:00:00Z' }),
        ask('pm_read', 'pm', { expects: 'read', created_at: '2026-12-20T12:30:00Z' }),
        ask('pm_ans', 'pm', { answered_at: '2026-12-20T11:30:00Z', created_at: '2026-12-20T07:00:00Z' }),
        // cso: 1 whenever + 2 read -> top 1 = whenever; tail = read 2
        ask('cso_w', 'cso', { when: 'whenever' }),
        ask('cso_r1', 'cso', { expects: 'read' }),
        ask('cso_r2', 'cso', { expects: 'read' }),
        // quiet_bot: 0 sessions, 1 answered only -> top 0; tail = answered 1
        ask('q_ans', 'quiet_bot', { answered_at: '2026-12-20T10:00:00Z' }),
      ],
    });

    expect(busy.allClear).toBe(false);
    expect(busy.openReplyCount).toBe(5);

    const [pm, cso, quietBot] = busy.lanes;
    expect(pm!.topAsks.map((a) => [a.kind, a.id])).toEqual([
      ['envelope', 'pm_blocked'],
      ['envelope', 'pm_today_new'],
    ]);
    expect(pm!.tail).toEqual({ kind: 'reply', count: 2 });

    expect(cso!.topAsks.map((a) => [a.kind, a.id])).toEqual([['envelope', 'cso_w']]);
    expect(cso!.tail).toEqual({ kind: 'read', count: 2 });

    // Quiet Bot with zero sessions still keeps its row and blank sentence becomes null.
    expect(quietBot!.columns).toEqual([]);
    expect(quietBot!.sentence).toBeNull();
    expect(quietBot!.topAsks).toEqual([]);
    expect(quietBot!.tail).toEqual({ kind: 'answered', count: 1 });
  });

  it('handles quiet day (allClear) and hides the summary when there are no Sessions and no asks', () => {
    const quietDay = deriveGlance({
      bots: [bot('pm', '产品经理', '都在跑'), bot('cso', '首席安全官', null)],
      sessions: [session('s1', 'pm', 'go'), session('s2', 'cso', 'done')],
      asks: [],
    });
    expect(quietDay.visible).toBe(true);
    expect(quietDay.allClear).toBe(true);
    expect(quietDay.lanes.every((l) => l.topAsks.length === 0 && l.tail === null)).toBe(true);

    const emptyDay = deriveGlance({
      bots: [bot('pm', '产品经理')],
      sessions: [],
      asks: [],
    });
    expect(emptyDay.visible).toBe(false);

    const noBots = deriveGlance({
      bots: [],
      sessions: [session('s1', 'pm', 'go')],
      asks: [],
    });
    expect(noBots.visible).toBe(false);

    // Unconfirmed asks feed (`asksReady: false`) never claims all-clear even with empty rows.
    const unconfirmed = deriveGlance({
      bots: [bot('pm', '产品经理')],
      sessions: [session('s1', 'pm', 'go')],
      asks: [],
      asksReady: false,
    });
    expect(unconfirmed.visible).toBe(true);
    expect(unconfirmed.allClear).toBe(false);

    // Sessions with no Bot lane (`lane_bot_handle: null`) are omitted for now.
    const orphanOnly = deriveGlance({
      bots: [bot('pm', '产品经理')],
      sessions: [
        { ...session('s_orphan', 'pm', 'go'), lane_bot_handle: null },
      ],
      asks: [],
    });
    expect(orphanOnly.visible).toBe(false);
    expect(orphanOnly.lanes[0]!.columns).toEqual([]);
  });
});
