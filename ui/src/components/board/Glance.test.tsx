// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import { WorkbenchInboxContext, type InboxState } from '@/context/WorkbenchInboxContext';
import i18n from '@/i18n';
import { OTHER_SESSIONS_LANE_KEY, deriveGlance, type BoardBot, type BoardSession, type EnvelopeRow } from '@/lib/board';
import { clearLocalSnapshots } from '@/lib/localSnapshots';
import { OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';
import { InboxPage } from '@/components/workbench/InboxPage';

import { Glance } from './Glance';
import { GlanceMount } from './GlanceMount';

const mockApiFetch = vi.hoisted(() => vi.fn());
const mockSendSessionMessage = vi.hoisted(() => vi.fn());
const mockConnectWorkbenchEvents = vi.hoisted(() => vi.fn(() => () => {}));
let stableApiRef: {
  connectWorkbenchEvents: typeof mockConnectWorkbenchEvents;
  sendSessionMessage: typeof mockSendSessionMessage;
} | null = null;

vi.mock('@/lib/apiFetch', () => ({
  apiFetch: (...args: unknown[]) => mockApiFetch(...args),
}));

vi.mock('@/context/ApiContext', () => ({
  useApi: () =>
    stableApiRef ?? {
      connectWorkbenchEvents: mockConnectWorkbenchEvents,
      sendSessionMessage: mockSendSessionMessage,
    },
}));

vi.mock('@/context/BotsContext', () => ({
  useBots: () => ({
    enabled: true,
    bots: [],
    botForSession: () => undefined,
    botForHandle: (handle: string) =>
      handle === 'pm'
        ? { handle: 'pm', display_name: '产品经理', avatar: { kind: 'emoji', emoji: '🧭', hue: 42 }, session_id: 'ses_pm' }
        : handle === 'cso'
          ? { handle: 'cso', display_name: '首席安全官', avatar: { kind: 'emoji', emoji: '🛡️', hue: 200 }, session_id: 'ses_cso' }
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
  state: BoardSession['state'],
  blocked = false,
): BoardSession {
  return {
    session_id,
    title: session_id,
    lane_bot_handle,
    dispatched_by_title: null,
    state,
    state_source: 'system',
    state_at: new Date(NOW).toISOString(),
    line: null,
    waits_on: null,
    blocked,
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

describe('Glance view', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh');
    mockApiFetch.mockReset();
    mockSendSessionMessage.mockReset();
    mockConnectWorkbenchEvents.mockClear();
  });

  afterEach(async () => {
    cleanup();
    await i18n.changeLanguage('zh');
  });

  it('renders head, bots, null sentences omitted, wordless dots in column order, top 2 asks, tails, and no foot handle by default', () => {
    const vm = deriveGlance({
      bots: [
        makeBot('pm', '产品经理', '2.4 已发布；在带 2.5'),
        makeBot('cso', '首席安全官', null),
      ],
      sessions: [
        makeSession('s_stuck', 'pm', 'stuck'),
        makeSession('s_go', 'pm', 'go'),
        makeSession('s_wait_block', 'pm', 'wait', true),
        makeSession('s_done', 'pm', 'done'),
      ],
      asks: [
        makeAsk('a1', 'pm', { when: 'blocked', subject: '签名的密码改为保护档' }),
        makeAsk('a2', 'pm', { when: 'today', subject: '每周用量报告上不上 2.5' }),
        makeAsk('a3', 'pm', { when: 'whenever', subject: '更新公告写哪几项' }),
        makeAsk('a4', 'cso', { expects: 'read', subject: '外置盘腾出 170 GB' }),
      ],
    });

    const onOpenAsk = vi.fn();
    const onOpenList = vi.fn();

    const { container } = render(
      <Glance
        lanes={vm.lanes}
        allClear={vm.allClear}
        onOpenAsk={onOpenAsk}
        onOpenList={onOpenList}
      />,
    );

    expect(screen.getByText('现场')).toBeTruthy();
    expect(screen.queryByText('没有事找你')).toBeNull();
    expect(screen.getByText('2.4 已发布；在带 2.5')).toBeTruthy();
    expect(screen.getByText('签名的密码改为保护档')).toBeTruthy();
    expect(screen.getByText('每周用量报告上不上 2.5')).toBeTruthy();
    expect(screen.queryByText('更新公告写哪几项')).toBeNull();
    expect(screen.getByText('还有 1 件')).toBeTruthy();
    expect(screen.getByText('1 条看一眼')).toBeTruthy();

    // Never uses 等你 anywhere.
    expect(container.textContent).not.toContain('等你');

    // No foot handle unless onExpand is supplied.
    expect(container.querySelector('[data-glance-handle]')).toBeNull();
    expect(screen.queryByText('展开')).toBeNull();

    // Dot columns in exact order stuck -> go -> wait -> done, with warm dot on blocked session
    // and working pulse class on `go` dot only.
    const cols = Array.from(container.querySelectorAll('[data-dot-column]')).map((el) =>
      el.getAttribute('data-dot-column'),
    );
    expect(cols).toEqual(['stuck', 'go', 'wait', 'done']);
    const goDot = container.querySelector('[data-dot-column="go"] span') as HTMLElement;
    expect(goDot.className).toContain('live-dot-pulse');
    expect(goDot.style.animationDelay).toMatch(/^-\d+(\.\d+)?s$/);
    const warmDot = container.querySelector('[data-dot-column="wait"] span') as HTMLElement;
    expect(warmDot.getAttribute('data-phase')).toBe('blocked');
    expect(warmDot.className).not.toContain('live-dot-pulse');

    // Section uses aria-labelledby pointing to the h2 (no duplicate aria-label).
    const section = container.querySelector('[data-glance]')!;
    const heading = screen.getByRole('heading', { name: '现场' });
    expect(section.getAttribute('aria-label')).toBeNull();
    expect(section.getAttribute('aria-labelledby')).toBe(heading.id);

    // Each Bot strip is a named group so asks and tails carry their Bot context.
    const pmGroup = screen.getByRole('group', { name: '产品经理' });
    expect(within(pmGroup).getByText('签名的密码改为保护档')).toBeTruthy();
    expect(within(pmGroup).getByText('还有 1 件')).toBeTruthy();
    const csoGroup = screen.getByRole('group', { name: '首席安全官' });
    expect(within(csoGroup).getByText('1 条看一眼')).toBeTruthy();

    // DotField carries a concise screen-reader summary while individual dots stay wordless.
    const dotsImg = within(pmGroup).getByRole('img', {
      name: '卡住 1，推进中 1，等待中 1，今天完成 1，停着等 1',
    });
    expect(dotsImg.textContent).toBe('');

    // Clicking an ask line calls onOpenAsk; clicking a tail calls onOpenList.
    fireEvent.click(screen.getByText('签名的密码改为保护档'));
    expect(onOpenAsk).toHaveBeenCalledWith(expect.objectContaining({ kind: 'envelope', id: 'a1' }));
    fireEvent.click(screen.getByText('还有 1 件'));
    expect(onOpenList).toHaveBeenCalledWith('pm');
  });

  it('shows 没有事找你 on a quiet day and renders the optional foot handle only when onExpand is given', () => {
    const onExpand = vi.fn();
    const vm = deriveGlance({
      bots: [makeBot('pm', '产品经理', '一切正常')],
      sessions: [makeSession('s_go', 'pm', 'go')],
      asks: [],
    });

    render(<Glance lanes={vm.lanes} allClear={vm.allClear} onExpand={onExpand} />);
    expect(screen.getByText('没有事找你')).toBeTruthy();
    const handle = screen.getByRole('button', { name: '展开' });
    fireEvent.click(handle);
    expect(onExpand).toHaveBeenCalledTimes(1);
  });

  it('localizes the DotField screen-reader summary in English', async () => {
    await i18n.changeLanguage('en');
    const vm = deriveGlance({
      bots: [makeBot('pm', 'Product Manager', 'Running 2.5')],
      sessions: [
        makeSession('s_stuck', 'pm', 'stuck'),
        makeSession('s_go', 'pm', 'go'),
        makeSession('s_wait_block', 'pm', 'wait', true),
        makeSession('s_done', 'pm', 'done'),
      ],
      asks: [],
    });

    render(<Glance lanes={vm.lanes} allClear={vm.allClear} />);
    const pmGroup = screen.getByRole('group', { name: 'Product Manager' });
    expect(
      within(pmGroup).getByRole('img', {
        name: 'Stuck 1, Working 1, Waiting 1, Done today 1, Stopped 1',
      }),
    ).toBeTruthy();
  });

  it('adds a plus after every summary tail numeral when truncated is set (zh and en) and omits idle Bots', async () => {
    const bots = [
      makeBot('idle', '发布', '无活动'),
      makeBot('pm', '产品经理', '在带 2.5'),
      makeBot('cso', '首席安全官', '安全收尾'),
      makeBot('qa', '测试', '验收'),
    ];
    const sessions = [makeSession('s_pm', 'pm', 'go')];
    const asks = [
      makeAsk('p1', 'pm', { when: 'blocked', subject: '签名的密码改为保护档' }),
      makeAsk('p2', 'pm', { when: 'today', subject: '每周用量报告上不上 2.5' }),
      makeAsk('p3', 'pm', { when: 'whenever', subject: '更新公告写哪几项' }),
      makeAsk('c1', 'cso', { expects: 'read', subject: '外置盘腾出 170 GB' }),
      makeAsk('q1', 'qa', { answered_at: new Date(NOW - 30_000).toISOString(), subject: '已回事项' }),
    ];

    const vm = deriveGlance({ bots, sessions, asks, asksTruncated: true });
    const { container, rerender } = render(<Glance lanes={vm.lanes} allClear={vm.allClear} still />);

    // Idle Bot is absent from the summary.
    expect(container.querySelector('[data-glance-bot="idle"]')).toBeNull();
    expect(screen.getByText('还有 1+ 件')).toBeTruthy();
    expect(screen.getByText('1+ 条看一眼')).toBeTruthy();
    expect(screen.getByText('你回过 1+ 件')).toBeTruthy();

    await i18n.changeLanguage('en');
    rerender(<Glance lanes={vm.lanes} allClear={vm.allClear} still />);
    expect(screen.getByText('1+ more')).toBeTruthy();
    expect(screen.getByText('1+ worth a look')).toBeTruthy();
    expect(screen.getByText('1+ you replied to')).toBeTruthy();
  });
});

describe('GlanceMount interactive wiring', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh');
    stableApiRef = null;
    mockApiFetch.mockReset();
    mockSendSessionMessage.mockReset();
  });

  afterEach(() => {
    stableApiRef = null;
    cleanup();
  });

  it('opens an ask at /chat/<sid>?msg=<mid> and opens that Bot’s scoped 找你 list from the tail', async () => {
    mockApiFetch.mockImplementation(async (url: string) => {
      if (url === '/api/board') {
        return jsonResponse({
          enabled: true,
          bots: [
            makeBot('pm', '产品经理', '在带 2.5'),
            makeBot('cso', '首席安全官', '安全收尾'),
          ],
          sessions: [makeSession('ses_s1', 'pm', 'wait', true)],
        });
      }
      if (url === '/api/inbox/envelopes') {
        return jsonResponse({
          enabled: true,
          rows: [
            makeAsk('pm_1', 'pm', { session_id: 'ses_signing', when: 'blocked', subject: '签名的密码改为保护档' }),
            makeAsk('pm_2', 'pm', { when: 'today', subject: '每周用量报告上不上 2.5' }),
            makeAsk('pm_3', 'pm', { when: 'whenever', subject: '更新公告写哪几项' }),
            makeAsk('cso_1', 'cso', { when: 'blocked', subject: '密钥轮换给个时段' }),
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
          <Routes>
            <Route path="/inbox" element={<GlanceMount />} />
            <Route path="/chat/:sessionId" element={<RouteProbe />} />
          </Routes>
        </InstanceAuthorizationContext.Provider>
      </MemoryRouter>,
    );

    await waitFor(() => expect(screen.getByText('还有 1 件')).toBeTruthy());

    // Clicking 「还有 1 件」 opens pm's scoped 找你 list (shows pm_3, never cso_1).
    fireEvent.click(screen.getByText('还有 1 件'));
    await waitFor(() => expect(screen.getByText('产品经理 找你')).toBeTruthy());
    expect(screen.getByText('更新公告写哪几项')).toBeTruthy();
    expect(screen.queryByText('首席安全官 找你')).toBeNull();

    // Clicking an ask line navigates to /chat/<sid>?msg=<mid>.
    fireEvent.click(screen.getAllByText('签名的密码改为保护档')[0]!);
    await waitFor(() =>
      expect(screen.getByTestId('route-probe').textContent).toBe('/chat/ses_signing?msg=pm_1'),
    );
  });

  it('does not show 没有事找你 while /api/inbox/envelopes has failed or has not confirmed enabled', async () => {
    mockApiFetch.mockImplementation(async (url: string) => {
      if (url === '/api/board') {
        return jsonResponse({
          enabled: true,
          bots: [makeBot('pm', '产品经理', '在带 2.5')],
          sessions: [makeSession('ses_go', 'pm', 'go')],
        });
      }
      if (url === '/api/inbox/envelopes') {
        return jsonResponse({ error: 'unavailable' }, 503);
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
          <GlanceMount />
        </InstanceAuthorizationContext.Provider>
      </MemoryRouter>,
    );

    await waitFor(() => expect(screen.getByText('现场')).toBeTruthy());
    await waitFor(() =>
      expect(mockApiFetch.mock.calls.some(([url]) => url === '/api/inbox/envelopes')).toBe(true),
    );
    expect(screen.queryByText('没有事找你')).toBeNull();
  });

  it('keeps the open asks list and its Undo footer mounted when clearing the final ask with zero sessions', async () => {
    mockApiFetch.mockImplementation(async (url: string) => {
      if (url === '/api/board') {
        return jsonResponse({
          enabled: true,
          bots: [makeBot('pm', '产品经理', '在带 2.5')],
          sessions: [],
        });
      }
      if (url === '/api/inbox/envelopes') {
        return jsonResponse({
          enabled: true,
          rows: [
            makeAsk('pm_only', 'pm', {
              expects: 'read',
              subject: '2.5rc1 三个平台都已打包',
            }),
          ],
          truncated: false,
        });
      }
      return jsonResponse({ ok: true });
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
          <GlanceMount />
        </InstanceAuthorizationContext.Provider>
      </MemoryRouter>,
    );

    await waitFor(() => expect(screen.getByText('1 条看一眼')).toBeTruthy());

    // Open pm's list and clear the last remaining ask.
    fireEvent.click(screen.getByText('1 条看一眼'));
    await waitFor(() => expect(screen.getByText('产品经理 找你')).toBeTruthy());
    fireEvent.click(screen.getByRole('button', { name: '清掉' }));

    // The open list stays mounted with the Undo footer and a tail-height non-hidden anchor.
    await waitFor(() =>
      expect(document.querySelector('[data-asks-undo]')?.textContent).toContain(
        '清掉了「2.5rc1 三个平台都已打包」',
      ),
    );
    const anchor = container.querySelector('[data-glance-tail-anchor="pm"]') as HTMLElement;
    expect(anchor).toBeTruthy();
    expect(anchor.getAttribute('aria-hidden')).toBeNull();
    expect(anchor.className).toContain('h-10');

    fireEvent.click(screen.getByRole('button', { name: '撤销' }));
    await waitFor(() => expect(screen.getByText('2.5rc1 三个平台都已打包')).toBeTruthy());

    // Clearing again and closing the popover then hides the now-empty summary cleanly.
    fireEvent.click(screen.getByRole('button', { name: '清掉' }));
    await waitFor(() =>
      expect(document.querySelector('[data-asks-undo]')?.textContent).toContain(
        '清掉了「2.5rc1 三个平台都已打包」',
      ),
    );
    fireEvent.keyDown(document, { key: 'Escape' });
    await waitFor(() => expect(container.querySelector('[data-glance]')).toBeNull());
  });

  it('waits until both /api/board and /api/inbox/envelopes settle before mounting on cold load, and paints immediately from cache on return', async () => {
    stableApiRef = {
      connectWorkbenchEvents: mockConnectWorkbenchEvents,
      sendSessionMessage: mockSendSessionMessage,
    };

    let resolveEnvelopes!: (res: Response) => void;
    const pendingEnvelopes = new Promise<Response>((resolve) => {
      resolveEnvelopes = resolve;
    });

    mockApiFetch.mockImplementation(async (url: string) => {
      if (url === '/api/board') {
        return jsonResponse({
          enabled: true,
          bots: [makeBot('pm', '产品经理', '在带 2.5')],
          sessions: [makeSession('ses_go', 'pm', 'go')],
        });
      }
      if (url === '/api/inbox/envelopes') {
        return pendingEnvelopes;
      }
      return jsonResponse({ ok: true });
    });

    const mountGlance = () =>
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
            <GlanceMount />
          </InstanceAuthorizationContext.Provider>
        </MemoryRouter>,
      );

    const first = mountGlance();
    await waitFor(() =>
      expect(mockApiFetch.mock.calls.some(([url]) => url === '/api/board')).toBe(true),
    );
    // Board settled, envelopes still in flight: sheet must stay hidden to avoid double pop-in.
    expect(first.container.querySelector('[data-glance]')).toBeNull();

    // Once envelopes resolves, the sheet mounts at its final height with its ask line.
    resolveEnvelopes(
      jsonResponse({
        enabled: true,
        rows: [makeAsk('pm_1', 'pm', { when: 'blocked', subject: '签名的密码改为保护档' })],
        truncated: false,
      }),
    );
    await waitFor(() => expect(screen.getByText('签名的密码改为保护档')).toBeTruthy());
    first.unmount();

    // Returning to the Inbox: new fetches are still pending, yet the cached snapshot paints immediately.
    mockApiFetch.mockImplementation(() => new Promise<Response>(() => {}));
    const second = mountGlance();
    expect(second.container.querySelector('[data-glance]')).toBeTruthy();
    expect(screen.getByText('签名的密码改为保护档')).toBeTruthy();
    second.unmount();

    // Global authorization invalidation while unmounted voids both caches so returning does NOT
    // flash previously accessible subjects or board data.
    await clearLocalSnapshots();
    const third = mountGlance();
    expect(third.container.querySelector('[data-glance]')).toBeNull();
    expect(screen.queryByText('签名的密码改为保护档')).toBeNull();
  });
});

describe('InboxPage mount gating', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh');
    mockApiFetch.mockReset();
    mockConnectWorkbenchEvents.mockClear();
  });

  afterEach(() => {
    cleanup();
  });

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
            <InboxPage onOpenSearch={() => {}} />
          </WorkbenchInboxContext.Provider>
        </InstanceAuthorizationContext.Provider>
      </MemoryRouter>,
    );
  }

  it('makes ZERO requests and leaves the Inbox DOM unchanged when session-whiteboard is off', () => {
    const { container } = renderInbox(false);
    expect(mockApiFetch).not.toHaveBeenCalled();
    expect(mockConnectWorkbenchEvents).not.toHaveBeenCalled();
    expect(container.querySelector('[data-glance]')).toBeNull();
    expect(screen.queryByText('现场')).toBeNull();
  });

  it('renders no summary when session-whiteboard is on but GET /api/board returns 404', async () => {
    mockApiFetch.mockImplementation(async () => jsonResponse({ error: 'not_found' }, 404));
    const { container } = renderInbox(true);
    await waitFor(() =>
      expect(mockApiFetch.mock.calls.some(([url]) => url === '/api/board')).toBe(true),
    );
    expect(container.querySelector('[data-glance]')).toBeNull();
  });

  it('mounts Glance at the top of Inbox above mobile search when session-whiteboard and E4 are active', async () => {
    mockApiFetch.mockImplementation(async (url: string) => {
      if (url === '/api/board') {
        return jsonResponse({
          enabled: true,
          bots: [makeBot('pm', '产品经理', '在带 2.5')],
          sessions: [makeSession('s1', 'pm', 'go')],
        });
      }
      if (url === '/api/inbox/envelopes') {
        return jsonResponse({ enabled: true, rows: [], truncated: false });
      }
      return jsonResponse({ ok: true });
    });

    const { container } = renderInbox(true);
    await waitFor(() => expect(container.querySelector('[data-glance]')).toBeTruthy());

    const glance = container.querySelector('[data-glance]')!;
    const searchBtn = screen.getByRole('button', { name: /搜索/ });
    // Glance precedes the mobile search button in DOM order.
    expect(
      Boolean(glance.compareDocumentPosition(searchBtn) & Node.DOCUMENT_POSITION_FOLLOWING),
    ).toBe(true);
  });

  it('renders the 其他会话 strip last with a 30 px desktop spacer, no phone spacer, muted semibold name, dots, and null-lane asks', async () => {
    const bots = [makeBot('pm', '产品经理', '在带 2.5')];
    const sessions: BoardSession[] = [
      makeSession('pm_go', 'pm', 'go'),
      { ...makeSession('other_stuck', 'pm', 'stuck'), lane_bot_handle: null, title: '构建失败' },
      { ...makeSession('other_go', 'pm', 'go'), lane_bot_handle: null, title: '给域名续费' },
    ];
    const asks: EnvelopeRow[] = [
      {
        ...makeAsk('other_1', 'pm', { when: 'blocked', subject: '确认生产部署窗口' }),
        lane_bot_handle: null,
        bot_handle: null,
        session_id: 'other_stuck',
        session_title: '构建失败',
      },
      {
        ...makeAsk('other_2', 'pm', { when: 'today', subject: '是否清理旧备份' }),
        lane_bot_handle: null,
        bot_handle: null,
        session_id: 'other_go',
        session_title: '给域名续费',
      },
      {
        ...makeAsk('other_3', 'pm', { when: 'whenever', subject: '下周复盘议题' }),
        lane_bot_handle: null,
        bot_handle: null,
        session_id: 'other_go',
        session_title: '给域名续费',
      },
    ];

    const vm = deriveGlance({ bots, sessions, asks, otherName: '其他会话' });
    const { container, rerender } = render(
      <Glance lanes={vm.lanes} allClear={vm.allClear} phone={false} still />,
    );

    const strips = Array.from(container.querySelectorAll<HTMLElement>('[data-glance-bot]'));
    expect(strips.map((el) => el.dataset.glanceBot)).toEqual(['pm', OTHER_SESSIONS_LANE_KEY]);

    const otherStrip = strips[1]!;
    expect(otherStrip.querySelector('[data-live-bot-face]')).toBeNull();
    expect(otherStrip.querySelector('[data-live-bot-sentence]')).toBeNull();
    // Desktop has an empty 30 px (size-7.5) aria-hidden spacer aligning the name with Bots.
    const spacer = otherStrip.querySelector('span[aria-hidden="true"].size-7\\.5');
    expect(spacer).not.toBeNull();
    const otherNameEl = otherStrip.querySelector<HTMLElement>(
      `[data-live-bot-name="${OTHER_SESSIONS_LANE_KEY}"]`,
    )!;
    expect(otherNameEl.textContent).toBe('其他会话');
    expect(otherNameEl.className).toContain('text-scope-lead');
    expect(otherNameEl.className).toContain('font-semibold');
    expect(otherNameEl.className).toContain('text-muted');
    expect(otherStrip.querySelectorAll('[data-live-dot-phase]')).toHaveLength(2);
    expect(otherStrip.textContent).toContain('确认生产部署窗口');
    expect(otherStrip.textContent).toContain('是否清理旧备份');
    expect(otherStrip.textContent).toContain('还有 1 件');

    // Phone omits the 30 px spacer so the name sits at the strip's left edge.
    rerender(<Glance lanes={vm.lanes} allClear={vm.allClear} phone still />);
    const phoneOtherStrip = container.querySelector<HTMLElement>(
      `[data-glance-bot="${OTHER_SESSIONS_LANE_KEY}"]`,
    )!;
    expect(phoneOtherStrip.querySelector('span[aria-hidden="true"].size-7\\.5')).toBeNull();
    expect(
      phoneOtherStrip.querySelector(`[data-live-bot-name="${OTHER_SESSIONS_LANE_KEY}"]`)?.textContent,
    ).toBe('其他会话');

    // English catalog renders "Other Sessions" when otherName is resolved from i18n.
    await i18n.changeLanguage('en');
    const vmEn = deriveGlance({ bots, sessions, asks });
    rerender(<Glance lanes={vmEn.lanes} allClear={vmEn.allClear} phone={false} still />);
    expect(
      container.querySelector(`[data-live-bot-name="${OTHER_SESSIONS_LANE_KEY}"]`)?.textContent,
    ).toBe('Other Sessions');
    await i18n.changeLanguage('zh');
  });
});
