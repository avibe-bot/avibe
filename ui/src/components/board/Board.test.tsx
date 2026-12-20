// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { InboxPage } from '@/components/workbench/InboxPage';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import { WorkbenchInboxContext, type InboxState } from '@/context/WorkbenchInboxContext';
import i18n from '@/i18n';
import {
  deriveBoard,
  deriveGlance,
  type BoardBot,
  type BoardPhase,
  type BoardSession,
  type EnvelopeRow,
} from '@/lib/board';
import { OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';

import { Board, BoardPhone, SessionCard } from './Board';
import { LivePage } from './LivePage';

const mockApiFetch = vi.hoisted(() => vi.fn());
const mockSendSessionMessage = vi.hoisted(() => vi.fn());
const mockConnectWorkbenchEvents = vi.hoisted(() => vi.fn(() => () => {}));

vi.mock('@/lib/apiFetch', () => ({
  apiFetch: (...args: unknown[]) => mockApiFetch(...args),
}));

vi.mock('@/context/ApiContext', () => ({
  useApi: () => ({
    connectWorkbenchEvents: mockConnectWorkbenchEvents,
    sendSessionMessage: mockSendSessionMessage,
  }),
}));

vi.mock('@/context/BotsContext', () => ({
  useBots: () => ({
    enabled: true,
    bots: [],
    botForSession: () => undefined,
    botForHandle: (handle: string) =>
      handle === 'pm'
        ? {
            handle: 'pm',
            display_name: '产品经理',
            avatar: { kind: 'emoji', emoji: '🧭', hue: 42 },
            session_id: 'ses_pm',
          }
        : handle === 'cso'
          ? {
              handle: 'cso',
              display_name: '首席安全官',
              avatar: { kind: 'emoji', emoji: '🛡️', hue: 200 },
              session_id: 'ses_cso',
            }
          : undefined,
    displayName: (bot: { display_name?: string; handle: string }) => bot.display_name ?? bot.handle,
  }),
}));

const NOW = Date.UTC(2026, 11, 20, 12, 0, 0);

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function makeBot(handle: string, name: string, sentence: string | null = null): BoardBot {
  return { handle, name, sentence };
}

function makeSession(
  session_id: string,
  lane_bot_handle: string,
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
    state_at: new Date(NOW - 5 * 60_000).toISOString(),
    line: null,
    waits_on: null,
    blocked: false,
    ...overrides,
  };
}

function makeAsk(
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
    created_at: new Date(NOW - 60_000).toISOString(),
    answered_at: null,
    buttons: [],
    chosen: null,
    ...overrides,
  };
}

function RouteProbe() {
  const loc = useLocation();
  return <div data-testid="route-probe">{`${loc.pathname}${loc.search}`}</div>;
}

const emptyInboxState: InboxState = {
  inboxSessions: [],
  unreadBySession: {},
  totalUnread: 0,
  unreadSessions: 0,
  unreadByCategory: { bot: 0, session: 0 },
  badgeTotal: 0,
  nextCursor: null,
  feedStatus: 'loaded',
  loading: false,
  loadingMore: false,
  refresh: async () => {},
  loadMore: async () => {},
  markRead: async () => true,
  activateFeed: () => () => {},
};

describe('SessionCard', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh');
  });

  afterEach(async () => {
    cleanup();
    await i18n.changeLanguage('zh');
  });

  it('renders full cards (stuck/go) with mark, title, line, stuckOn in ink, dispatched-by, and direct chat link', () => {
    const onOpen = vi.fn();
    const { container } = render(
      <>
        <SessionCard
          session={{
            id: 'ses_drill',
            title: '隔离演练',
            phase: 'stuck',
            line: '五户隔离演练被拦下',
            waitsOn: '门禁规则',
            stateAt: new Date(NOW - 180 * 60_000).toISOString(),
            parent: '发布负责人',
            hold: false,
            hasAsk: true,
          }}
          now={NOW}
          onOpen={onOpen}
        />
        <SessionCard
          session={{
            id: 'ses_search',
            title: '搜索改造',
            phase: 'go',
            line: '索引重建到一半',
            waitsOn: null,
            stateAt: new Date(NOW).toISOString(),
            parent: null,
            hold: false,
            hasAsk: false,
          }}
          now={NOW}
          onOpen={onOpen}
        />
      </>,
    );

    const drillLink = screen.getByRole('link', { name: /隔离演练/ });
    expect(drillLink.getAttribute('href')).toBe('/chat/ses_drill');
    expect(screen.getByText('五户隔离演练被拦下')).toBeTruthy();
    expect(screen.getByText('卡在 门禁规则')).toBeTruthy();
    expect(screen.getByText('发布负责人 派出')).toBeTruthy();
    expect(screen.getByText('找你')).toBeTruthy();
    expect(container.textContent).not.toContain('等你');

    const goMark = container.querySelector('[data-live-session="ses_search"] [data-phase="go"]') as HTMLElement;
    expect(goMark.className).toContain('live-dot-pulse');

    fireEvent.click(drillLink);
    expect(onOpen).toHaveBeenCalledWith('ses_drill');
  });

  it('renders dense cards (wait/done), warm dot + solid card for blocked, and title alone when line is null', () => {
    const { container } = render(
      <>
        <SessionCard
          dense
          session={{
            id: 'ses_signing',
            title: '安装包签名',
            phase: 'wait',
            line: '签名流程已跑通',
            waitsOn: null,
            stateAt: '',
            parent: null,
            hold: true,
            hasAsk: true,
          }}
        />
        <SessionCard
          dense
          session={{
            id: 'ses_codex_wait',
            title: 'Codex 无自述等待',
            phase: 'wait',
            line: null,
            waitsOn: null,
            stateAt: '',
            parent: null,
            hold: false,
            hasAsk: false,
          }}
        />
        <SessionCard
          session={{
            id: 'ses_codex_go',
            title: 'Codex 无自述推进',
            phase: 'go',
            line: null,
            waitsOn: null,
            stateAt: '',
            parent: null,
            hold: false,
            hasAsk: false,
          }}
        />
      </>,
    );

    const signing = container.querySelector('[data-live-session="ses_signing"]') as HTMLElement;
    expect(signing.className).toContain('shadow-live-card');
    expect(signing.className).not.toContain('shadow-live-card-quiet');
    expect(signing.querySelector('[data-phase="blocked"]')?.className).toContain('bg-warm');
    expect(within(signing).getByText('找你')).toBeTruthy();

    // Title alone when line & waitsOn are null (no empty subtitle paragraph/span).
    const codexWait = container.querySelector('[data-live-session="ses_codex_wait"]') as HTMLElement;
    expect(codexWait.children).toHaveLength(1);
    expect(codexWait.textContent).toBe('Codex 无自述等待');

    const codexGo = container.querySelector('[data-live-session="ses_codex_go"]') as HTMLElement;
    expect(codexGo.querySelector('p')).toBeNull();
    expect(codexGo.textContent).toBe('Codex 无自述推进');
  });
});

describe('Board (desktop)', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh');
  });

  afterEach(cleanup);

  it('renders four columns, 5-per-lane fold on quiet columns with 还有 N, and lane head asks button', () => {
    const onOpenList = vi.fn();
    const sessions: BoardSession[] = [
      makeSession('g1', 'pm', 'go', { title: '进行一', line: '在做一' }),
      ...Array.from({ length: 7 }, (_, i) =>
        makeSession(`w${i}`, 'pm', 'wait', {
          title: `等待 ${i}`,
          waits_on: `依赖 ${i}`,
          blocked: i === 6,
        }),
      ),
      makeSession('d1', 'cso', 'done', { title: '已完成一', line: '合入' }),
    ];
    const asks: EnvelopeRow[] = [
      makeAsk('a1', 'pm', { session_id: 'w6', when: 'blocked' }),
      makeAsk('a2', 'pm', { when: 'today' }),
    ];

    const vm = deriveBoard({
      bots: [makeBot('pm', '产品经理', '在带 2.5'), makeBot('cso', '首席安全官', null)],
      sessions,
      asks,
    });

    const { container } = render(
      <Board lanes={vm.lanes} counts={vm.counts} onOpenList={onOpenList} now={NOW} />,
    );

    expect(screen.getByText('卡住')).toBeTruthy();
    expect(screen.getByText('推进中')).toBeTruthy();
    expect(screen.getByText('等待中')).toBeTruthy();
    expect(screen.getByText('今天完成')).toBeTruthy();

    // Waiting column for pm folds 7 cards -> 5 shown + 还有 2, with blocked w6 first.
    const pmWaitCol = container.querySelector(
      '[data-live-bot="pm"] [data-live-column="wait"]',
    ) as HTMLElement;
    const cards = Array.from(pmWaitCol.querySelectorAll('[data-live-session]')).map((el) =>
      el.getAttribute('data-live-session'),
    );
    expect(cards).toHaveLength(5);
    expect(cards[0]).toBe('w6');
    expect(within(pmWaitCol).getByText('还有 2')).toBeTruthy();

    // Lane head asks trigger opens that Bot's 找你 list; cso has 0 asks so no trigger.
    fireEvent.click(screen.getByRole('button', { name: /2 件找你/ }));
    expect(onOpenList).toHaveBeenCalledWith('pm');
    expect(container.querySelector('[data-board-asks="cso"]')).toBeNull();
  });
});

describe('BoardPhone', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh');
  });

  afterEach(cleanup);

  it('lands on the first non-empty column, shows empty message only on active empty column, switches via Strip, and resets on close', () => {
    const sessions: BoardSession[] = [
      makeSession('g1', 'pm', 'go', { title: '进行一', line: '在做' }),
      ...Array.from({ length: 7 }, (_, i) =>
        makeSession(`w${i}`, 'pm', 'wait', { title: `等待 ${i}`, waits_on: 'CI' }),
      ),
    ];
    const vm = deriveBoard({
      bots: [makeBot('pm', '产品经理', '在带 2.5')],
      sessions,
      asks: [],
    });

    const { container, rerender } = render(
      <BoardPhone
        lanes={vm.lanes}
        counts={vm.counts}
        botCount={vm.botCount}
        totalSessions={vm.totalSessions}
        firstNonEmptyPhase={vm.firstNonEmptyPhase}
        open
        now={NOW}
      />,
    );

    // 0 stuck -> lands on `go`, NOT `stuck`.
    expect(vm.firstNonEmptyPhase).toBe('go');
    expect(
      container.querySelector('[data-live-count="go"]')?.getAttribute('aria-pressed'),
    ).toBe('true');
    // Empty `done` column is not in front, so it stays blank (no empty copy).
    expect(screen.queryByText('这一列现在没有会话')).toBeNull();

    // Phone does NOT fold quiet columns: all 7 waiting cards are rendered.
    const waitCol = container.querySelector('[data-live-column="wait"]') as HTMLElement;
    expect(waitCol.querySelectorAll('[data-live-session]')).toHaveLength(7);

    // Tap empty `stuck` cell -> now in front, shows 「这一列现在没有会话」.
    fireEvent.click(container.querySelector('[data-live-count="stuck"]')!);
    expect(
      container.querySelector('[data-live-count="stuck"]')?.getAttribute('aria-pressed'),
    ).toBe('true');
    expect(screen.getByText('这一列现在没有会话')).toBeTruthy();

    // Close and reopen -> returns to `firstNonEmptyPhase` (`go`).
    rerender(
      <BoardPhone
        lanes={vm.lanes}
        counts={vm.counts}
        botCount={vm.botCount}
        totalSessions={vm.totalSessions}
        firstNonEmptyPhase={vm.firstNonEmptyPhase}
        open={false}
        now={NOW}
      />,
    );
    rerender(
      <BoardPhone
        lanes={vm.lanes}
        counts={vm.counts}
        botCount={vm.botCount}
        totalSessions={vm.totalSessions}
        firstNonEmptyPhase={vm.firstNonEmptyPhase}
        open
        now={NOW}
      />,
    );
    expect(
      container.querySelector('[data-live-count="go"]')?.getAttribute('aria-pressed'),
    ).toBe('true');
    expect(screen.queryByText('这一列现在没有会话')).toBeNull();
  });

  it('preserves the user-selected phone column and scroll position during live feed updates while open', () => {
    const initialVm = deriveBoard({
      bots: [makeBot('pm', '产品经理', '在带 2.5')],
      sessions: [
        makeSession('g1', 'pm', 'go', { title: '进行一', line: '在做' }),
        makeSession('w1', 'pm', 'wait', { title: '等待一', waits_on: 'CI' }),
      ],
      asks: [],
    });

    const { container, rerender } = render(
      <BoardPhone
        lanes={initialVm.lanes}
        counts={initialVm.counts}
        botCount={initialVm.botCount}
        totalSessions={initialVm.totalSessions}
        firstNonEmptyPhase={initialVm.firstNonEmptyPhase}
        open
        now={NOW}
      />,
    );

    const scroller = container.querySelector('[data-live-scroller]') as HTMLElement;
    const cols = Array.from(scroller.children) as HTMLElement[];
    cols.forEach((col, index) => {
      Object.defineProperty(col, 'offsetLeft', { configurable: true, value: 16 + index * 340 });
    });

    // User switches to Waiting while board is open.
    fireEvent.click(container.querySelector('[data-live-count="wait"]')!);
    scroller.scrollLeft = 680;
    expect(
      container.querySelector('[data-live-count="wait"]')?.getAttribute('aria-pressed'),
    ).toBe('true');

    // Live feed update introduces a stuck Session, shifting firstNonEmptyPhase from `go` to `stuck`.
    const updatedVm = deriveBoard({
      bots: [makeBot('pm', '产品经理', '在带 2.5')],
      sessions: [
        makeSession('st1', 'pm', 'stuck', { title: '新卡住', line: '被拦下' }),
        makeSession('g1', 'pm', 'go', { title: '进行一', line: '在做' }),
        makeSession('w1', 'pm', 'wait', { title: '等待一', waits_on: 'CI' }),
      ],
      asks: [],
    });
    expect(updatedVm.firstNonEmptyPhase).toBe('stuck');

    rerender(
      <BoardPhone
        lanes={updatedVm.lanes}
        counts={updatedVm.counts}
        botCount={updatedVm.botCount}
        totalSessions={updatedVm.totalSessions}
        firstNonEmptyPhase={updatedVm.firstNonEmptyPhase}
        open
        now={NOW}
      />,
    );

    // Strip selection and scrollLeft stay on Waiting instead of jumping to Stuck.
    expect(
      container.querySelector('[data-live-count="wait"]')?.getAttribute('aria-pressed'),
    ).toBe('true');
    expect(scroller.scrollLeft).toBe(680);

    // Closing resets back to the latest firstNonEmptyPhase (`stuck`).
    rerender(
      <BoardPhone
        lanes={updatedVm.lanes}
        counts={updatedVm.counts}
        botCount={updatedVm.botCount}
        totalSessions={updatedVm.totalSessions}
        firstNonEmptyPhase={updatedVm.firstNonEmptyPhase}
        open={false}
        now={NOW}
      />,
    );
    expect(
      container.querySelector('[data-live-count="stuck"]')?.getAttribute('aria-pressed'),
    ).toBe('true');
    expect(scroller.scrollLeft).toBe(0);
  });

  it('keeps the phone asks sheet mounted when a Bot’s last session leaves the active column', () => {
    const waitVm = deriveBoard({
      bots: [makeBot('pm', '产品经理', '在带 2.5')],
      sessions: [makeSession('w1', 'pm', 'wait', { title: '等待一', blocked: true })],
      asks: [makeAsk('a1', 'pm', { session_id: 'w1', when: 'blocked' })],
    });

    let openBot: string | null = null;
    const onOpenList = vi.fn((handle: string | null) => {
      openBot = handle;
    });
    const renderAsks = (lane: { bot: string | null }, trigger: React.ReactElement) => (
      <div data-testid={`sheet-host-${lane.bot}`} data-open={openBot === lane.bot ? 'true' : 'false'}>
        {trigger}
      </div>
    );

    const { rerender } = render(
      <BoardPhone
        lanes={waitVm.lanes}
        counts={waitVm.counts}
        botCount={waitVm.botCount}
        totalSessions={waitVm.totalSessions}
        firstNonEmptyPhase={waitVm.firstNonEmptyPhase}
        open
        onOpenList={onOpenList}
        renderAsks={renderAsks}
        now={NOW}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /1 件找你/ }));
    expect(onOpenList).toHaveBeenCalledWith('pm');

    // Rerender with the sheet open, then move the Bot's only session out of `wait` into `go`.
    const movedVm = deriveBoard({
      bots: [makeBot('pm', '产品经理', '在带 2.5')],
      sessions: [makeSession('w1', 'pm', 'go', { title: '等待一' })],
      asks: [makeAsk('a1', 'pm', { session_id: 'w1', when: 'today' })],
    });

    rerender(
      <BoardPhone
        lanes={movedVm.lanes}
        counts={movedVm.counts}
        botCount={movedVm.botCount}
        totalSessions={movedVm.totalSessions}
        firstNonEmptyPhase={movedVm.firstNonEmptyPhase}
        open
        onOpenList={onOpenList}
        renderAsks={renderAsks}
        now={NOW}
      />,
    );

    // Even though `pm` no longer has any card in the active `wait` column, its sheet host stays mounted and open.
    expect(screen.getByText('这一列现在没有会话')).toBeTruthy();
    expect(screen.getByTestId('sheet-host-pm').getAttribute('data-open')).toBe('true');
  });
});

describe('LivePage dual-layout mount & toggle', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh');
  });

  afterEach(cleanup);

  it('mounts both Glance and Board simultaneously with pairing data attributes and toggles open state via handles', () => {
    const bots = [makeBot('pm', '产品经理', '在带 2.5')];
    const sessions = [makeSession('s1', 'pm', 'go', { title: '搜索改造', line: '在做' })];
    const asks = [makeAsk('a1', 'pm', { session_id: 's1', when: 'blocked', subject: '签名的密码' })];
    const glance = deriveGlance({ bots, sessions, asks });
    const board = deriveBoard({ bots, sessions, asks });
    const onOpenChange = vi.fn();

    const { container, rerender } = render(
      <LivePage
        glance={glance}
        board={board}
        open={false}
        onOpenChange={onOpenChange}
        now={NOW}
      />,
    );

    const glanceLayer = container.querySelector('[data-live-layer="glance"]') as HTMLElement;
    const boardLayer = container.querySelector('[data-live-layer="board"]') as HTMLElement;
    expect(glanceLayer).toBeTruthy();
    expect(boardLayer).toBeTruthy();

    // Closed: Glance visible, Board mounted-but-invisible (not display:none) with pairing attrs.
    expect(glanceLayer.getAttribute('aria-hidden')).toBeNull();
    expect(boardLayer.getAttribute('aria-hidden')).toBe('true');
    expect(boardLayer.classList.contains('invisible')).toBe(true);
    expect(boardLayer.classList.contains('hidden')).toBe(false);
    expect(glanceLayer.querySelector('[data-live-bot="pm"]')).toBeTruthy();
    expect(glanceLayer.querySelector('[data-live-session="s1"]')).toBeTruthy();
    expect(boardLayer.querySelector('[data-live-bot="pm"]')).toBeTruthy();
    expect(boardLayer.querySelector('[data-live-session="s1"]')).toBeTruthy();
    expect(boardLayer.querySelector('[data-live-count="go"]')).toBeTruthy();

    // Tapping 「展开」 toggles open -> true.
    fireEvent.click(screen.getByRole('button', { name: '展开' }));
    expect(onOpenChange).toHaveBeenCalledWith(true);

    // Open: Board visible, Glance mounted-but-invisible, tapping 「收起」 toggles open -> false.
    rerender(
      <LivePage
        glance={glance}
        board={board}
        open
        onOpenChange={onOpenChange}
        now={NOW}
      />,
    );
    expect(glanceLayer.getAttribute('aria-hidden')).toBe('true');
    expect(boardLayer.getAttribute('aria-hidden')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '收起' }));
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it('mounts phone BoardPhone as a full-screen overlay above header/tab bar while keeping Glance measurable', () => {
    const bots = [makeBot('pm', '产品经理', '在带 2.5')];
    const sessions = [makeSession('s1', 'pm', 'go', { title: '搜索改造', line: '在做' })];
    const glance = deriveGlance({ bots, sessions, asks: [] });
    const board = deriveBoard({ bots, sessions, asks: [] });
    const onOpenChange = vi.fn();

    const { container } = render(
      <LivePage
        glance={glance}
        board={board}
        open
        phone
        onOpenChange={onOpenChange}
        now={NOW}
      />,
    );

    const boardLayer = container.querySelector('[data-live-layer="board"]') as HTMLElement;
    const glanceLayer = container.querySelector('[data-live-layer="glance"]') as HTMLElement;
    expect(boardLayer.classList.contains('fixed')).toBe(true);
    expect(boardLayer.classList.contains('inset-0')).toBe(true);
    expect(boardLayer.classList.contains('invisible')).toBe(false);
    expect(glanceLayer.classList.contains('invisible')).toBe(true);
    expect(glanceLayer.classList.contains('hidden')).toBe(false);
    expect(boardLayer.querySelector('[data-live-board="phone"]')).toBeTruthy();
  });
});

describe('InboxPage integration with LiveBoardMount', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh');
    mockApiFetch.mockReset();
    mockSendSessionMessage.mockReset();
    mockConnectWorkbenchEvents.mockClear();
  });

  afterEach(cleanup);

  function renderInbox(sessionWhiteboard: boolean) {
    return render(
      <MemoryRouter initialEntries={['/inbox']}>
        <InstanceAuthorizationContext.Provider
          value={{
            remote: false,
            instanceKind: null,
            instanceRole: 'owner',
            capabilities: OWNER_INSTANCE_CAPABILITIES,
            sessionWhiteboard,
          }}
        >
          <WorkbenchInboxContext.Provider value={emptyInboxState}>
            <Routes>
              <Route path="/inbox" element={<InboxPage onOpenSearch={() => {}} />} />
              <Route path="/chat/:sessionId" element={<RouteProbe />} />
            </Routes>
          </WorkbenchInboxContext.Provider>
        </InstanceAuthorizationContext.Provider>
      </MemoryRouter>,
    );
  }

  it('expands from summary to four-column board, opens Bot asks list from lane head, navigates on card click, and collapses back', async () => {
    mockApiFetch.mockImplementation(async (url: string) => {
      if (url === '/api/board') {
        return jsonResponse({
          enabled: true,
          bots: [makeBot('pm', '产品经理', '在带 2.5')],
          sessions: [
            makeSession('ses_signing', 'pm', 'wait', {
              title: '安装包签名',
              line: '签名流程已跑通',
              blocked: true,
            }),
            makeSession('ses_search', 'pm', 'go', {
              title: '搜索改造',
              line: '索引重建到一半',
            }),
          ],
        });
      }
      if (url === '/api/inbox/envelopes') {
        return jsonResponse({
          enabled: true,
          rows: [
            makeAsk('pm_1', 'pm', {
              session_id: 'ses_signing',
              when: 'blocked',
              subject: '安装包签名的密码改为保护档',
            }),
          ],
          truncated: false,
        });
      }
      return jsonResponse({ ok: true });
    });

    const { container } = renderInbox(true);
    await waitFor(() => expect(screen.getByRole('button', { name: '展开' })).toBeTruthy());

    // Open board via foot handle.
    fireEvent.click(screen.getByRole('button', { name: '展开' }));
    expect(container.querySelector('[data-live-page]')?.getAttribute('data-state')).toBe('open');

    // Open Bot's 找你 list from lane head 「1 件找你」.
    fireEvent.click(screen.getByRole('button', { name: /1 件找你/ }));
    await waitFor(() => expect(screen.getByText('产品经理 找你')).toBeTruthy());

    // Close board via floating pill 「收起」.
    fireEvent.click(screen.getByRole('button', { name: '收起' }));
    expect(container.querySelector('[data-live-page]')?.getAttribute('data-state')).toBe('closed');

    // Reopen and click a Session card -> navigates directly to its chat (no panel).
    fireEvent.click(screen.getByRole('button', { name: '展开' }));
    fireEvent.click(screen.getByRole('link', { name: /搜索改造/ }));
    await waitFor(() =>
      expect(screen.getByTestId('route-probe').textContent).toBe('/chat/ses_search'),
    );
  });
});
