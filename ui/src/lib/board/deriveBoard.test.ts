import { describe, expect, it } from 'vitest';

import { BOARD_PHASES, OTHER_SESSIONS_LANE_KEY, type BoardBot, type BoardPhase, type BoardSession } from './boardFeed';
import {
  DEFAULT_BOARD_FOLD,
  DEFAULT_QUIET_FOLD,
  deriveBoard,
  firstNonEmptyPhase,
  foldBoardColumn,
  orderColumnCards,
  sessionDisplayTitle,
  type BoardCard,
} from './deriveBoard';
import { deriveGlance } from './deriveGlance';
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
  lane_bot_handle: string | null,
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
        // Sessions with a null lane form the last lane (其他会话); unknown non-null handles are omitted.
        session('s_orphan', 'unknown_bot', 'stuck'),
        session('s_null_lane', null, 'go'),
      ],
      asks: [],
      otherName: '其他会话',
    });

    expect(vm.visible).toBe(true);
    // Title count counts Bots only, while totalSessions includes 其他会话.
    expect(vm.botCount).toBe(2);
    expect(vm.totalSessions).toBe(6);
    expect(vm.counts).toEqual({ stuck: 1, go: 3, wait: 1, done: 1 });
    expect(vm.firstNonEmptyPhase).toBe('stuck');
    expect(vm.lanes.map((l) => l.bot)).toEqual(['pm', 'cso', null]);
    expect(vm.lanes[2]).toMatchObject({
      bot: null,
      key: OTHER_SESSIONS_LANE_KEY,
      name: '其他会话',
      sentence: null,
      avatar: null,
      askCount: 0,
    });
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

  it('folds every column (stuck, go, wait, done) at 5 per lane while preserving full session lists and counts', () => {
    const sessions: BoardSession[] = [
      ...Array.from({ length: 6 }, (_, i) => session(`st_${i}`, 'pm', 'stuck')),
      ...Array.from({ length: 9 }, (_, i) => session(`g_${i}`, 'pm', 'go')),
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

    expect(DEFAULT_BOARD_FOLD).toBe(5);
    expect(DEFAULT_QUIET_FOLD).toBe(5);
    const pm = vm.lanes[0]!;

    // Active columns (`stuck`, `go`) fold at 5 just like quiet columns (`wait`, `done`).
    expect(pm.columns.stuck.quiet).toBe(false);
    expect(pm.columns.stuck.sessions).toHaveLength(6);
    expect(pm.columns.stuck.shown).toHaveLength(5);
    expect(pm.columns.stuck.overflowCount).toBe(1);

    expect(pm.columns.go.quiet).toBe(false);
    expect(pm.columns.go.sessions).toHaveLength(9);
    expect(pm.columns.go.shown).toHaveLength(5);
    expect(pm.columns.go.overflowCount).toBe(4);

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

    // Column head counts and totalSessions still count ALL cards (folded ones included).
    expect(vm.counts).toEqual({ stuck: 6, go: 9, wait: 8, done: 11 });
    expect(vm.totalSessions).toBe(34);
  });

  it('never hides a stopped (blocked) or unanswered-ask card behind the fold, even when more than 5 exist', () => {
    // Pure function check across every phase: 8 stopped cards + 3 plain cards -> shows all 8 stopped, hides only the 3 plain.
    for (const phase of BOARD_PHASES) {
      const eightStoppedPlusPlain = [
        ...Array.from({ length: 8 }, (_, i) => ({
          id: `${phase}_stop_${i}`,
          title: `Stopped ${i}`,
          phase,
          line: null,
          waitsOn: null,
          stateAt: '2026-12-20T10:00:00Z',
          parent: null,
          hold: true,
          hasAsk: true,
        })),
        ...Array.from({ length: 3 }, (_, i) => ({
          id: `${phase}_plain_${i}`,
          title: `Plain ${i}`,
          phase,
          line: null,
          waitsOn: null,
          stateAt: '2026-12-20T09:00:00Z',
          parent: null,
          hold: false,
          hasAsk: false,
        })),
      ];
      const folded = foldBoardColumn(eightStoppedPlusPlain, phase, 5);
      expect(folded.shown.map((c) => c.id)).toEqual(
        Array.from({ length: 8 }, (_, i) => `${phase}_stop_${i}`),
      );
      expect(folded.overflowCount).toBe(3);

      // Pure 8 stopped cards with zero plain cards -> zero overflow.
      const onlyEightStopped = eightStoppedPlusPlain.slice(0, 8);
      const foldedOnlyStopped = foldBoardColumn(onlyEightStopped, phase, 5);
      expect(foldedOnlyStopped.shown).toHaveLength(8);
      expect(foldedOnlyStopped.overflowCount).toBe(0);

      // 4 stopped + 3 unanswered-ask + 2 plain -> all 7 stopped/ask cards stay shown, 2 plain hidden.
      const mixed = [
        ...Array.from({ length: 4 }, (_, i) => ({
          id: `${phase}_h_${i}`,
          title: `Hold ${i}`,
          phase,
          line: null,
          waitsOn: null,
          stateAt: '2026-12-20T10:00:00Z',
          parent: null,
          hold: true,
          hasAsk: true,
        })),
        ...Array.from({ length: 3 }, (_, i) => ({
          id: `${phase}_a_${i}`,
          title: `Ask ${i}`,
          phase,
          line: null,
          waitsOn: null,
          stateAt: '2026-12-20T09:30:00Z',
          parent: null,
          hold: false,
          hasAsk: true,
        })),
        ...Array.from({ length: 2 }, (_, i) => ({
          id: `${phase}_p_${i}`,
          title: `Plain ${i}`,
          phase,
          line: null,
          waitsOn: null,
          stateAt: '2026-12-20T09:00:00Z',
          parent: null,
          hold: false,
          hasAsk: false,
        })),
      ];
      const foldedMixed = foldBoardColumn(mixed, phase, 5);
      expect(foldedMixed.shown).toHaveLength(7);
      expect(foldedMixed.shown.every((c) => c.hold || c.hasAsk)).toBe(true);
      expect(foldedMixed.overflowCount).toBe(2);
    }

    // End-to-end through deriveBoard + deriveGlance: 8 stopped + 2 plain in `wait`, 6 with asks + 3 plain in `go`.
    const sessions: BoardSession[] = [
      ...Array.from({ length: 2 }, (_, i) => session(`w_plain_${i}`, 'pm', 'wait')),
      ...Array.from({ length: 8 }, (_, i) => session(`w_stop_${i}`, 'pm', 'wait', { blocked: true })),
      ...Array.from({ length: 3 }, (_, i) => session(`g_plain_${i}`, 'pm', 'go')),
      ...Array.from({ length: 6 }, (_, i) => session(`g_ask_${i}`, 'pm', 'go', { asks_open: 1 })),
    ];
    const board = deriveBoard({ bots: [bot('pm', '产品经理')], sessions, asks: [] });
    const glance = deriveGlance({ bots: [bot('pm', '产品经理')], sessions, asks: [] });

    // All 8 stopped cards in `wait` stay shown; only 2 plain cards fold behind 「还有 2」.
    expect(board.lanes[0]!.columns.wait.shown).toHaveLength(8);
    expect(board.lanes[0]!.columns.wait.shown.every((c) => c.hold)).toBe(true);
    expect(board.lanes[0]!.columns.wait.overflowCount).toBe(2);

    // All 6 ask cards in `go` stay shown; only 3 plain cards fold behind 「还有 3」.
    expect(board.lanes[0]!.columns.go.shown).toHaveLength(6);
    expect(board.lanes[0]!.columns.go.shown.every((c) => c.hasAsk)).toBe(true);
    expect(board.lanes[0]!.columns.go.overflowCount).toBe(3);

    // Board counts and summary dots still reflect ALL 19 sessions.
    expect(board.counts).toEqual({ stuck: 0, go: 9, wait: 10, done: 0 });
    expect(board.totalSessions).toBe(19);
    const goDots = glance.lanes[0]!.columns.find((c) => c.phase === 'go')!.dots;
    const waitDots = glance.lanes[0]!.columns.find((c) => c.phase === 'wait')!.dots;
    expect(goDots).toHaveLength(9);
    expect(waitDots).toHaveLength(10);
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

  it('omits the 其他会话 lane when idle and shows it for null-lane-only feeds (with or without Bots)', () => {
    const idleOther = deriveBoard({
      bots: [bot('pm', '产品经理')],
      sessions: [session('s_pm', 'pm', 'go')],
      asks: [],
    });
    expect(idleOther.lanes.map((l) => l.bot)).toEqual(['pm']);

    // Null-lane sessions only with zero Bots configured still makes the board visible.
    const nullSessionsOnly = deriveBoard({
      bots: [],
      sessions: [
        session('s_fail', null, 'stuck', { title: 'Failed project run' }),
        session('s_done', null, 'done', { title: 'Quick script' }),
      ],
      asks: [],
      otherName: '其他会话',
    });
    expect(nullSessionsOnly.visible).toBe(true);
    expect(nullSessionsOnly.botCount).toBe(0);
    expect(nullSessionsOnly.totalSessions).toBe(2);
    expect(nullSessionsOnly.counts).toEqual({ stuck: 1, go: 0, wait: 0, done: 1 });
    expect(nullSessionsOnly.firstNonEmptyPhase).toBe('stuck');
    expect(nullSessionsOnly.lanes).toHaveLength(1);
    expect(nullSessionsOnly.lanes[0]!.key).toBe(OTHER_SESSIONS_LANE_KEY);

    // Null-lane ask only (zero sessions today) still draws the lane so the ask is reachable.
    const nullAskOnly = deriveBoard({
      bots: [],
      sessions: [],
      asks: [ask('a_null', null, { session_id: 's_cli', session_title: 'CLI run', when: 'today' })],
      otherName: '其他会话',
    });
    expect(nullAskOnly.visible).toBe(true);
    expect(nullAskOnly.botCount).toBe(0);
    expect(nullAskOnly.totalSessions).toBe(0);
    expect(nullAskOnly.lanes).toHaveLength(1);
    expect(nullAskOnly.lanes[0]!.askCount).toBe(1);
  });

  it('keeps board counts, lanes, title totals, and glance dots in exact agreement over a mixed Bots + null-lane feed', () => {
    const bots = [bot('pm', '产品经理', '在带 2.5'), bot('cso', '首席安全官', '安全收尾')];
    const sessions: BoardSession[] = [
      // Bot pm: 1 go, 2 wait (1 blocked), 1 done
      session('pm_go', 'pm', 'go', { title: '搜索改造' }),
      session('pm_wait_blk', 'pm', 'wait', { title: '安装包签名', blocked: true, asks_open: 1 }),
      session('pm_wait', 'pm', 'wait', { title: '设备同步' }),
      session('pm_done', 'pm', 'done', { title: '导出页' }),
      // Bot cso: 1 stuck, 1 done
      session('cso_stuck', 'cso', 'stuck', { title: '隔离演练' }),
      session('cso_done', 'cso', 'done', { title: '磁盘巡检' }),
      // Null-lane (其他会话): 1 stuck (the walk 2a bug!), 1 go, 6 wait (1 blocked -> tests fold=5), 1 done
      session('other_stuck', null, 'stuck', { title: '项目构建失败' }),
      session('other_go', null, 'go', { title: '给域名续费', asks_open: 1 }),
      session('other_wait_1', null, 'wait', { title: '刷新 CDN 缓存' }),
      session('other_wait_2', null, 'wait', { title: '等构建 2' }),
      session('other_wait_3', null, 'wait', { title: '等构建 3' }),
      session('other_wait_4', null, 'wait', { title: '等构建 4' }),
      session('other_wait_5', null, 'wait', { title: '等构建 5' }),
      session('other_wait_blk', null, 'wait', { title: '手动发布脚本', blocked: true, asks_open: 1 }),
      session('other_done', null, 'done', { title: '整理十二月发票' }),
    ];
    const asks: EnvelopeRow[] = [
      ask('a_pm', 'pm', { session_id: 'pm_wait_blk', when: 'blocked', session_title: '安装包签名' }),
      ask('a_other_1', null, {
        session_id: 'other_wait_blk',
        when: 'blocked',
        session_title: '手动发布脚本',
      }),
      ask('a_other_2', null, {
        session_id: 'other_go',
        when: 'today',
        session_title: '给域名续费',
      }),
      ask('a_other_3', null, {
        session_id: 'other_wait_1',
        when: 'whenever',
        session_title: '刷新 CDN 缓存',
      }),
      ask('a_other_read', null, {
        session_id: 'other_done',
        expects: 'read',
        session_title: '整理十二月发票',
      }),
    ];

    const board = deriveBoard({ bots, sessions, asks, otherName: '其他会话' });
    const glance = deriveGlance({ bots, sessions, asks, otherName: '其他会话' });

    // Visibility & lane ordering agree 1:1 (Bots first, 其他会话 last).
    expect(board.visible).toBe(true);
    expect(glance.visible).toBe(board.visible);
    expect(board.lanes.map((l) => l.key)).toEqual(['pm', 'cso', OTHER_SESSIONS_LANE_KEY]);
    expect(glance.lanes.map((l) => l.id)).toEqual(board.lanes.map((l) => l.key));

    // Page title counts Bots only, while totalSessions equals every Session in the mixed feed.
    expect(board.botCount).toBe(bots.length);
    expect(board.totalSessions).toBe(sessions.length);

    // Per-column counts equal both the sum across all rendered lanes and the raw feed totals.
    for (const phase of BOARD_PHASES) {
      const feedPhaseCount = sessions.filter((s) => s.state === phase).length;
      const boardLaneSum = board.lanes.reduce((sum, l) => sum + l.columns[phase].sessions.length, 0);
      const glanceDotSum = glance.lanes.reduce((sum, l) => {
        const col = l.columns.find((c) => c.phase === phase);
        return sum + (col ? col.dots.length : 0);
      }, 0);
      expect(board.counts[phase]).toBe(feedPhaseCount);
      expect(boardLaneSum).toBe(feedPhaseCount);
      expect(glanceDotSum).toBe(feedPhaseCount);
    }

    // Both stuck Sessions (cso_stuck + other_stuck) are counted in 卡住, so firstNonEmptyPhase is 'stuck'.
    expect(board.counts.stuck).toBe(2);
    expect(board.firstNonEmptyPhase).toBe('stuck');

    // 其他会话 lane uses the same ordering (blocked first) and quiet fold (5 shown, 1 overflow).
    const otherBoardLane = board.lanes[2]!;
    expect(otherBoardLane.askCount).toBe(3);
    expect(otherBoardLane.columns.wait.sessions).toHaveLength(6);
    expect(otherBoardLane.columns.wait.shown).toHaveLength(5);
    expect(otherBoardLane.columns.wait.overflowCount).toBe(1);
    expect(otherBoardLane.columns.wait.shown[0]).toMatchObject({
      id: 'other_wait_blk',
      hold: true,
      hasAsk: true,
    });

    // Summary dots, warm session ids, top 2 asks, and tail agree for 其他会话.
    const otherGlanceLane = glance.lanes[2]!;
    expect(otherGlanceLane.counts.reply).toBe(3);
    expect(otherGlanceLane.counts.read).toBe(1);
    expect(otherGlanceLane.topAsks.map((a) => a.id)).toEqual(['a_other_1', 'a_other_2']);
    expect(otherGlanceLane.tail).toEqual({ kind: 'reply', count: 1, truncated: false });
    expect([...glance.warmSessionIds].sort()).toEqual(['other_wait_blk', 'pm_wait_blk']);
    expect(glance.openReplyCount).toBe(4);
  });

  it('keeps an idle Bot (no Session today and no ask) on the board in exact order while omitting it from the summary, and threads asksTruncated', () => {
    const bots = [
      bot('pub', '发布', '没有新版本'),
      bot('pm', '产品经理', '在带 2.5'),
      bot('sec', '安全', '无告警'),
      bot('cso', '首席安全官', '安全收尾'),
    ];
    const sessions = [session('s_pm', 'pm', 'go')];
    const asks = [ask('a_cso', 'cso', { when: 'today' })];

    const glance = deriveGlance({ bots, sessions, asks, asksTruncated: true });
    const board = deriveBoard({ bots, sessions, asks, asksTruncated: true });

    // Summary lists only Bots with a Session today or a row in 找你.
    expect(glance.lanes.map((l) => l.id)).toEqual(['pm', 'cso']);
    // Board keeps every Bot lane in the same order so lanes never cross.
    expect(board.lanes.map((l) => l.key)).toEqual(['pub', 'pm', 'sec', 'cso']);
    expect(board.botCount).toBe(4);
    expect(board.asksTruncated).toBe(true);
    expect(board.lanes[3]).toMatchObject({ key: 'cso', askCount: 1, asksTruncated: true });
    expect(board.lanes[0]).toMatchObject({ key: 'pub', askCount: 0, asksTruncated: true });
  });

  it('counts cards for the title (never feed.total) and passes one-level fields to BoardCard while deriveGlance tolerates them unchanged', () => {
    const bots = [bot('pm', '产品经理', '带队中')];
    const sessions: BoardSession[] = [
      session('lead_1', 'pm', 'go', {
        title: '主控任务',
        under: ['s', 'g', 'g', 'd'],
        under_total: 25,
        under_counts: { s: 1, g: 2, w: 0, d: 22 },
        synthesized: true,
      }),
      session('risen_1', 'pm', 'wait', {
        title: '深层等待',
        dispatched_by_title: '主控任务',
        risen: true,
        blocked: true,
        asks_open: 1,
      }),
    ];

    const boardWithTotal = deriveBoard({ bots, sessions, asks: [] });
    expect(boardWithTotal.totalSessions).toBe(2);
    expect(boardWithTotal.totalCut).toBe(false);
    expect(boardWithTotal.counts).toEqual({ stuck: 0, go: 1, wait: 1, done: 0 });
    expect(boardWithTotal.lanes[0]!.columns.go.sessions[0]).toMatchObject({
      id: 'lead_1',
      under: ['s', 'g', 'g', 'd'],
      underTotal: 25,
      underCounts: { s: 1, g: 2, w: 0, d: 22 },
      risen: false,
      synthesized: true,
    });
    expect(boardWithTotal.lanes[0]!.columns.wait.sessions[0]).toMatchObject({
      id: 'risen_1',
      parent: '主控任务',
      risen: true,
      under: [],
      underTotal: 0,
      hold: true,
    });

    // deriveGlance tolerates the new fields unchanged: a card is a card, column from `state`.
    const glance = deriveGlance({ bots, sessions, asks: [] });
    expect(glance.visible).toBe(true);
    expect(glance.lanes[0]!.columns.map((c) => [c.phase, c.dots.map((d) => d.sessionId)])).toEqual([
      ['go', ['lead_1']],
      ['wait', ['risen_1']],
    ]);
  });

  it('shows a Session with no title under its dispatcher, else the untitled word, never its id (E7 nullable title)', () => {
    const titleWords = { from: { before: '', after: ' 派出' }, untitled: '未命名会话' };
    expect(sessionDisplayTitle('修复登录', '发布负责人', titleWords)).toEqual({ title: '修复登录', from: null });
    expect(sessionDisplayTitle(null, '发布负责人', titleWords)).toEqual({
      title: '发布负责人 派出',
      from: { before: '', who: '发布负责人', after: ' 派出' },
    });
    expect(sessionDisplayTitle('  ', null, titleWords)).toEqual({ title: '未命名会话', from: null });
    // English puts its word before the name; the parts follow the template, whatever the order.
    expect(
      sessionDisplayTitle(null, 'Release lead', { from: { before: 'from ', after: '' }, untitled: 'Untitled session' }),
    ).toEqual({ title: 'from Release lead', from: { before: 'from ', who: 'Release lead', after: '' } });

    const vm = deriveBoard({
      bots: [bot('pm', '产品经理')],
      sessions: [
        session('ses_named', 'pm', 'go', { title: '修复登录', title_source: 'deliberate' }),
        session('ses_child', 'pm', 'go', { title: null, dispatched_by_title: '发布负责人', risen: true }),
        session('ses_orphan', 'pm', 'go', { title: null }),
      ],
      asks: [],
      titleWords,
    });
    const byId = new Map(vm.lanes[0]!.columns.go.sessions.map((card) => [card.id, card]));
    expect(byId.get('ses_named')).toMatchObject({ title: '修复登录', titleFrom: null });
    expect(byId.get('ses_child')).toMatchObject({
      title: '发布负责人 派出',
      titleFrom: { before: '', who: '发布负责人', after: ' 派出' },
    });
    expect(byId.get('ses_orphan')).toMatchObject({ title: '未命名会话', titleFrom: null });
    for (const card of byId.values()) expect(card.title).not.toContain('ses_');

    const glance = deriveGlance({
      bots: [bot('pm', '产品经理')],
      sessions: [session('ses_orphan', 'pm', 'go', { title: null })],
      asks: [],
      titleWords,
    });
    expect(glance.lanes[0]!.columns[0]!.dots[0]!.title).toBe('未命名会话');
  });
  it('makes the title count the sum of the column heads and puts the plus where the feed left cards out (walk 3, problem 3)', () => {
    const bots = [bot('pm', '产品经理'), bot('cso', '首席安全官')];
    const sessions = [
      session('a', 'pm', 'go'),
      session('b', 'pm', 'wait'),
      session('c', 'cso', 'done'),
      session('d', null, 'done'),
    ];
    const plain = deriveBoard({ bots, sessions, asks: [] });
    expect(plain.totalSessions).toBe(
      plain.counts.stuck + plain.counts.go + plain.counts.wait + plain.counts.done,
    );
    expect(plain.totalSessions).toBe(4);
    expect(plain.totalCut).toBe(false);
    expect(plain.countsCut).toEqual({ stuck: false, go: false, wait: false, done: false });

    // Per-state cuts known: the plus goes on those heads and on the title.
    const cutByState = deriveBoard({
      bots,
      sessions,
      asks: [],
      omitted: 7,
      omittedByState: { stuck: 0, go: 0, wait: 2, done: 5, b: 0 },
    });
    expect(cutByState.totalSessions).toBe(4);
    expect(cutByState.totalCut).toBe(true);
    expect(cutByState.countsCut).toEqual({ stuck: false, go: false, wait: true, done: true });

    // E7 blocked waits (`b`) are their own cut class: they put the plus on 等待中.
    const cutBlocked = deriveBoard({
      bots,
      sessions,
      asks: [],
      omitted: 2,
      omittedByState: { stuck: 0, go: 0, wait: 0, done: 0, b: 2 },
    });
    expect(cutBlocked.countsCut).toEqual({ stuck: false, go: false, wait: true, done: false });

    // Only the total cut known: the plus goes on the title alone.
    const cutTotalOnly = deriveBoard({ bots, sessions, asks: [], omitted: 3 });
    expect(cutTotalOnly.totalCut).toBe(true);
    expect(cutTotalOnly.countsCut).toEqual({ stuck: false, go: false, wait: false, done: false });
  });

  it('orders a column stopped, ask, the Bot\'s own Session, cards with dots, then the rest, latest change first, so the fold hides leaves first (walk 3, problem 7)', () => {
    const at = (minute: number) => `2026-12-21T08:${String(minute).padStart(2, '0')}:00Z`;
    const sessions: BoardSession[] = [
      session('leaf_new', 'obs', 'go', { state_at: at(50) }),
      session('leaf_mid', 'obs', 'go', { state_at: at(40) }),
      session('tree_old', 'obs', 'go', { state_at: at(5), under: ['g', 'd'], under_total: 2 }),
      session('ses_obs', 'obs', 'go', { state_at: at(1) }),
      session('tree_new', 'obs', 'go', { state_at: at(30), under: ['d'], under_total: 1 }),
      session('ask_old', 'obs', 'go', { state_at: at(2), asks_open: 1 }),
      session('leaf_old', 'obs', 'go', { state_at: at(3) }),
      session('stopped_old', 'obs', 'go', { state_at: at(0), blocked: true }),
      session('leaf_latest', 'obs', 'go', { state_at: at(59) }),
    ];
    const vm = deriveBoard({ bots: [bot('obs', '观察')], sessions, asks: [] });
    const column = vm.lanes[0]!.columns.go;
    expect(column.sessions.map((card) => card.id)).toEqual([
      'stopped_old',
      'ask_old',
      'ses_obs',
      'tree_new',
      'tree_old',
      'leaf_latest',
      'leaf_new',
      'leaf_mid',
      'leaf_old',
    ]);
    // The fold of five keeps the cards others hang under and hides leaves.
    expect(column.shown.map((card) => card.id)).toEqual([
      'stopped_old',
      'ask_old',
      'ses_obs',
      'tree_new',
      'tree_old',
    ]);
    expect(column.overflowCount).toBe(4);

    // Invariants over every permutation of a mixed column: a stopped card is first and no leaf
    // ever precedes a card with dots.
    const cards: BoardCard[] = column.sessions;
    for (let shift = 0; shift < cards.length; shift += 1) {
      const rotated = [...cards.slice(shift), ...cards.slice(0, shift)];
      const ordered = orderColumnCards(rotated, 'ses_obs');
      expect(ordered[0]!.id).toBe('stopped_old');
      const firstLeaf = ordered.findIndex((card) => !card.hold && !card.hasAsk && card.id !== 'ses_obs' && (card.underTotal ?? 0) === 0);
      const lastTree = ordered.map((card) => (card.underTotal ?? 0) > 0).lastIndexOf(true);
      expect(firstLeaf).toBeGreaterThan(lastTree);
    }

    // The Bot's own Session follows the Bots list when it names one.
    const named = deriveBoard({
      bots: [bot('obs', '观察')],
      sessions: [session('leaf', 'obs', 'go', { state_at: at(59) }), session('ses_custom', 'obs', 'go', { state_at: at(0) })],
      asks: [],
      botSessionIdFor: () => 'ses_custom',
    });
    expect(named.lanes[0]!.columns.go.sessions.map((card) => card.id)).toEqual(['ses_custom', 'leaf']);
  });
});
