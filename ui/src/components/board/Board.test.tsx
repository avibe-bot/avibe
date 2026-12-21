// @vitest-environment jsdom
import * as React from 'react';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { InboxPage } from '@/components/workbench/InboxPage';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import { MotionPreferenceContext } from '@/lib/motion';
import { WorkbenchInboxContext, type InboxState } from '@/context/WorkbenchInboxContext';
import i18n from '@/i18n';
import {
  OTHER_SESSIONS_LANE_KEY,
  deriveBoard,
  deriveGlance,
  type BoardBot,
  type BoardPhase,
  type BoardSession,
  type EnvelopeRow,
} from '@/lib/board';
import { APP_SHELL_SCROLL_ID } from '@/lib/mobileProjectsListMemory';
import { OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';

import { Board, BoardPhone, SessionCard } from './Board';
import { LiveBoardMount, LivePage } from './LivePage';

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
  return (
    <>
      <div data-testid="route-probe">{`${loc.pathname}${loc.search}`}</div>
      <div data-testid="route-state">{JSON.stringify(loc.state ?? null)}</div>
    </>
  );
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
            risen: true,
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
    expect(drillLink.className).toContain('press-surface');
    expect(screen.getByText('五户隔离演练被拦下')).toBeTruthy();
    expect(screen.getByText('卡在 门禁规则')).toBeTruthy();
    expect(screen.getByTitle('发布负责人 派出')).toBeTruthy();
    expect(screen.getByText('找你')).toBeTruthy();
    expect(container.textContent).not.toContain('等你');

    // Age yields (`min-w-0 truncate`) instead of forcing shrink-0 against the title.
    const ageEl = screen.getByText('3 小时前');
    expect(ageEl.className).toContain('truncate');
    expect(ageEl.parentElement?.className).toContain('shrink');
    expect(ageEl.parentElement?.className).not.toContain('shrink-0');

    const goMark = container.querySelector('[data-live-session="ses_search"] [data-phase="go"]') as HTMLElement;
    expect(goMark.className).toContain('live-dot-pulse');

    fireEvent.click(drillLink);
    expect(onOpen).toHaveBeenCalledWith('ses_drill');
  });

  it('shows 「X 派出」 once when it is the title of a risen card with no title of its own', () => {
    const { container } = render(
      <>
        <SessionCard
          session={{
            id: 'ses_untitled_full',
            title: '发布总控 派出',
            titleFrom: { before: '', who: '发布总控', after: ' 派出' },
            phase: 'go',
            line: '在跑',
            waitsOn: null,
            stateAt: new Date(NOW).toISOString(),
            parent: '发布总控',
            risen: true,
            hold: false,
            hasAsk: false,
          }}
          now={NOW}
        />
        <SessionCard
          dense
          session={{
            id: 'ses_untitled_dense',
            title: '发布总控 派出',
            titleFrom: { before: '', who: '发布总控', after: ' 派出' },
            phase: 'done',
            line: '已合入',
            waitsOn: null,
            stateAt: new Date(NOW).toISOString(),
            parent: '发布总控',
            risen: true,
            hold: false,
            hasAsk: false,
          }}
          now={NOW}
        />
      </>,
    );
    for (const id of ['ses_untitled_full', 'ses_untitled_dense']) {
      const card = container.querySelector<HTMLElement>(`[data-live-card="${id}"]`)!;
      expect(card.querySelector('[data-live-card-title] .sr-only')?.textContent).toBe('发布总控 派出');
      // Once: the title is the phrase, and no second line repeats it.
      expect(within(card).getAllByTitle('发布总控 派出')).toHaveLength(1);
    }
  });

  it('keeps 「派出」 standing and cuts only the long name, on one line, in a risen second line and a title (walk 3 stills)', () => {
    const long = '[产品经理 -> 看板负责人] 你负责 avibe 仓库里现场界面的搭建：先把四列看板接上真实数据';
    const { container } = render(
      <>
        <SessionCard
          session={{
            id: 'risen_full',
            title: '邮箱界面的未读角标',
            phase: 'go',
            line: null,
            waitsOn: null,
            stateAt: new Date(NOW).toISOString(),
            parent: long,
            risen: true,
            hold: false,
            hasAsk: false,
          }}
          now={NOW}
        />
        <SessionCard
          dense
          session={{
            id: 'risen_dense',
            title: '邮箱界面的未读角标',
            phase: 'wait',
            line: null,
            waitsOn: null,
            stateAt: new Date(NOW).toISOString(),
            parent: long,
            risen: true,
            hold: false,
            hasAsk: false,
          }}
          now={NOW}
        />
        <SessionCard
          session={{
            id: 'from_title',
            title: `${long} 派出`,
            titleFrom: { before: '', who: long, after: ' 派出' },
            phase: 'go',
            line: null,
            waitsOn: null,
            stateAt: new Date(NOW).toISOString(),
            parent: long,
            risen: true,
            hold: false,
            hasAsk: false,
          }}
          now={NOW}
        />
      </>,
    );
    for (const id of ['risen_full', 'risen_dense', 'from_title']) {
      const card = container.querySelector<HTMLElement>(`[data-live-card="${id}"]`)!;
      const phrase = within(card).getByTitle(`${long} 派出`);
      // One line: the name is the only part that cuts; 「派出」 never shrinks.
      const who = phrase.querySelector<HTMLElement>('[data-live-from-who]')!;
      expect(who.textContent).toBe(long);
      expect(who.className).toContain('truncate');
      expect(who.className).toContain('min-w-0');
      const after = who.nextElementSibling as HTMLElement;
      expect(after.textContent).toBe(' 派出');
      expect(after.className).toContain('shrink-0');
      // The whole phrase is the card's accessible text, read once.
      expect(phrase.querySelector('.sr-only')?.textContent).toBe(`${long} 派出`);
      expect(phrase.querySelector('[aria-hidden="true"]')).toBeTruthy();
    }
    // As a title it takes one line, not two.
    const title = container.querySelector('[data-live-card="from_title"] [data-live-card-title]')!;
    expect(title.className).not.toContain('line-clamp-2');
    const ownTitle = container.querySelector('[data-live-card="risen_full"] [data-live-card-title]')!;
    expect(ownTitle.className).toContain('line-clamp-2');
  });

  it('renders DotRow on full and dense cards when under is non-empty, omits it when empty, and gates 「X 派出」 on risen', () => {
    const { container } = render(
      <>
        <SessionCard
          session={{
            id: 'ses_full_dots',
            title: '带点阵全卡',
            phase: 'go',
            line: '推进中',
            waitsOn: null,
            stateAt: new Date(NOW).toISOString(),
            parent: '不应显示',
            risen: false,
            under: ['s', 'g', 'd', 'd'],
            underTotal: 4,
            underCounts: { s: 1, g: 1, w: 0, d: 2 },
            hold: false,
            hasAsk: false,
          }}
          now={NOW}
        />
        <SessionCard
          session={{
            id: 'ses_full_plain',
            title: '无点阵全卡',
            phase: 'go',
            line: '无下级',
            waitsOn: null,
            stateAt: new Date(NOW).toISOString(),
            parent: null,
            risen: true,
            under: [],
            hold: false,
            hasAsk: false,
          }}
          now={NOW}
        />
        <SessionCard
          dense
          session={{
            id: 'ses_dense_risen',
            title: '浮上来的等待卡',
            phase: 'wait',
            line: '原本的句子',
            waitsOn: 'CI',
            stateAt: '',
            parent: '邮件室主控',
            risen: true,
            under: ['d', 'd'],
            underTotal: 2,
            underCounts: { s: 0, g: 0, w: 0, d: 2 },
            hold: true,
            hasAsk: true,
          }}
        />
        <SessionCard
          dense
          session={{
            id: 'ses_dense_plain',
            title: '普通完成卡',
            phase: 'done',
            line: '已完成',
            waitsOn: null,
            stateAt: '',
            parent: '不该出现',
            risen: false,
            under: [],
            hold: false,
            hasAsk: false,
          }}
        />
      </>,
    );

    const fullDots = container.querySelector('[data-live-card="ses_full_dots"]') as HTMLElement;
    expect(within(fullDots).getByRole('img', { name: '卡住 1，推进中 1，今天完成 2' })).toBeTruthy();
    // Non-risen full card hides 「X 派出」 even if parent is present.
    expect(fullDots.textContent).not.toContain('不应显示 派出');
    // Under dots never add nested [data-live-session] nodes inside a card.
    expect(fullDots.querySelectorAll('[data-live-session]')).toHaveLength(0);

    const fullPlain = container.querySelector('[data-live-card="ses_full_plain"]') as HTMLElement;
    expect(fullPlain.querySelector('[data-live-under-dots]')).toBeNull();
    expect(fullPlain.textContent).not.toContain('派出');

    const denseRisen = container.querySelector('[data-live-card="ses_dense_risen"]') as HTMLElement;
    // Risen dense card shows 「X 派出」 as its second line and renders its DotRow after it.
    expect(within(denseRisen).getByTitle('邮件室主控 派出')).toBeTruthy();
    expect(denseRisen.textContent).not.toContain('等 CI');
    expect(within(denseRisen).getByRole('img', { name: '今天完成 2' })).toBeTruthy();

    const densePlain = container.querySelector('[data-live-card="ses_dense_plain"]') as HTMLElement;
    expect(densePlain.querySelector('[data-live-under-dots]')).toBeNull();
    expect(within(densePlain).getByText('已完成')).toBeTruthy();
    expect(densePlain.textContent).not.toContain('不该出现');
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
        <SessionCard
          session={{
            id: 'ses_go_ask',
            title: '推进中带找你',
            phase: 'go',
            line: '仍在推进',
            waitsOn: null,
            stateAt: '',
            parent: null,
            hold: false,
            hasAsk: true,
          }}
        />
        <SessionCard
          dense
          session={{
            id: 'ses_done_ask',
            title: '完成但带找你',
            phase: 'done',
            line: '已合入',
            waitsOn: null,
            stateAt: '',
            parent: null,
            hold: false,
            hasAsk: true,
          }}
        />
      </>,
    );

    const signing = container.querySelector('[data-live-session="ses_signing"]') as HTMLElement;
    expect(signing.className).toContain('shadow-live-card');
    expect(signing.className).not.toContain('shadow-live-card-quiet');
    expect(signing.querySelector('[data-phase="blocked"]')?.className).toContain('bg-warm');
    expect(within(signing).getByText('找你')).toBeTruthy();

    // Running Session with open ask keeps the working pulsing dot (NOT warm dot) and shows 「找你」.
    const goAsk = container.querySelector('[data-live-session="ses_go_ask"]') as HTMLElement;
    expect(goAsk.querySelector('[data-phase="go"]')).toBeTruthy();
    expect(goAsk.querySelector('[data-phase="blocked"]')).toBeNull();
    expect(within(goAsk).getByText('找你')).toBeTruthy();

    // Dense quiet Session with open ask (not blocked) keeps quiet card styling and shows 「找你」.
    const doneAsk = container.querySelector('[data-live-session="ses_done_ask"]') as HTMLElement;
    expect(doneAsk.className).toContain('shadow-live-card-quiet');
    expect(doneAsk.querySelector('[data-phase="done"]')).toBeTruthy();
    expect(doneAsk.querySelector('[data-phase="blocked"]')).toBeNull();
    expect(within(doneAsk).getByText('找你')).toBeTruthy();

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

    // Waiting column for pm folds 7 cards -> 5 shown + 还有 2 button, with blocked w6 first.
    const pmWaitCol = container.querySelector(
      '[data-live-bot="pm"] [data-live-column="wait"]',
    ) as HTMLElement;
    const cards = Array.from(pmWaitCol.querySelectorAll('[data-live-session]')).map((el) =>
      el.getAttribute('data-live-session'),
    );
    expect(cards).toHaveLength(5);
    expect(cards[0]).toBe('w6');

    // Clicking 「还有 2」 unfolds all 7 cards in place and switches the button to 「收起」.
    const moreBtn = within(pmWaitCol).getByRole('button', { name: '还有 2' });
    expect(moreBtn.getAttribute('aria-expanded')).toBe('false');
    fireEvent.click(moreBtn);
    expect(pmWaitCol.querySelectorAll('[data-live-session]')).toHaveLength(7);
    const collapseBtn = within(pmWaitCol).getByRole('button', { name: '收起' });
    expect(collapseBtn.getAttribute('aria-expanded')).toBe('true');
    fireEvent.click(collapseBtn);
    expect(pmWaitCol.querySelectorAll('[data-live-session]')).toHaveLength(5);
    expect(within(pmWaitCol).getByRole('button', { name: '还有 2' })).toBeTruthy();

    // Lane sections are named by Bot and Bot names truncate so 找你 is never pushed out.
    expect(screen.getByRole('region', { name: '产品经理' })).toBeTruthy();
    expect(screen.getByRole('region', { name: '首席安全官' })).toBeTruthy();
    const pmName = container.querySelector('[data-live-bot-name="pm"]') as HTMLElement;
    expect(pmName.className).toContain('truncate');
    expect(pmName.className).toContain('max-w-48');

    // Lane head asks trigger opens that Bot's 找你 list; cso has 0 asks so no trigger.
    const asksBtn = screen.getByRole('button', { name: /2 件找你/ });
    expect(asksBtn.className).toContain('press-surface');
    fireEvent.click(asksBtn);
    expect(onOpenList).toHaveBeenCalledWith('pm', asksBtn);
    expect(container.querySelector('[data-board-asks="cso"]')).toBeNull();
  });

  it('renders head-only lane with no empty grid for a Bot with zero Sessions today', () => {
    const vm = deriveBoard({
      bots: [makeBot('pm', '产品经理', '暂无会话'), makeBot('cso', '首席安全官', '安全收尾')],
      sessions: [],
      asks: [makeAsk('a1', 'pm', { when: 'today' })],
    });

    const { container } = render(<Board lanes={vm.lanes} counts={vm.counts} now={NOW} />);
    const pmLane = container.querySelector('[data-live-bot="pm"]') as HTMLElement;
    expect(pmLane.querySelector('[data-live-column]')).toBeNull();
    expect(within(pmLane).getByText('产品经理')).toBeTruthy();
    expect(within(pmLane).getByRole('button', { name: /1 件找你/ })).toBeTruthy();
    // All-empty desktop board has four zeros over head-only lanes and no extra empty sentence.
    expect(screen.queryByText('这一列现在没有会话')).toBeNull();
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

    // 0 stuck -> lands on `go`, NOT `stuck`, using aria-current="true" on the active cell.
    expect(vm.firstNonEmptyPhase).toBe('go');
    const goCell = container.querySelector('[data-live-count="go"]') as HTMLElement;
    expect(goCell.getAttribute('aria-current')).toBe('true');
    expect(goCell.getAttribute('aria-pressed')).toBeNull();
    expect(goCell.className).toContain('press-surface');
    expect(container.querySelector('[data-live-count="stuck"]')?.getAttribute('aria-current')).toBeNull();
    // Named lane sections in phone columns too.
    expect(container.querySelector('section[aria-label="产品经理"]')).toBeTruthy();
    // Empty `done` column is not in front, so it stays blank (no empty copy).
    expect(screen.queryByText('这一列现在没有会话')).toBeNull();

    // Phone folds every column at 5 per Bot with 「还有 2」 unfolding in place to all 7 cards.
    const waitCol = container.querySelector('[data-live-column="wait"]') as HTMLElement;
    expect(waitCol.querySelectorAll('[data-live-session]')).toHaveLength(5);
    const moreBtn = waitCol.querySelector('[data-board-more="pm:wait"]') as HTMLButtonElement;
    expect(moreBtn).toBeTruthy();
    expect(moreBtn.textContent).toBe('还有 2');
    expect(moreBtn.getAttribute('aria-expanded')).toBe('false');
    // Strip still counts and renders dots for all 7 waiting Sessions.
    const waitCell = container.querySelector('[data-live-count="wait"]') as HTMLElement;
    expect(waitCell.textContent).toContain('7');
    expect(waitCell.querySelectorAll('[data-live-dot-phase], [data-live-m^="dot:"]')).toHaveLength(7);

    // Unfold in place -> all 7 cards render and button becomes 「收起」; collapse returns to 5.
    fireEvent.click(moreBtn);
    expect(waitCol.querySelectorAll('[data-live-session]')).toHaveLength(7);
    expect(moreBtn.textContent).toBe('收起');
    expect(moreBtn.getAttribute('aria-expanded')).toBe('true');
    fireEvent.click(moreBtn);
    expect(waitCol.querySelectorAll('[data-live-session]')).toHaveLength(5);
    expect(moreBtn.textContent).toBe('还有 2');

    // Tap empty `stuck` cell -> now in front, shows 「这一列现在没有会话」.
    fireEvent.click(container.querySelector('[data-live-count="stuck"]')!);
    expect(
      container.querySelector('[data-live-count="stuck"]')?.getAttribute('aria-current'),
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
      container.querySelector('[data-live-count="go"]')?.getAttribute('aria-current'),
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
      container.querySelector('[data-live-count="wait"]')?.getAttribute('aria-current'),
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
      container.querySelector('[data-live-count="wait"]')?.getAttribute('aria-current'),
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
      container.querySelector('[data-live-count="stuck"]')?.getAttribute('aria-current'),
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
    expect(onOpenList).toHaveBeenCalledWith('pm', expect.any(HTMLButtonElement));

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

  it('shows a compact head in a phone column only where a Bot has a card, places an ask-only Bot with no card today ONCE in wait, omits idle Bots, and flattens Strip dots at 5+ Bots', () => {
    const fiveBots = [
      makeBot('b1', '伙伴一', '一线'),
      makeBot('b2', '伙伴二', '二线'),
      makeBot('b3', '伙伴三', '三线'),
      makeBot('b4', '伙伴四', '四线'),
      makeBot('b5', '伙伴五', '五线'),
    ];
    const vm = deriveBoard({
      bots: fiveBots,
      sessions: [makeSession('s1', 'b1', 'stuck', { title: '卡住任务', line: '被拦下' })],
      asks: [makeAsk('a_b2', 'b2', { when: 'today' })],
    });

    const { container } = render(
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

    // Column is capped at 448 px (`max-w-md`) for narrow desktop while keeping 85% basis on phone.
    const stuckCol = container.querySelector('[data-live-column="stuck"]') as HTMLElement;
    const goCol = container.querySelector('[data-live-column="go"]') as HTMLElement;
    const waitCol = container.querySelector('[data-live-column="wait"]') as HTMLElement;
    const doneCol = container.querySelector('[data-live-column="done"]') as HTMLElement;
    expect(stuckCol.className).toContain('max-w-md');

    // `stuck` holds ONLY `b1` (which has the stuck card), matching its count of 1.
    expect(
      Array.from(stuckCol.querySelectorAll<HTMLElement>('section[data-live-bot]')).map(
        (el) => el.dataset.liveBot,
      ),
    ).toEqual(['b1']);
    expect(goCol.querySelector('section[data-live-bot]')).toBeNull();
    expect(doneCol.querySelector('section[data-live-bot]')).toBeNull();

    // `b2` has asks and NO card anywhere today -> compact head ONCE in `wait` (等待中); b3-b5 omitted everywhere.
    const askOnly = waitCol.querySelector('[data-live-bot="b2"][data-live-asks-only="true"]');
    expect(askOnly).toBeTruthy();
    expect(within(askOnly as HTMLElement).getByRole('button', { name: /1 件找你/ })).toBeTruthy();
    expect(waitCol.querySelector('[data-live-bot="b3"]')).toBeNull();
    expect(container.querySelectorAll('section[data-live-bot="b2"]')).toHaveLength(1);

    // 5+ Bots flatten Strip cell into one 3-row-capped dot field (`max-h-6 overflow-hidden`).
    const stuckField = container.querySelector('[data-live-strip-field="stuck"]') as HTMLElement;
    expect(stuckField).toBeTruthy();
    expect(stuckField.className).toContain('max-h-6');
    expect(stuckField.className).toContain('overflow-hidden');
    expect(stuckField.querySelectorAll('[data-live-session]')).toHaveLength(1);
  });

  it('keeps phone heads only where a Bot has a card and places an ask-only Bot in lane order inside wait', () => {
    // `pm` has a card in `go` and an ask (NO card in `stuck`, NO card in `wait`).
    // `ops` has NO card today and 1 ask (placed ONCE in `wait`, ahead of `cso`).
    // `cso` has a card in `stuck`, a card in `wait`, and 1 ask.
    const vm = deriveBoard({
      bots: [
        makeBot('pm', '产品经理', '在带 2.5'),
        makeBot('ops', '运维', '值守'),
        makeBot('cso', '首席安全官', '安全收尾'),
      ],
      sessions: [
        makeSession('s_go', 'pm', 'go', { title: '搜索改造' }),
        makeSession('s_stuck', 'cso', 'stuck', { title: '隔离演练' }),
        makeSession('s_wait', 'cso', 'wait', { title: '密钥轮换', blocked: true }),
      ],
      asks: [
        makeAsk('a_pm', 'pm', { when: 'blocked' }),
        makeAsk('a_ops', 'ops', { when: 'today' }),
        makeAsk('a_cso', 'cso', { when: 'blocked' }),
      ],
    });

    const { container } = render(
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

    const readBots = (phase: string) =>
      Array.from(
        container.querySelectorAll<HTMLElement>(`[data-live-column="${phase}"] section[data-live-bot]`),
      ).map((el) => ({ bot: el.dataset.liveBot, askOnly: el.dataset.liveAsksOnly ?? null }));

    // `stuck` has only `cso`; `pm` (which has a card in `go`) does NOT show in `stuck`.
    expect(readBots('stuck')).toEqual([{ bot: 'cso', askOnly: null }]);
    // `go` has only `pm`, carrying its 「1 件找你」 there.
    expect(readBots('go')).toEqual([{ bot: 'pm', askOnly: null }]);
    expect(
      within(container.querySelector('[data-live-column="go"] [data-live-bot="pm"]') as HTMLElement).getByRole(
        'button',
        { name: /1 件找你/ },
      ),
    ).toBeTruthy();
    // `wait` has `ops` (ask-only, no card today) BEFORE `cso` (with card), preserving Bot order.
    expect(readBots('wait')).toEqual([
      { bot: 'ops', askOnly: 'true' },
      { bot: 'cso', askOnly: null },
    ]);
    expect(readBots('done')).toEqual([]);
  });

  it('appends a plus to lane head ask counts on desktop and phone when truncated is set (zh and en)', async () => {
    const vm = deriveBoard({
      bots: [makeBot('pm', '产品经理', '在带 2.5')],
      sessions: [makeSession('s_go', 'pm', 'go', { title: '搜索改造' })],
      asks: Array.from({ length: 12 }, (_, idx) =>
        makeAsk(`a_${idx}`, 'pm', { when: 'today', subject: `事项 ${idx}` }),
      ),
      asksTruncated: true,
    });

    const { rerender } = render(
      <>
        <Board lanes={vm.lanes} counts={vm.counts} now={NOW} />
        <BoardPhone
          lanes={vm.lanes}
          counts={vm.counts}
          botCount={vm.botCount}
          totalSessions={vm.totalSessions}
          firstNonEmptyPhase={vm.firstNonEmptyPhase}
          open
          now={NOW}
        />
      </>,
    );

    expect(screen.getAllByRole('button', { name: /12\+ 件找你/ })).toHaveLength(2);

    await i18n.changeLanguage('en');
    rerender(
      <>
        <Board lanes={vm.lanes} counts={vm.counts} now={NOW} />
        <BoardPhone
          lanes={vm.lanes}
          counts={vm.counts}
          botCount={vm.botCount}
          totalSessions={vm.totalSessions}
          firstNonEmptyPhase={vm.firstNonEmptyPhase}
          open
          now={NOW}
        />
      </>,
    );
    expect(screen.getAllByRole('button', { name: /12\+ for you/ })).toHaveLength(2);
    await i18n.changeLanguage('zh');
  });

  it('folds stuck and go at 5 cards per lane on both desktop and phone, unfolds/collapses in place, keeps stopped cards visible, and keeps all counts unchanged', () => {
    const sessions: BoardSession[] = [
      // 7 stuck cards (0 stopped) -> 5 shown + 还有 2
      ...Array.from({ length: 7 }, (_, i) =>
        makeSession(`st_${i}`, 'pm', 'stuck', { title: `卡住 ${i}`, line: '卡住了' }),
      ),
      // 9 working cards -> 5 shown + 还有 4
      ...Array.from({ length: 9 }, (_, i) =>
        makeSession(`go_${i}`, 'pm', 'go', { title: `推进 ${i}`, line: '在做' }),
      ),
      // 8 stopped + 2 plain in wait -> all 8 stopped shown + 还有 2
      ...Array.from({ length: 8 }, (_, i) =>
        makeSession(`w_stop_${i}`, 'pm', 'wait', { title: `停着等 ${i}`, blocked: true }),
      ),
      ...Array.from({ length: 2 }, (_, i) =>
        makeSession(`w_plain_${i}`, 'pm', 'wait', { title: `普通等待 ${i}` }),
      ),
    ];
    const vm = deriveBoard({
      bots: [makeBot('pm', '产品经理', '在带 2.5')],
      sessions,
      asks: [makeAsk('a_pm', 'pm', { when: 'blocked' })],
    });

    // Desktop board
    const { container: dContainer, unmount: unmountDesktop } = render(
      <Board lanes={vm.lanes} counts={vm.counts} now={NOW} />,
    );
    expect(dContainer.querySelector('[data-live-count="stuck"]')?.textContent).toContain('7');
    expect(dContainer.querySelector('[data-live-count="go"]')?.textContent).toContain('9');
    expect(dContainer.querySelector('[data-live-count="wait"]')?.textContent).toContain('10');

    const dStuckCol = dContainer.querySelector('[data-live-column="stuck"]') as HTMLElement;
    const dGoCol = dContainer.querySelector('[data-live-column="go"]') as HTMLElement;
    const dWaitCol = dContainer.querySelector('[data-live-column="wait"]') as HTMLElement;
    expect(dStuckCol.querySelectorAll('[data-live-session]')).toHaveLength(5);
    expect(dGoCol.querySelectorAll('[data-live-session]')).toHaveLength(5);
    expect(dWaitCol.querySelectorAll('[data-live-session]')).toHaveLength(8);

    const dGoMore = dGoCol.querySelector('[data-board-more="pm:go"]') as HTMLButtonElement;
    expect(dGoMore.textContent).toBe('还有 4');
    fireEvent.click(dGoMore);
    expect(dGoCol.querySelectorAll('[data-live-session]')).toHaveLength(9);
    expect(dGoMore.textContent).toBe('收起');
    fireEvent.click(dGoMore);
    expect(dGoCol.querySelectorAll('[data-live-session]')).toHaveLength(5);
    expect(dGoMore.textContent).toBe('还有 4');
    unmountDesktop();

    // Phone board
    const { container: pContainer } = render(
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
    // Strip counts and dots reflect all 7 / 9 / 10 cards.
    expect(pContainer.querySelector('[data-live-count="stuck"]')?.textContent).toContain('7');
    expect(pContainer.querySelector('[data-live-count="go"]')?.textContent).toContain('9');
    expect(pContainer.querySelector('[data-live-count="wait"]')?.textContent).toContain('10');
    expect(
      pContainer.querySelector('[data-live-count="go"]')?.querySelectorAll('[data-live-m^="dot:"]'),
    ).toHaveLength(9);

    const pStuckCol = pContainer.querySelector('[data-live-column="stuck"]') as HTMLElement;
    const pGoCol = pContainer.querySelector('[data-live-column="go"]') as HTMLElement;
    const pWaitCol = pContainer.querySelector('[data-live-column="wait"]') as HTMLElement;
    expect(pStuckCol.querySelectorAll('[data-live-session]')).toHaveLength(5);
    expect(pGoCol.querySelectorAll('[data-live-session]')).toHaveLength(5);
    expect(pWaitCol.querySelectorAll('[data-live-session]')).toHaveLength(8);

    // Compact head with 「1 件找你」 remains intact in the folded `go` column.
    expect(
      within(pGoCol.querySelector('[data-live-bot="pm"]') as HTMLElement).getByRole('button', {
        name: /1 件找你/,
      }),
    ).toBeTruthy();

    // Unfold & collapse `go` in place on phone without disturbing `stuck`.
    const pGoMore = pGoCol.querySelector('[data-board-more="pm:go"]') as HTMLButtonElement;
    expect(pGoMore.textContent).toBe('还有 4');
    fireEvent.click(pGoMore);
    expect(pGoCol.querySelectorAll('[data-live-session]')).toHaveLength(9);
    expect(pGoMore.textContent).toBe('收起');
    expect(pStuckCol.querySelectorAll('[data-live-session]')).toHaveLength(5);
    fireEvent.click(pGoMore);
    expect(pGoCol.querySelectorAll('[data-live-session]')).toHaveLength(5);
    expect(pGoMore.textContent).toBe('还有 4');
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

    // Open: Board visible, focus moves to board title, Glance mounted-but-invisible, tapping 「收起」 toggles open -> false.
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
    expect(document.activeElement).toBe(boardLayer.querySelector('[data-live-title]'));
    fireEvent.click(screen.getByRole('button', { name: '收起' }));
    expect(onOpenChange).toHaveBeenCalledWith(false);

    // Close: focus returns to the closed handle so it never drops to document.body.
    rerender(
      <LivePage
        glance={glance}
        board={board}
        open={false}
        onOpenChange={onOpenChange}
        now={NOW}
      />,
    );
    expect(document.activeElement).toBe(glanceLayer.querySelector('[data-live-handle="closed"]'));
  });

  it('switches desktop board to phone form below 900 px container width and resets app-shell scrollTop on close', () => {
    const bots = [makeBot('pm', '产品经理', '在带 2.5')];
    const sessions = [makeSession('s1', 'pm', 'go', { title: '搜索改造', line: '在做' })];
    const glance = deriveGlance({ bots, sessions, asks: [] });
    const board = deriveBoard({ bots, sessions, asks: [] });

    // Simulate a narrow desktop container (512 px board width, as at 840 px viewport with 248 px sidebar).
    const rectSpy = vi
      .spyOn(HTMLElement.prototype, 'getBoundingClientRect')
      .mockImplementation(function (this: HTMLElement) {
        if (this.hasAttribute('data-live-page')) {
          return { width: 512, height: 800, top: 0, left: 0, bottom: 800, right: 512, x: 0, y: 0, toJSON: () => {} };
        }
        return { width: 0, height: 0, top: 0, left: 0, bottom: 0, right: 0, x: 0, y: 0, toJSON: () => {} };
      });

    try {
      const { container, rerender } = render(
        <div id={APP_SHELL_SCROLL_ID} style={{ overflowY: 'auto' }}>
          <LivePage glance={glance} board={board} open onOpenChange={() => {}} now={NOW} />
        </div>,
      );

      const boardLayer = container.querySelector('[data-live-layer="board"]') as HTMLElement;
      expect(boardLayer.getAttribute('data-live-compact')).toBe('true');
      expect(boardLayer.querySelector('[data-live-board="phone"]')).toBeTruthy();
      expect(boardLayer.querySelector('[data-live-board="desktop"]')).toBeNull();

      // Scroll the app-shell container while desktop board is open, then close -> scrollTop resets to 0.
      const shell = container.querySelector(`#${APP_SHELL_SCROLL_ID}`) as HTMLElement;
      shell.scrollTop = 420;
      rerender(
        <div id={APP_SHELL_SCROLL_ID} style={{ overflowY: 'auto' }}>
          <LivePage glance={glance} board={board} open={false} onOpenChange={() => {}} now={NOW} />
        </div>,
      );
      expect(shell.scrollTop).toBe(0);
    } finally {
      rectSpy.mockRestore();
    }
  });

  it('mounts phone BoardPhone as a modal dialog above header/tab bar, makes shell siblings inert while open, and restores them on close', () => {
    const bots = [makeBot('pm', '产品经理', '在带 2.5')];
    const sessions = [makeSession('s1', 'pm', 'go', { title: '搜索改造', line: '在做' })];
    const glance = deriveGlance({ bots, sessions, asks: [] });
    const board = deriveBoard({ bots, sessions, asks: [] });
    const onOpenChange = vi.fn();

    const { container, rerender } = render(
      <div data-testid="app-shell">
        <header data-testid="mobile-header">Header</header>
        <main>
          <LivePage
            glance={glance}
            board={board}
            open
            phone
            onOpenChange={onOpenChange}
            now={NOW}
          />
        </main>
        <nav data-testid="mobile-tab-bar">Tabs</nav>
      </div>,
    );

    const boardLayer = container.querySelector('[data-live-layer="board"]') as HTMLElement;
    const glanceLayer = container.querySelector('[data-live-layer="glance"]') as HTMLElement;
    const header = screen.getByTestId('mobile-header') as HTMLElement;
    const tabBar = screen.getByTestId('mobile-tab-bar') as HTMLElement;

    expect(boardLayer.getAttribute('role')).toBe('dialog');
    expect(boardLayer.getAttribute('aria-modal')).toBe('true');
    expect(boardLayer.getAttribute('aria-label')).toBe('现场');
    expect(boardLayer.classList.contains('fixed')).toBe(true);
    expect(boardLayer.classList.contains('inset-0')).toBe(true);
    expect(boardLayer.classList.contains('invisible')).toBe(false);
    expect(glanceLayer.classList.contains('invisible')).toBe(true);
    expect(glanceLayer.classList.contains('hidden')).toBe(false);
    expect(boardLayer.querySelector('[data-live-board="phone"]')).toBeTruthy();
    expect(header.inert).toBe(true);
    expect(tabBar.inert).toBe(true);

    rerender(
      <div data-testid="app-shell">
        <header data-testid="mobile-header">Header</header>
        <main>
          <LivePage
            glance={glance}
            board={board}
            open={false}
            phone
            onOpenChange={onOpenChange}
            now={NOW}
          />
        </main>
        <nav data-testid="mobile-tab-bar">Tabs</nav>
      </div>,
    );
    expect(header.inert).toBe(false);
    expect(tabBar.inert).toBe(false);
    expect(boardLayer.getAttribute('role')).toBeNull();
  });

  it('restores focus to the visible phone N 件找你 trigger when the asks sheet closes', async () => {
    mockApiFetch.mockImplementation(async (url: string) => {
      if (url === '/api/board') {
        return jsonResponse({
          enabled: true,
          bots: [makeBot('pm', '产品经理', '在带 2.5')],
          sessions: [makeSession('ses_s1', 'pm', 'wait', { title: '安装包签名', blocked: true })],
        });
      }
      if (url === '/api/inbox/envelopes') {
        return jsonResponse({
          enabled: true,
          rows: [
            makeAsk('pm_1', 'pm', {
              session_id: 'ses_s1',
              when: 'blocked',
              subject: '安装包签名的密码改为保护档',
            }),
          ],
          truncated: false,
        });
      }
      return jsonResponse({ ok: true });
    });

    render(
      <MemoryRouter initialEntries={['/inbox']}>
        <InstanceAuthorizationContext.Provider
          value={{
            remote: false,
            instanceKind: null,
            instanceRole: 'owner',
            capabilities: OWNER_INSTANCE_CAPABILITIES,
            sessionWhiteboard: true,
          }}
        >
          <LiveBoardMount open phone onOpenChange={() => {}} />
        </InstanceAuthorizationContext.Provider>
      </MemoryRouter>,
    );

    const trigger = await screen.findByRole('button', { name: /1 件找你/ });
    fireEvent.click(trigger);
    await waitFor(() =>
      expect(screen.getByRole('dialog', { name: '产品经理 找你' })).toBeTruthy(),
    );

    // Press Escape to close the phone asks sheet -> focus returns to the visible trigger button.
    fireEvent.keyDown(document.activeElement ?? document, { key: 'Escape' });
    await waitFor(() =>
      expect(screen.queryByRole('dialog', { name: '产品经理 找你' })).toBeNull(),
    );
    expect(document.activeElement).toBe(trigger);
  });

  it('uses router history so Back closes the open board without leaving Inbox, pill close pops its entry, rapid toggles add no double entries, and stale state lands closed', async () => {
    const bots = [makeBot('pm', '产品经理', '在带 2.5')];
    const sessions = [makeSession('s1', 'pm', 'go', { title: '搜索改造', line: '在做' })];
    const glance = deriveGlance({ bots, sessions, asks: [] });
    const board = deriveBoard({ bots, sessions, asks: [] });

    function HistoryHarness() {
      const [open, setOpen] = React.useState(false);
      const navigate = useNavigate();
      return (
        <>
          <button type="button" data-testid="go-back" onClick={() => navigate(-1)}>
            Back
          </button>
          <LivePage glance={glance} board={board} open={open} onOpenChange={setOpen} now={NOW} />
        </>
      );
    }

    const { container } = render(
      <MemoryRouter
        initialEntries={[
          '/',
          { pathname: '/inbox', state: { __liveBoardToken: 'stale-reloaded-boot:1' } },
        ]}
        initialIndex={1}
      >
        <Routes>
          <Route path="/" element={<div data-testid="home-screen">Home</div>} />
          <Route path="/inbox" element={<HistoryHarness />} />
        </Routes>
      </MemoryRouter>,
    );

    // Reload / deep link with stale token lands closed.
    expect(container.querySelector('[data-live-page]')?.getAttribute('data-state')).toBe('closed');

    // Open -> Back closes board without leaving /inbox.
    fireEvent.click(screen.getByRole('button', { name: '展开' }));
    await waitFor(() =>
      expect(container.querySelector('[data-live-page]')?.getAttribute('data-state')).toBe('open'),
    );
    fireEvent.click(screen.getByTestId('go-back'));
    await waitFor(() =>
      expect(container.querySelector('[data-live-page]')?.getAttribute('data-state')).toBe('closed'),
    );
    expect(screen.queryByTestId('home-screen')).toBeNull();

    // Open -> rapid close by pill -> open -> close by pill leaves zero stale entries, so one Back leaves to `/`.
    fireEvent.click(screen.getByRole('button', { name: '展开' }));
    await waitFor(() =>
      expect(container.querySelector('[data-live-page]')?.getAttribute('data-state')).toBe('open'),
    );
    fireEvent.click(screen.getByRole('button', { name: '收起' }));
    await waitFor(() =>
      expect(container.querySelector('[data-live-page]')?.getAttribute('data-state')).toBe('closed'),
    );
    fireEvent.click(screen.getByRole('button', { name: '展开' }));
    await waitFor(() =>
      expect(container.querySelector('[data-live-page]')?.getAttribute('data-state')).toBe('open'),
    );
    fireEvent.click(screen.getByRole('button', { name: '收起' }));
    await waitFor(() =>
      expect(container.querySelector('[data-live-page]')?.getAttribute('data-state')).toBe('closed'),
    );

    fireEvent.click(screen.getByTestId('go-back'));
    await waitFor(() => expect(screen.getByTestId('home-screen')).toBeTruthy());
  });

  it('pops the board history entry when the board feed becomes empty while open', async () => {
    let feedEnabled = true;
    const refreshHandlers: (() => void)[] = [];
    mockConnectWorkbenchEvents.mockImplementation(
      (handlers: { onConnected?: () => void }) => {
        if (handlers.onConnected) refreshHandlers.push(handlers.onConnected);
        return () => {};
      },
    );
    mockApiFetch.mockImplementation(async (url: string) => {
      if (url === '/api/board') {
        return jsonResponse(
          feedEnabled
            ? {
                enabled: true,
                bots: [makeBot('pm', '产品经理', '在带 2.5')],
                sessions: [makeSession('ses_s1', 'pm', 'go', { title: '搜索改造' })],
              }
            : { enabled: true, bots: [makeBot('pm', '产品经理', '在带 2.5')], sessions: [] },
        );
      }
      if (url === '/api/inbox/envelopes') {
        return jsonResponse({ enabled: true, rows: [], truncated: false });
      }
      return jsonResponse({ ok: true });
    });

    function MountHarness() {
      const [open, setOpen] = React.useState(false);
      const navigate = useNavigate();
      return (
        <>
          <button type="button" data-testid="go-back" onClick={() => navigate(-1)}>
            Back
          </button>
          <LiveBoardMount open={open} onOpenChange={setOpen} />
        </>
      );
    }

    const { container } = render(
      <MemoryRouter initialEntries={['/', '/inbox']} initialIndex={1}>
        <InstanceAuthorizationContext.Provider
          value={{
            remote: false,
            instanceKind: null,
            instanceRole: 'owner',
            capabilities: OWNER_INSTANCE_CAPABILITIES,
            sessionWhiteboard: true,
          }}
        >
          <Routes>
            <Route path="/" element={<div data-testid="home-screen">Home</div>} />
            <Route path="/inbox" element={<MountHarness />} />
          </Routes>
        </InstanceAuthorizationContext.Provider>
      </MemoryRouter>,
    );

    const expandBtn = await screen.findByRole('button', { name: '展开' });
    fireEvent.click(expandBtn);
    await waitFor(() =>
      expect(container.querySelector('[data-live-page]')?.getAttribute('data-state')).toBe('open'),
    );

    // The stream's first connected edge is satisfied by the mount read; the next is a reconnect.
    refreshHandlers.forEach((fn) => fn());
    // Feed empties while board is open -> LiveBoardMount hides LivePage AND pops its history entry.
    feedEnabled = false;
    refreshHandlers.forEach((fn) => fn());
    await waitFor(() => expect(container.querySelector('[data-live-page]')).toBeNull());

    // A single Back leaves `/inbox` immediately (no stale board history entry left behind).
    fireEvent.click(screen.getByTestId('go-back'));
    await waitFor(() => expect(screen.getByTestId('home-screen')).toBeTruthy());
    mockConnectWorkbenchEvents.mockImplementation(() => () => {});
  });

  it('replaces the board history entry when opening a Session card so Back from Chat returns to Inbox and a second Back leaves Inbox', async () => {
    mockApiFetch.mockImplementation(async (url: string) => {
      if (url === '/api/board') {
        return jsonResponse({
          enabled: true,
          bots: [makeBot('pm', '产品经理', '在带 2.5')],
          sessions: [makeSession('ses_search', 'pm', 'go', { title: '搜索改造', line: '在做' })],
        });
      }
      if (url === '/api/inbox/envelopes') {
        return jsonResponse({ enabled: true, rows: [], truncated: false });
      }
      return jsonResponse({ ok: true });
    });

    function BackButton() {
      const navigate = useNavigate();
      return (
        <button type="button" data-testid="go-back" onClick={() => navigate(-1)}>
          Back
        </button>
      );
    }

    function InboxHarness() {
      const [open, setOpen] = React.useState(false);
      return (
        <>
          <BackButton />
          <LiveBoardMount open={open} onOpenChange={setOpen} />
        </>
      );
    }

    render(
      <MemoryRouter initialEntries={['/', '/inbox']} initialIndex={1}>
        <InstanceAuthorizationContext.Provider
          value={{
            remote: false,
            instanceKind: null,
            instanceRole: 'owner',
            capabilities: OWNER_INSTANCE_CAPABILITIES,
            sessionWhiteboard: true,
          }}
        >
          <Routes>
            <Route path="/" element={<div data-testid="home-screen">Home</div>} />
            <Route path="/inbox" element={<InboxHarness />} />
            <Route
              path="/chat/:sessionId"
              element={
                <>
                  <BackButton />
                  <RouteProbe />
                </>
              }
            />
          </Routes>
        </InstanceAuthorizationContext.Provider>
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '展开' }));
    const card = await screen.findByRole('button', { name: /搜索改造/ });
    fireEvent.click(card);
    const panel = await screen.findByRole('dialog', { name: '搜索改造' });
    fireEvent.click(within(panel).getByRole('button', { name: '去它的对话' }));
    await waitFor(() =>
      expect(screen.getByTestId('route-probe').textContent).toBe('/chat/ses_search'),
    );

    // First Back from Chat returns to closed Inbox.
    fireEvent.click(screen.getByTestId('go-back'));
    await waitFor(() => expect(screen.getByRole('button', { name: '展开' })).toBeTruthy());

    // Second Back leaves Inbox cleanly to `/` (no duplicate Inbox entry left behind).
    fireEvent.click(screen.getByTestId('go-back'));
    await waitFor(() => expect(screen.getByTestId('home-screen')).toBeTruthy());
  });

  it('arms boardReply location state when opening an ask row directly from Glance in LiveBoardMount (and from popover/phone sheet)', async () => {
    const replyAsk = makeAsk('ask_1', 'pm', {
      session_id: 'ses_signing',
      when: 'blocked',
      subject: '下周回归基线要补哪些平台？',
      revision: 'rev_ask_1',
    });
    const readAsk = makeAsk('ask_read', 'pm', {
      session_id: 'ses_signing',
      expects: 'read',
      subject: '顺便看一眼',
      revision: 'rev_read_1',
    });

    mockApiFetch.mockImplementation(async (url: string) => {
      if (url === '/api/board') {
        return jsonResponse({
          enabled: true,
          bots: [makeBot('pm', '产品经理', '在带 2.5')],
          sessions: [
            makeSession('ses_signing', 'pm', 'wait', {
              title: '安装包签名',
              blocked: true,
              asks_open: 1,
            }),
          ],
        });
      }
      if (url === '/api/inbox/envelopes') {
        return jsonResponse({ enabled: true, rows: [replyAsk, readAsk], truncated: false });
      }
      return jsonResponse({ ok: true });
    });

    function InboxHarness() {
      const [open, setOpen] = React.useState(false);
      return <LiveBoardMount open={open} onOpenChange={setOpen} />;
    }

    render(
      <MemoryRouter initialEntries={['/inbox']}>
        <InstanceAuthorizationContext.Provider
          value={{
            remote: false,
            instanceKind: null,
            instanceRole: 'owner',
            capabilities: OWNER_INSTANCE_CAPABILITIES,
            sessionWhiteboard: true,
          }}
        >
          <Routes>
            <Route path="/inbox" element={<InboxHarness />} />
            <Route path="/chat/:sessionId" element={<RouteProbe />} />
          </Routes>
        </InstanceAuthorizationContext.Provider>
      </MemoryRouter>,
    );

    const askButton = await screen.findByRole('button', { name: /下周回归基线要补哪些平台/ });
    fireEvent.click(askButton);

    await waitFor(() =>
      expect(screen.getByTestId('route-probe').textContent).toBe('/chat/ses_signing?msg=ask_1'),
    );
    expect(JSON.parse(screen.getByTestId('route-state').textContent ?? 'null')).toEqual({
      boardReply: {
        sessionId: 'ses_signing',
        messageId: 'ask_1',
        subject: '下周回归基线要补哪些平台？',
        revision: 'rev_ask_1',
      },
    });

    // Phone sheet path also arms the identical boardReply state, while expects=read does not.
    cleanup();
    render(
      <MemoryRouter initialEntries={['/inbox']}>
        <InstanceAuthorizationContext.Provider
          value={{
            remote: false,
            instanceKind: null,
            instanceRole: 'owner',
            capabilities: OWNER_INSTANCE_CAPABILITIES,
            sessionWhiteboard: true,
          }}
        >
          <Routes>
            <Route
              path="/inbox"
              element={<LiveBoardMount open phone onOpenChange={() => {}} />}
            />
            <Route path="/chat/:sessionId" element={<RouteProbe />} />
          </Routes>
        </InstanceAuthorizationContext.Provider>
      </MemoryRouter>,
    );

    const sheetTrigger = await screen.findByRole('button', { name: /1 件找你/ });
    fireEvent.click(sheetTrigger);
    const sheetAskRow = await screen.findByRole('button', { name: /下周回归基线要补哪些平台/ });
    fireEvent.click(sheetAskRow);

    await waitFor(() =>
      expect(screen.getByTestId('route-probe').textContent).toBe('/chat/ses_signing?msg=ask_1'),
    );
    expect(JSON.parse(screen.getByTestId('route-state').textContent ?? 'null')).toEqual({
      boardReply: {
        sessionId: 'ses_signing',
        messageId: 'ask_1',
        subject: '下周回归基线要补哪些平台？',
        revision: 'rev_ask_1',
      },
    });

    // Opening an expects=read row from the asks sheet does NOT arm boardReply.
    cleanup();
    render(
      <MemoryRouter initialEntries={['/inbox']}>
        <InstanceAuthorizationContext.Provider
          value={{
            remote: false,
            instanceKind: null,
            instanceRole: 'owner',
            capabilities: OWNER_INSTANCE_CAPABILITIES,
            sessionWhiteboard: true,
          }}
        >
          <Routes>
            <Route
              path="/inbox"
              element={<LiveBoardMount open phone onOpenChange={() => {}} />}
            />
            <Route path="/chat/:sessionId" element={<RouteProbe />} />
          </Routes>
        </InstanceAuthorizationContext.Provider>
      </MemoryRouter>,
    );

    const sheetTriggerForRead = await screen.findByRole('button', { name: /1 件找你/ });
    fireEvent.click(sheetTriggerForRead);
    const readRowBtn = await screen.findByRole('button', { name: /顺便看一眼/ });
    fireEvent.click(readRowBtn);
    await waitFor(() =>
      expect(screen.getByTestId('route-probe').textContent).toBe('/chat/ses_signing?msg=ask_read'),
    );
    expect(JSON.parse(screen.getByTestId('route-state').textContent ?? 'null')).toBeNull();
  });

  it('refreshes the board feed immediately after a local dismiss or undo from the asks list without waiting for SSE', async () => {
    let dismissed = false;
    let boardFetchCount = 0;
    const askRow = makeAsk('ask_audit', 'pm', {
      session_id: 'ses_audit',
      when: 'blocked',
      subject: '审计收尾确认',
      revision: 'rev_audit',
    });

    mockApiFetch.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url === '/api/board') {
        boardFetchCount += 1;
        return jsonResponse({
          enabled: true,
          bots: [makeBot('pm', '产品经理', '在带 2.5')],
          sessions: [
            makeSession('ses_audit', 'pm', dismissed ? 'done' : 'wait', {
              title: '审计',
              blocked: !dismissed,
              asks_open: dismissed ? 0 : 1,
            }),
          ],
        });
      }
      if (url === '/api/inbox/envelopes') {
        return jsonResponse({
          enabled: true,
          rows: dismissed ? [] : [askRow],
          truncated: false,
        });
      }
      if (url === '/api/inbox/envelopes/ask_audit/dismiss' && init?.method === 'POST') {
        dismissed = true;
        return jsonResponse({ ok: true });
      }
      if (url === '/api/inbox/envelopes/ask_audit/reopen' && init?.method === 'POST') {
        dismissed = false;
        return jsonResponse({ ok: true });
      }
      return jsonResponse({ ok: true });
    });

    function InboxHarness() {
      const [open, setOpen] = React.useState(true);
      return <LiveBoardMount open={open} onOpenChange={setOpen} phone={false} />;
    }

    const { container } = render(
      <MemoryRouter initialEntries={['/inbox']}>
        <InstanceAuthorizationContext.Provider
          value={{
            remote: false,
            instanceKind: null,
            instanceRole: 'owner',
            capabilities: OWNER_INSTANCE_CAPABILITIES,
            sessionWhiteboard: true,
          }}
        >
          <Routes>
            <Route path="/inbox" element={<InboxHarness />} />
          </Routes>
        </InstanceAuthorizationContext.Provider>
      </MemoryRouter>,
    );

    await waitFor(() =>
      expect(
        container.querySelector('[data-live-column="wait"] [data-live-card="ses_audit"]'),
      ).toBeTruthy(),
    );
    const fetchesBeforeDismiss = boardFetchCount;

    // Open the Bot's asks popover and dismiss the ask locally.
    fireEvent.click(screen.getByRole('button', { name: /1 件找你/ }));
    const clearBtn = await screen.findByRole('button', { name: /清掉/ });
    fireEvent.click(clearBtn);

    // Without any SSE event, the board feed refreshes immediately and moves `ses_audit` to `done`.
    await waitFor(() => expect(boardFetchCount).toBeGreaterThan(fetchesBeforeDismiss));
    await waitFor(() =>
      expect(
        container.querySelector('[data-live-column="done"] [data-live-card="ses_audit"]'),
      ).toBeTruthy(),
    );

    // Undo reopens the ask and refreshes the board feed back to `wait` immediately.
    const fetchesBeforeUndo = boardFetchCount;
    const undoBtn = await screen.findByRole('button', { name: '撤销' });
    fireEvent.click(undoBtn);
    await waitFor(() => expect(boardFetchCount).toBeGreaterThan(fetchesBeforeUndo));
    await waitFor(() =>
      expect(
        container.querySelector('[data-live-column="wait"] [data-live-card="ses_audit"]'),
      ).toBeTruthy(),
    );
  });

  it('lands closed immediately with zero plates (no closing morph flight) when Back interrupts a card-to-chat navigation', async () => {
    mockApiFetch.mockImplementation(async (url: string) => {
      if (url === '/api/board') {
        return jsonResponse({
          enabled: true,
          bots: [makeBot('pm', '产品经理', '在带 2.5')],
          sessions: [makeSession('ses_search', 'pm', 'go', { title: '搜索改造', line: '在做' })],
        });
      }
      if (url === '/api/inbox/envelopes') {
        return jsonResponse({ enabled: true, rows: [], truncated: false });
      }
      return jsonResponse({ ok: true });
    });

    // Keep the lazy Chat route suspended to simulate real React.lazy + startTransition
    // where InboxPage stays mounted while ChatPage loads and Back lands directly on /inbox.
    let resolveChat!: (mod: { default: React.ComponentType }) => void;
    const LazyChat = React.lazy(
      () =>
        new Promise<{ default: React.ComponentType }>((resolve) => {
          resolveChat = resolve;
        }),
    );

    function InboxHarness() {
      const [open, setOpen] = React.useState(false);
      const navigate = useNavigate();
      return (
        <>
          <button
            type="button"
            data-testid="go-back-transition"
            onClick={() => {
              React.startTransition(() => {
                navigate(-1);
              });
            }}
          >
            Back
          </button>
          <LiveBoardMount open={open} onOpenChange={setOpen} phone={false} />
        </>
      );
    }

    const rectSpy = vi
      .spyOn(Element.prototype, 'getBoundingClientRect')
      .mockReturnValue({
        x: 16,
        y: 120,
        left: 16,
        top: 120,
        right: 912,
        bottom: 520,
        width: 896,
        height: 400,
        toJSON: () => ({}),
      } as DOMRect);

    try {
      const { container } = render(
        <MotionPreferenceContext.Provider value={false}>
          <MemoryRouter initialEntries={['/inbox']}>
            <InstanceAuthorizationContext.Provider
              value={{
                remote: false,
                instanceKind: null,
                instanceRole: 'owner',
                capabilities: OWNER_INSTANCE_CAPABILITIES,
                sessionWhiteboard: true,
              }}
            >
              <React.Suspense fallback={null}>
                <Routes>
                  <Route path="/inbox" element={<InboxHarness />} />
                  <Route path="/chat/:sessionId" element={<LazyChat />} />
                </Routes>
              </React.Suspense>
            </InstanceAuthorizationContext.Provider>
          </MemoryRouter>
        </MotionPreferenceContext.Provider>,
      );

      const expandBtn = await screen.findByRole('button', { name: '展开' });
      const livePage = container.querySelector<HTMLElement>('[data-live-page]')!;

      // Open the board (with motion enabled) and let it settle at open.
      fireEvent.click(expandBtn);
      await waitFor(() => expect(livePage.getAttribute('data-state')).toBe('open'), {
        timeout: 4000,
      });

      // Open card panel, then click 「去它的对话」 -> starts lazy navigation to /chat/ses_search (suspended inside startTransition).
      const card = container.querySelector<HTMLElement>('[data-live-card="ses_search"]')!;
      fireEvent.click(card);
      const panel = await screen.findByRole('dialog', { name: '搜索改造' });
      const toChatBtn = within(panel).getByRole('button', { name: '去它的对话' });
      act(() => {
        React.startTransition(() => {
          fireEvent.click(toChatBtn);
        });
      });

      // Record every data-state and plate count transition once Back is pressed.
      const seenStates: string[] = [];
      let maxPlatesAfterBack = 0;
      const platesEl = container.querySelector<HTMLElement>('[data-live-plates]')!;
      const recordNow = () => {
        const st = livePage.getAttribute('data-state');
        if (st && seenStates[seenStates.length - 1] !== st) seenStates.push(st);
        maxPlatesAfterBack = Math.max(maxPlatesAfterBack, platesEl.children.length);
      };
      const observer = new MutationObserver(recordNow);
      observer.observe(livePage, { attributes: true, attributeFilter: ['data-state'] });
      observer.observe(platesEl, { childList: true });

      // Press Back while InboxPage is still mounted -> MUST snap closed at once (0 plates, never `morph`).
      fireEvent.click(screen.getByTestId('go-back-transition'));
      recordNow();

      await waitFor(() => expect(livePage.getAttribute('data-state')).toBe('closed'));
      observer.disconnect();
      expect(seenStates).not.toContain('morph');
      expect(maxPlatesAfterBack).toBe(0);
    } finally {
      resolveChat?.({ default: () => <div /> });
      rectSpy.mockRestore();
    }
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

    // Reopen and click a Session card -> opens its Session panel, then 「去它的对话」 navigates to chat.
    fireEvent.click(screen.getByRole('button', { name: '展开' }));
    fireEvent.click(screen.getByRole('button', { name: /搜索改造/ }));
    const panel = await screen.findByRole('dialog', { name: '搜索改造' });
    fireEvent.click(within(panel).getByRole('button', { name: '去它的对话' }));
    await waitFor(() =>
      expect(screen.getByTestId('route-probe').textContent).toBe('/chat/ses_search'),
    );
  });

  it('renders the 其他会话 lane on desktop and phone with matching counts, Bots-only title count, and opens 其他会话 找你 from lane head', async () => {
    mockApiFetch.mockImplementation(async (url: string) => {
      if (url === '/api/board') {
        return jsonResponse({
          enabled: true,
          bots: [makeBot('pm', '产品经理', '在带 2.5')],
          sessions: [
            makeSession('ses_pm_stuck', 'pm', 'stuck', { title: '隔离演练' }),
            makeSession('ses_pm_go', 'pm', 'go', { title: '搜索改造' }),
            {
              ...makeSession('ses_other_stuck', 'pm', 'stuck', { title: '构建流水线失败' }),
              lane_bot_handle: null,
              asks_open: 1,
            },
            {
              ...makeSession('ses_other_done', 'pm', 'done', { title: '整理十二月发票' }),
              lane_bot_handle: null,
            },
          ],
        });
      }
      if (url === '/api/inbox/envelopes') {
        return jsonResponse({
          enabled: true,
          rows: [
            {
              ...makeAsk('other_ask_1', 'pm', {
                session_id: 'ses_other_stuck',
                when: 'today',
                subject: '重跑失败的构建吗',
              }),
              lane_bot_handle: null,
              bot_handle: null,
              session_title: '构建流水线失败',
            },
          ],
          truncated: false,
        });
      }
      return jsonResponse({ ok: true });
    });

    const { container, unmount } = render(
      <MemoryRouter initialEntries={['/inbox']}>
        <InstanceAuthorizationContext.Provider
          value={{
            remote: false,
            instanceKind: null,
            instanceRole: 'owner',
            capabilities: OWNER_INSTANCE_CAPABILITIES,
            sessionWhiteboard: true,
          }}
        >
          <LiveBoardMount open phone={false} onOpenChange={() => {}} />
        </InstanceAuthorizationContext.Provider>
      </MemoryRouter>,
    );

    await waitFor(() => expect(screen.getByText('1 位伙伴 · 4 个会话')).toBeTruthy());
    // Both stuck Sessions (1 Bot + 1 null-lane) are counted in 卡住.
    const boardLayer = container.querySelector<HTMLElement>('[data-live-layer="board"]')!;
    expect(boardLayer.querySelector('[data-live-count="stuck"]')?.textContent).toContain('2');
    expect(boardLayer.querySelector('[data-live-count="done"]')?.textContent).toContain('1');

    const otherLane = boardLayer.querySelector<HTMLElement>(
      `[data-live-bot="${OTHER_SESSIONS_LANE_KEY}"]`,
    )!;
    expect(otherLane).not.toBeNull();
    expect(otherLane.querySelector('[data-live-bot-face]')).toBeNull();
    expect(otherLane.querySelector('[data-live-bot-sentence]')).toBeNull();
    expect(otherLane.querySelector('span[aria-hidden="true"].size-7')).not.toBeNull();
    const otherNameEl = otherLane.querySelector<HTMLElement>(
      `[data-live-bot-name="${OTHER_SESSIONS_LANE_KEY}"]`,
    )!;
    expect(otherNameEl.textContent).toBe('其他会话');
    expect(otherNameEl.className).toContain('text-scope-lead');
    expect(otherNameEl.className).toContain('font-semibold');
    expect(otherNameEl.className).toContain('text-muted');
    expect(otherLane.textContent).toContain('构建流水线失败');

    // Clicking 「1 件找你」 on 其他会话 opens the 「其他会话 找你」 list popover.
    const asksBtn = otherLane.querySelector<HTMLButtonElement>(
      `[data-board-asks="${OTHER_SESSIONS_LANE_KEY}"]`,
    )!;
    expect(asksBtn.textContent).toContain('1 件找你');
    fireEvent.click(asksBtn);
    await waitFor(() => expect(screen.getByText('其他会话 找你')).toBeTruthy());
    const asksList = document.querySelector<HTMLElement>('[data-asks-list]')!;
    expect(asksList.textContent).toContain('重跑失败的构建吗');
    unmount();

    // Phone board: no spacer on compact lane head, Strip counts include 其他会话, sheet opens cleanly.
    const phoneView = render(
      <MemoryRouter initialEntries={['/inbox']}>
        <InstanceAuthorizationContext.Provider
          value={{
            remote: false,
            instanceKind: null,
            instanceRole: 'owner',
            capabilities: OWNER_INSTANCE_CAPABILITIES,
            sessionWhiteboard: true,
          }}
        >
          <LiveBoardMount open phone onOpenChange={() => {}} />
        </InstanceAuthorizationContext.Provider>
      </MemoryRouter>,
    );

    await waitFor(() => expect(screen.getByText('1 位伙伴 · 4 个会话')).toBeTruthy());
    const phoneBoard = phoneView.container.querySelector<HTMLElement>('[data-live-board="phone"]')!;
    expect(phoneBoard.querySelector('[data-live-count="stuck"]')?.textContent).toContain('2');
    const phoneOtherGroup = phoneBoard.querySelector<HTMLElement>(
      `[data-live-column="stuck"] [data-live-bot="${OTHER_SESSIONS_LANE_KEY}"]`,
    )!;
    expect(phoneOtherGroup).not.toBeNull();
    expect(phoneOtherGroup.querySelector('span[aria-hidden="true"].size-7')).toBeNull();
    expect(phoneOtherGroup.querySelector('[data-live-bot-face]')).toBeNull();

    const phoneAsksBtn = phoneOtherGroup.querySelector<HTMLButtonElement>(
      `[data-board-asks="${OTHER_SESSIONS_LANE_KEY}"]`,
    )!;
    fireEvent.click(phoneAsksBtn);
    await waitFor(() =>
      expect(screen.getByRole('dialog', { name: '其他会话 找你' })).toBeTruthy(),
    );
  });

  it('counts the cards in the board title (not feed.total) and puts the plus on the title and on each column the feed cut (walk 3, problem 3)', async () => {
    mockApiFetch.mockImplementation(async (input: string) => {
      if (input === '/api/board') {
        return jsonResponse({
          enabled: true,
          total: 331,
          omitted: 4,
          truncated: true,
          omitted_by_state: { stuck: 0, go: 0, wait: 1, b: 2, done: 1 },
          bots: [makeBot('pm', '产品经理', '带队中')],
          sessions: [
            makeSession('lead_go', 'pm', 'go', {
              title: '主控任务',
              under: ['s', 'g', 'd'],
              under_total: 12,
              under_counts: { s: 1, g: 1, w: 0, d: 10 },
            }),
            makeSession('risen_wait', 'pm', 'wait', {
              title: '深层卡',
              dispatched_by_title: '主控任务',
              risen: true,
              blocked: true,
              asks_open: 1,
            }),
            // No title of its own: 「X 派出」 is its title, shown once.
            makeSession('risen_untitled', 'pm', 'go', {
              title: '',
              dispatched_by_title: '发布总控',
              risen: true,
            }),
          ],
        });
      }
      if (input === '/api/inbox/envelopes') {
        return jsonResponse({ enabled: true, rows: [], truncated: false });
      }
      return jsonResponse({});
    });

    const { container } = render(
      <MemoryRouter initialEntries={['/inbox']}>
        <InstanceAuthorizationContext.Provider
          value={{
            remote: false,
            instanceKind: null,
            instanceRole: 'owner',
            capabilities: OWNER_INSTANCE_CAPABILITIES,
            sessionWhiteboard: true,
          }}
        >
          <LiveBoardMount open phone={false} onOpenChange={() => {}} />
        </InstanceAuthorizationContext.Provider>
      </MemoryRouter>,
    );

    await waitFor(() => expect(screen.getByText('1 位伙伴 · 3+ 个会话')).toBeTruthy());
    const boardLayer = container.querySelector<HTMLElement>('[data-live-layer="board"]')!;
    expect(boardLayer.querySelector('[data-live-m="n:go"]')?.textContent).toBe('2');
    expect(boardLayer.querySelector('[data-live-m="n:wait"]')?.textContent).toBe('1+');
    expect(boardLayer.querySelector('[data-live-m="n:done"]')?.textContent).toBe('0+');
    expect(boardLayer.querySelector('[data-live-m="n:stuck"]')?.textContent).toBe('0');
    const untitled = boardLayer.querySelector<HTMLElement>('[data-live-card="risen_untitled"]')!;
    expect(untitled.querySelector('[data-live-card-title] .sr-only')?.textContent).toBe('发布总控 派出');
    expect(within(untitled).getAllByTitle('发布总控 派出')).toHaveLength(1);
    expect(untitled.textContent).not.toContain('risen_untitled');
    expect(
      within(boardLayer).getByRole('img', { name: '卡住 1，推进中 1，今天完成 10' }),
    ).toBeTruthy();
    expect(within(boardLayer).getByTitle('主控任务 派出')).toBeTruthy();
  });
});
