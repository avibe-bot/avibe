// @vitest-environment jsdom
import * as React from 'react';
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import i18n from '@/i18n';
import enCatalog from '@/i18n/en.json';
import zhCatalog from '@/i18n/zh.json';
import {
  MAX_ROW_DOTS_RENDERED,
  orderAndFoldDispatches,
  type BoardBot,
  type BoardPhase,
  type BoardSession,
  type EnvelopeRow,
  type SessionDispatchRow,
} from '@/lib/board';
import { MotionPreferenceContext } from '@/lib/motion';
import { OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';

import { LiveBoardMount } from './LivePage';
import { useSessionTitleWords } from './glanceHelpers';
import { SessionPanel, SessionPanelContainer } from './SessionPanel';

const mockApiFetch = vi.hoisted(() => vi.fn());
const mockConnectWorkbenchEvents = vi.hoisted(() => vi.fn(() => () => {}));

vi.mock('@/lib/apiFetch', () => ({
  apiFetch: (...args: unknown[]) => mockApiFetch(...args),
}));

vi.mock('@/context/ApiContext', () => ({
  useApi: () => ({
    connectWorkbenchEvents: mockConnectWorkbenchEvents,
  }),
}));

const PM_BOT = vi.hoisted(() => ({
  handle: 'pm',
  display_name: '产品经理',
  avatar: { kind: 'emoji', emoji: '🧭', hue: 42 },
  session_id: 'ses_pm',
}));

vi.mock('@/context/BotsContext', () => ({
  useBots: () => ({
    enabled: true,
    bots: [],
    botForSession: (sessionId: string) => (sessionId === PM_BOT.session_id ? PM_BOT : undefined),
    botForHandle: (handle: string) => (handle === PM_BOT.handle ? PM_BOT : undefined),
    displayName: (bot: { display_name?: string; handle: string }) => bot.display_name ?? bot.handle,
  }),
}));

const NOW = Date.UTC(2026, 11, 21, 9, 30, 0);
const minsAgo = (minutes: number) => new Date(NOW - minutes * 60_000).toISOString();

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function makeDispatchRow(
  session_id: string,
  title: string,
  state: BoardPhase,
  overrides: Partial<SessionDispatchRow> = {},
): SessionDispatchRow {
  return {
    session_id,
    title,
    state,
    state_at: minsAgo(5),
    line: null,
    asks_open: 0,
    blocked: false,
    under: [],
    under_total: 0,
    under_counts: { s: 0, g: 0, w: 0, d: 0 },
    ...overrides,
  };
}

function RouteAndBackProbe() {
  const loc = useLocation();
  const navigate = useNavigate();
  return (
    <>
      <div data-testid="route-probe">{`${loc.pathname}${loc.search}`}</div>
      <button type="button" data-testid="browser-back" onClick={() => navigate(-1)}>
        Back
      </button>
    </>
  );
}

let principalSeq = 0;

function renderLiveBoard(options: { phone?: boolean; initialOpen?: boolean } = {}) {
  const { phone = false, initialOpen = true } = options;
  const principal = `panel-test-${++principalSeq}`;
  function Harness() {
    const [open, setOpen] = React.useState(initialOpen);
    return (
      <>
        <RouteAndBackProbe />
        <LiveBoardMount open={open} onOpenChange={setOpen} enabled phone={phone} still />
      </>
    );
  }
  return render(
    <MotionPreferenceContext.Provider value={{ reduced: true, setReduced: () => {} }}>
      <InstanceAuthorizationContext.Provider
        value={{
          remote: false,
          instanceKind: null,
          instanceRole: 'owner',
          capabilities: OWNER_INSTANCE_CAPABILITIES,
          sessionWhiteboard: true,
          readerPrincipal: principal,
        }}
      >
        <MemoryRouter initialEntries={['/home', '/inbox']}>
          <Routes>
            <Route path="/home" element={<RouteAndBackProbe />} />
            <Route path="/inbox" element={<Harness />} />
            <Route path="/chat/:sessionId" element={<RouteAndBackProbe />} />
          </Routes>
        </MemoryRouter>
      </InstanceAuthorizationContext.Provider>
    </MotionPreferenceContext.Provider>,
  );
}

const BOTS: BoardBot[] = [{ handle: 'pm', name: '产品经理', sentence: '在带 2.5 发布' }];

const SESSIONS: BoardSession[] = [
  {
    session_id: 'ses_lead',
    title: '发布负责人',
    lane_bot_handle: 'pm',
    dispatched_by_title: null,
    state: 'go',
    state_source: 'digest',
    state_at: minsAgo(2),
    line: '统筹 2.5 列车与三轮审读',
    waits_on: null,
    blocked: false,
    asks_open: 0,
  },
  {
    session_id: 'ses_risen',
    title: '安装包签名',
    lane_bot_handle: 'pm',
    dispatched_by_session_id: 'ses_lead',
    dispatched_by_title: '发布负责人',
    state: 'wait',
    state_source: 'digest',
    state_at: minsAgo(30),
    line: '签名流程已跑通，等密钥档位变更',
    waits_on: null,
    blocked: true,
    asks_open: 1,
  },
  {
    session_id: 'ses_other',
    title: '搜索改造',
    lane_bot_handle: 'pm',
    dispatched_by_title: null,
    state: 'stuck',
    state_source: 'digest',
    state_at: minsAgo(15),
    line: '索引重建中断',
    waits_on: '磁盘空间门禁',
    blocked: false,
    asks_open: 0,
  },
];

const ASKS: EnvelopeRow[] = [
  {
    message_id: 'msg_sign_1',
    session_id: 'ses_risen',
    session_title: '安装包签名',
    lane_bot_handle: 'pm',
    bot_handle: null,
    dispatched_by_session_id: 'ses_lead',
    dispatched_by_title: '发布负责人',
    subject: '把签名密码改为保护档',
    expects: 'reply',
    when: 'blocked',
    created_at: minsAgo(30),
    answered_at: null,
    buttons: [],
    chosen: null,
  },
];

describe('orderAndFoldDispatches', () => {
  it('orders stuck, go, wait (blocked first), then 5 latest finished and reports total overflow', () => {
    const rows: SessionDispatchRow[] = [
      makeDispatchRow('d1', 'Done 1', 'done'),
      makeDispatchRow('w_normal', 'Wait Normal', 'wait'),
      makeDispatchRow('g1', 'Go 1', 'go'),
      makeDispatchRow('d2', 'Done 2', 'done'),
      makeDispatchRow('w_blocked', 'Wait Blocked', 'wait', { blocked: true }),
      makeDispatchRow('s1', 'Stuck 1', 'stuck'),
      makeDispatchRow('d3', 'Done 3', 'done'),
      makeDispatchRow('d4', 'Done 4', 'done'),
      makeDispatchRow('d5', 'Done 5', 'done'),
      makeDispatchRow('d6', 'Done 6', 'done'),
    ];
    const ordered = orderAndFoldDispatches(rows, 2, 5);
    expect(ordered.unfinished.map((r) => r.session_id)).toEqual([
      's1',
      'g1',
      'w_blocked',
      'w_normal',
    ]);
    expect(ordered.shownFinished.map((r) => r.session_id)).toEqual(['d1', 'd2', 'd3', 'd4', 'd5']);
    expect(ordered.localOverflow).toBe(1);
    expect(ordered.totalOverflow).toBe(3);
  });
});

describe('SessionPanel i18n catalog coverage', () => {
  it('defines all live.panel.* keys in both zh and en catalogs', () => {
    const zhPanel = (zhCatalog.live as Record<string, unknown>).panel as Record<string, string>;
    const enPanel = (enCatalog.live as Record<string, unknown>).panel as Record<string, string>;
    const requiredKeys = ['wrote', 'doing', 'stuckAt', 'finds', 'dispatched', 'toChat', 'close'];
    for (const key of requiredKeys) {
      expect(typeof zhPanel[key]).toBe('string');
      expect(zhPanel[key].trim().length).toBeGreaterThan(0);
      expect(typeof enPanel[key]).toBe('string');
      expect(enPanel[key].trim().length).toBeGreaterThan(0);
    }
    expect(zhPanel.dispatched).toBe('它派出的');
    expect(enPanel.dispatched).toBe('What it started');
    expect(enPanel.stuckAt).toBe('Stuck on');
    expect(zhPanel.wrote).toBe('{{age}}写的');
    expect(enPanel.wrote).toBe('it wrote this {{age}}');
  });
});

describe('SessionPanel desktop & phone interactions', () => {
  beforeEach(async () => {
    mockApiFetch.mockReset();
    mockConnectWorkbenchEvents.mockClear();
    await i18n.changeLanguage('zh');
  });

  afterEach(() => {
    cleanup();
  });

  it('opens from a card with mint outline, moves focus in, closes on Esc with focus return, and enforces one panel at a time', async () => {
    mockApiFetch.mockImplementation(async (url: string) => {
      if (url === '/api/board') {
        return jsonResponse({ enabled: true, bots: BOTS, sessions: SESSIONS });
      }
      if (url === '/api/inbox/envelopes') {
        return jsonResponse({ enabled: true, rows: ASKS, truncated: false });
      }
      if (url === '/api/board/sessions/ses_lead/dispatches') {
        return jsonResponse({
          line: '统筹 2.5 列车与三轮审读',
          finished_more: 1,
          truncated: false,
          rows: [
            makeDispatchRow('ses_c1', 'PR C12 摘要规则', 'go', {
              under: ['g', 'd', 'd'],
              under_total: 3,
              under_counts: { s: 0, g: 1, w: 0, d: 2 },
            }),
            makeDispatchRow('ses_c2', '历史记录走查', 'done'),
          ],
        });
      }
      if (url === '/api/board/sessions/ses_other/dispatches') {
        return jsonResponse({ error: 'not_found' }, 404);
      }
      return jsonResponse({ error: 'not_found' }, 404);
    });

    const { container } = renderLiveBoard({ phone: false });
    await waitFor(() =>
      expect(container.querySelector('[data-live-card="ses_lead"]')).toBeTruthy(),
    );

    // Zero dispatches calls while the panel is closed.
    expect(
      mockApiFetch.mock.calls.some(([url]) => String(url).includes('/dispatches')),
    ).toBe(false);

    const leadCard = container.querySelector<HTMLButtonElement>('[data-live-card="ses_lead"]')!;
    expect(leadCard.tagName).toBe('BUTTON');

    // Open card -> opens non-modal dialog named by Session title (does not navigate).
    fireEvent.click(leadCard);
    const dialog = await screen.findByRole('dialog', { name: '发布负责人' });
    expect(dialog.getAttribute('aria-modal')).toBe('false');
    expect(screen.getByTestId('route-probe').textContent).toBe('/inbox');
    expect(leadCard.getAttribute('data-selected')).toBe('true');
    expect(leadCard.className).toContain('shadow-live-card-open');
    expect(document.activeElement).toBe(dialog);

    // No 「问它一句」 composer field in read-only first cut.
    expect(dialog.textContent).not.toContain('问它一句');
    expect(dialog.querySelector('input, textarea')).toBeNull();

    // Dispatches render as a list with buttons; the one finished Session the server kept back is
    // said once, muted, with no fold control that does nothing.
    const list = await within(dialog).findByRole('list', { name: '它派出的' });
    const rowButton = within(list).getByRole('button', { name: /PR C12 摘要规则/ });
    expect(rowButton).toBeTruthy();
    expect(within(dialog).getByText('更早的没有列出')).toBeTruthy();
    expect(within(dialog).queryByText('还有 1')).toBeNull();
    expect(dialog.querySelector('[data-live-panel-more]')).toBeNull();
    expect(within(rowButton).getByText('PR C12 摘要规则')).toBeTruthy();
    expect(rowButton.querySelector('[data-live-row-dots]')).toBeTruthy();

    // Opening a second card replaces the panel (one panel at a time) and moves the mint outline.
    const otherCard = container.querySelector<HTMLButtonElement>('[data-live-card="ses_other"]')!;
    fireEvent.click(otherCard);
    const secondDialog = await screen.findByRole('dialog', { name: '搜索改造' });
    expect(screen.getAllByRole('dialog')).toHaveLength(1);
    expect(leadCard.getAttribute('data-selected')).toBeNull();
    expect(otherCard.getAttribute('data-selected')).toBe('true');

    // 404 fallback on ses_other: shows own words (在做 + 停在哪) and 「去它的对话」 only, no 「它派出的」 list.
    await waitFor(() =>
      expect(mockApiFetch).toHaveBeenCalledWith(
        '/api/board/sessions/ses_other/dispatches',
        expect.anything(),
      ),
    );
    expect(within(secondDialog).getByText('索引重建中断')).toBeTruthy();
    expect(within(secondDialog).getByText('停在哪')).toBeTruthy();
    expect(within(secondDialog).getByText('磁盘空间门禁')).toBeTruthy();
    expect(within(secondDialog).queryByRole('list')).toBeNull();
    expect(within(secondDialog).getByRole('button', { name: '去它的对话' })).toBeTruthy();

    // Esc closes the panel and returns focus to the card that opened it.
    fireEvent.keyDown(secondDialog, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(otherCard.getAttribute('data-selected')).toBeNull();
    expect(document.activeElement).toBe(otherCard);

    // Native button card supports keyboard activation (Enter / Space) and close button returns focus.
    expect(otherCard.getAttribute('type')).toBe('button');
    expect(otherCard.getAttribute('aria-haspopup')).toBe('dialog');
    expect(otherCard.getAttribute('aria-expanded')).toBe('false');
    fireEvent.click(otherCard);
    const reopened = await screen.findByRole('dialog', { name: '搜索改造' });
    expect(otherCard.getAttribute('aria-expanded')).toBe('true');
    fireEvent.click(within(reopened).getByRole('button', { name: '关闭' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(document.activeElement).toBe(otherCard);
  });

  it('opens a dispatch row in the same panel, navigates back via header parent link and system Back, and opens chat without ?msg', async () => {
    mockApiFetch.mockImplementation(async (url: string) => {
      if (url === '/api/board') {
        return jsonResponse({ enabled: true, bots: BOTS, sessions: SESSIONS });
      }
      if (url === '/api/inbox/envelopes') {
        return jsonResponse({ enabled: true, rows: ASKS, truncated: false });
      }
      if (url === '/api/board/sessions/ses_lead/dispatches') {
        return jsonResponse({
          line: '统筹 2.5 列车',
          finished_more: 0,
          truncated: false,
          rows: [
            makeDispatchRow('ses_c1', 'PR C14 面板实装', 'go', {
              line: '在写面板与单测',
            }),
          ],
        });
      }
      if (url === '/api/board/sessions/ses_c1/dispatches') {
        return jsonResponse({
          line: '在写面板与单测（来自 dispatches 路由）',
          finished_more: 0,
          truncated: false,
          rows: [makeDispatchRow('ses_gc1', '单测排查', 'done')],
        });
      }
      if (url === '/api/board/sessions/ses_gc1/dispatches') {
        return jsonResponse({ error: 'not_found' }, 404);
      }
      return jsonResponse({ error: 'not_found' }, 404);
    });

    const { container } = renderLiveBoard({ phone: false });
    await waitFor(() =>
      expect(container.querySelector('[data-live-card="ses_lead"]')).toBeTruthy(),
    );

    // Open lead card.
    fireEvent.click(container.querySelector('[data-live-card="ses_lead"]')!);
    let dialog = await screen.findByRole('dialog', { name: '发布负责人' });

    // Click dispatch row -> same panel becomes ses_c1 with header parent link 「发布负责人」.
    const childRow = await within(dialog).findByRole('button', { name: /PR C14 面板实装/ });
    fireEvent.click(childRow);

    dialog = await screen.findByRole('dialog', { name: 'PR C14 面板实装' });
    expect(screen.getAllByRole('dialog')).toHaveLength(1);
    const parentLink = within(dialog).getByRole('button', { name: '发布负责人' });
    expect(parentLink.hasAttribute('data-live-panel-parent')).toBe(true);
    await within(dialog).findByText('在写面板与单测（来自 dispatches 路由）');

    // Drill one level deeper into ses_gc1.
    const grandRow = await within(dialog).findByRole('button', { name: /单测排查/ });
    fireEvent.click(grandRow);
    dialog = await screen.findByRole('dialog', { name: '单测排查' });
    expect(within(dialog).getByRole('button', { name: 'PR C14 面板实装' })).toBeTruthy();

    // System Back goes ONE panel back (ses_gc1 -> ses_c1), board stays open.
    fireEvent.click(screen.getByTestId('browser-back'));
    dialog = await screen.findByRole('dialog', { name: 'PR C14 面板实装' });

    // Clicking header parent link goes back to ses_lead.
    fireEvent.click(within(dialog).getByRole('button', { name: '发布负责人' }));
    await screen.findByRole('dialog', { name: '发布负责人' });

    // System Back again closes the panel, keeping the board open.
    fireEvent.click(screen.getByTestId('browser-back'));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(container.querySelector('[data-live-page]')?.getAttribute('data-state')).toBe('open');

    // Opening a risen card directly shows its dispatching Session as a clickable link in header + its 找你 ask line.
    fireEvent.click(container.querySelector('[data-live-card="ses_risen"]')!);
    dialog = await screen.findByRole('dialog', { name: '安装包签名' });
    expect(within(dialog).getByText('找你')).toBeTruthy();
    expect(within(dialog).getByRole('button', { name: /把签名密码改为保护档/ })).toBeTruthy();
    const risenParentLink = within(dialog).getByRole('button', { name: '发布负责人' });
    fireEvent.click(risenParentLink);
    dialog = await screen.findByRole('dialog', { name: '发布负责人' });
    // After climbing from a risen child to its top-level parent, the parent header must NOT show
    // the child as its dispatcher (ancestry, not navigation history).
    expect(dialog.querySelector('[data-live-panel-parent]')).toBeNull();

    // 「去它的对话」 navigates to /chat/ses_lead with no ?msg parameter.
    fireEvent.click(within(dialog).getByRole('button', { name: '去它的对话' }));
    await waitFor(() =>
      expect(screen.getByTestId('route-probe').textContent).toBe('/chat/ses_lead'),
    );
  });

  it("names the Bot once for its own Session's direct dispatch and keeps the link for any other dispatcher (walk 3, problem 8a)", async () => {
    const sessions: BoardSession[] = [
      {
        session_id: 'ses_direct',
        title: '直接派出',
        lane_bot_handle: 'pm',
        dispatched_by_session_id: 'ses_pm',
        dispatched_by_title: '产品经理',
        state: 'go',
        state_source: 'digest',
        state_at: minsAgo(3),
        line: null,
        waits_on: null,
        blocked: false,
        asks_open: 0,
      },
      {
        session_id: 'ses_pm',
        title: '产品经理的对话',
        lane_bot_handle: 'pm',
        dispatched_by_title: null,
        state: 'go',
        state_source: 'digest',
        state_at: minsAgo(1),
        line: null,
        waits_on: null,
        blocked: false,
        asks_open: 0,
        under: ['g'],
        under_total: 1,
      },
      ...SESSIONS,
    ];
    mockApiFetch.mockImplementation(async (url: string) => {
      if (url === '/api/board') {
        return jsonResponse({ enabled: true, bots: BOTS, sessions });
      }
      if (url === '/api/inbox/envelopes') {
        return jsonResponse({ enabled: true, rows: [], truncated: false });
      }
      if (url === '/api/board/sessions/ses_pm/dispatches') {
        return jsonResponse({
          finished_more: 0,
          truncated: false,
          rows: [makeDispatchRow('ses_direct', '直接派出', 'go')],
        });
      }
      if (url === '/api/board/sessions/ses_direct/dispatches') {
        return jsonResponse({
          self: {
            session_id: 'ses_direct',
            title: '直接派出',
            state: 'go',
            state_at: minsAgo(3),
            blocked: false,
            line: null,
            dispatched_by_session_id: 'ses_pm',
            dispatched_by_title: '产品经理',
          },
          finished_more: 0,
          truncated: false,
          rows: [],
        });
      }
      return jsonResponse({ error: 'not_found' }, 404);
    });

    const { container } = renderLiveBoard({ phone: false });
    await waitFor(() =>
      expect(container.querySelector('[data-live-card="ses_direct"]')).toBeTruthy(),
    );

    fireEvent.click(container.querySelector('[data-live-card="ses_direct"]')!);
    let dialog = await screen.findByRole('dialog', { name: '直接派出' });
    await waitFor(() =>
      expect(mockApiFetch).toHaveBeenCalledWith('/api/board/sessions/ses_direct/dispatches', expect.anything()),
    );
    await act(async () => {
      await Promise.resolve();
    });
    expect(dialog.querySelector('[data-live-panel-parent]')).toBeNull();
    expect(within(dialog).getAllByText('产品经理')).toHaveLength(1);

    fireEvent.click(within(dialog).getByRole('button', { name: '关闭' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    fireEvent.click(container.querySelector('[data-live-card="ses_risen"]')!);
    dialog = await screen.findByRole('dialog', { name: '安装包签名' });
    expect(within(dialog).getByRole('button', { name: '发布负责人' }).hasAttribute('data-live-panel-parent')).toBe(true);
    fireEvent.click(within(dialog).getByRole('button', { name: '关闭' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    // Opened from the Bot's own Session panel, the Bot's name (said once) is the way back.
    fireEvent.click(container.querySelector('[data-live-card="ses_pm"]')!);
    dialog = await screen.findByRole('dialog', { name: '产品经理的对话' });
    fireEvent.click(await within(dialog).findByRole('button', { name: /直接派出/ }));
    dialog = await screen.findByRole('dialog', { name: '直接派出' });
    const back = within(dialog).getByRole('button', { name: '产品经理' });
    expect(back.hasAttribute('data-live-panel-parent')).toBe(true);
    expect(within(dialog).getAllByText('产品经理')).toHaveLength(1);
    fireEvent.click(back);
    await screen.findByRole('dialog', { name: '产品经理的对话' });
  });

  it('climbs multi-level ancestry from a directly opened risen card without showing children as parents', async () => {
    const nestedSessions: BoardSession[] = [
      {
        session_id: 'ses_gp',
        title: '发布总控',
        lane_bot_handle: 'pm',
        dispatched_by_title: null,
        state: 'go',
        state_source: 'digest',
        state_at: minsAgo(2),
        line: '统筹整条发布线',
        waits_on: null,
        blocked: false,
        asks_open: 0,
      },
      {
        session_id: 'ses_parent',
        title: '构建负责人',
        lane_bot_handle: 'pm',
        dispatched_by_session_id: 'ses_gp',
        dispatched_by_title: '发布总控',
        state: 'go',
        state_source: 'digest',
        state_at: minsAgo(5),
        line: '负责三平台出包',
        waits_on: null,
        blocked: false,
        asks_open: 0,
      },
      {
        session_id: 'ses_leaf',
        title: '签名子任务',
        lane_bot_handle: 'pm',
        dispatched_by_session_id: 'ses_parent',
        dispatched_by_title: '构建负责人',
        state: 'wait',
        state_source: 'digest',
        state_at: minsAgo(10),
        line: '等待审批',
        waits_on: null,
        blocked: true,
        asks_open: 0,
      },
    ];

    mockApiFetch.mockImplementation(async (url: string) => {
      if (url === '/api/board') {
        return jsonResponse({ enabled: true, bots: BOTS, sessions: nestedSessions });
      }
      if (url === '/api/inbox/envelopes') {
        return jsonResponse({ enabled: true, rows: [], truncated: false });
      }
      return jsonResponse({ error: 'not_found' }, 404);
    });

    const { container } = renderLiveBoard({ phone: false });
    await waitFor(() =>
      expect(container.querySelector('[data-live-card="ses_leaf"]')).toBeTruthy(),
    );

    fireEvent.click(container.querySelector('[data-live-card="ses_leaf"]')!);
    let dialog = await screen.findByRole('dialog', { name: '签名子任务' });
    fireEvent.click(within(dialog).getByRole('button', { name: '构建负责人' }));

    dialog = await screen.findByRole('dialog', { name: '构建负责人' });
    // Header shows true ancestor 「发布总控」, never the child 「签名子任务」.
    expect(within(dialog).queryByRole('button', { name: '签名子任务' })).toBeNull();
    fireEvent.click(within(dialog).getByRole('button', { name: '发布总控' }));

    dialog = await screen.findByRole('dialog', { name: '发布总控' });
    expect(dialog.querySelector('[data-live-panel-parent]')).toBeNull();
  });

  it('unfolds local finished rows in place with 「还有 N」 and folds back with 「收起」', () => {
    const rows: SessionDispatchRow[] = [
      makeDispatchRow('g1', '进行中任务', 'go'),
      makeDispatchRow('d1', '完成 1', 'done'),
      makeDispatchRow('d2', '完成 2', 'done'),
      makeDispatchRow('d3', '完成 3', 'done'),
      makeDispatchRow('d4', '完成 4', 'done'),
      makeDispatchRow('d5', '完成 5', 'done'),
      makeDispatchRow('d6', '完成 6', 'done'),
      makeDispatchRow('d7', '完成 7', 'done'),
    ];

    render(
      <SessionPanel
        session={{
          id: 'ses_fold',
          title: '折叠面板测试',
          phase: 'go',
          stateAt: minsAgo(2),
          line: '在跑任务',
          waitsOn: null,
          hold: false,
        }}
        lane={{ bot: 'pm', name: '产品经理', avatar: null }}
        dispatchesAvailable
        dispatches={rows}
        finishedMore={0}
        now={NOW}
        still
        onClose={() => {}}
        onOpenChat={() => {}}
      />,
    );

    expect(screen.queryByText('完成 6')).toBeNull();
    const moreBtn = screen.getByRole('button', { name: '还有 2' });
    expect(moreBtn.getAttribute('aria-expanded')).toBe('false');

    fireEvent.click(moreBtn);
    expect(screen.getByText('完成 6')).toBeTruthy();
    expect(screen.getByText('完成 7')).toBeTruthy();
    const collapseBtn = screen.getByRole('button', { name: '收起' });
    expect(collapseBtn.getAttribute('aria-expanded')).toBe('true');

    fireEvent.click(collapseBtn);
    expect(screen.queryByText('完成 6')).toBeNull();
  });

  it('counts the finished Sessions the server kept back into 「还有 N」 and ends the unfolded list with the muted unlisted line (walk 3, problem 4)', () => {
    const finished = Array.from({ length: 7 }, (_, i) =>
      makeDispatchRow(`d${i + 1}`, `完成 ${i + 1}`, 'done'),
    );
    const panel = (rows: SessionDispatchRow[], finishedMore: number, truncated = false) => (
      <SessionPanel
        session={{
          id: 'ses_fold_more',
          title: '折叠面板测试',
          phase: 'go',
          stateAt: minsAgo(2),
          line: null,
          waitsOn: null,
          hold: false,
        }}
        lane={{ bot: 'pm', name: '产品经理', avatar: null }}
        dispatchesAvailable
        dispatches={rows}
        finishedMore={finishedMore}
        truncated={truncated}
        now={NOW}
        still
        onClose={() => {}}
        onOpenChat={() => {}}
      />
    );

    // Two local rows beyond five plus three the server holds: 「还有 5」 unfolds in place.
    const { rerender } = render(panel(finished, 3));
    expect(screen.queryByText('更早的没有列出')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '还有 5' }));
    expect(screen.getByText('完成 7')).toBeTruthy();
    const unlisted = screen.getByText('更早的没有列出');
    const collapse = screen.getByRole('button', { name: '收起' });
    expect(unlisted.compareDocumentPosition(collapse) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();

    // No local overflow: no fold control at all, only the muted line (truncated says the same).
    rerender(panel(finished.slice(0, 3), 2));
    expect(document.querySelector('[data-live-panel-more]')).toBeNull();
    expect(screen.queryByText(/还有/)).toBeNull();
    expect(screen.getByText('更早的没有列出')).toBeTruthy();
    rerender(panel(finished.slice(0, 3), 0, true));
    expect(screen.getByText('更早的没有列出')).toBeTruthy();
    rerender(panel(finished.slice(0, 3), 0));
    expect(screen.queryByText('更早的没有列出')).toBeNull();
  });

  it('states the column and its age when the Session wrote nothing, and the words\' own age as 「写的」 when the feed says when (walk 3, problem 2)', () => {
    const panel = (line: string | null, lineAt: string | null) => (
      <SessionPanel
        session={{
          id: 'ses_state_line',
          title: '状态行',
          phase: 'go',
          stateAt: minsAgo(2),
          line,
          lineAt,
          waitsOn: null,
          hold: false,
        }}
        lane={{ bot: 'pm', name: '产品经理', avatar: null }}
        now={NOW}
        still
        onClose={() => {}}
        onOpenChat={() => {}}
      />
    );
    const stateLine = () => document.querySelector('[data-live-panel-state]')?.textContent;
    const { rerender } = render(panel(null, null));
    expect(stateLine()).toBe('推进中2 分钟前');
    expect(stateLine()).not.toContain('写的');

    rerender(panel('在跑任务', minsAgo(9)));
    expect(stateLine()).toBe('推进中9 分钟前写的');

    // Words without a time: the state line as above, never the state's age as 「写的」.
    rerender(panel('在跑任务', null));
    expect(stateLine()).toBe('推进中2 分钟前');
  });

  it('opens the bottom sheet on a phone with scrim blur and no blur on the sheet itself', async () => {
    mockApiFetch.mockImplementation(async (url: string) => {
      if (url === '/api/board') {
        return jsonResponse({ enabled: true, bots: BOTS, sessions: SESSIONS });
      }
      if (url === '/api/inbox/envelopes') {
        return jsonResponse({ enabled: true, rows: ASKS, truncated: false });
      }
      if (url === '/api/board/sessions/ses_lead/dispatches') {
        return jsonResponse({
          line: '手机端测试',
          finished_more: 0,
          truncated: false,
          rows: [makeDispatchRow('ses_p1', '手机子任务', 'go')],
        });
      }
      return jsonResponse({ error: 'not_found' }, 404);
    });

    const { container } = renderLiveBoard({ phone: true });
    await waitFor(() =>
      expect(container.querySelector('[data-live-card="ses_lead"]')).toBeTruthy(),
    );

    const card = container.querySelector<HTMLButtonElement>('[data-live-card="ses_lead"]')!;
    fireEvent.click(card);

    const sheet = await waitFor(() => {
      const el = document.querySelector<HTMLElement>('[data-live-panel-sheet]');
      expect(el).toBeTruthy();
      return el!;
    });
    const scrim = document.querySelector<HTMLElement>('[data-live-panel-scrim]')!;
    expect(scrim.className).toContain('backdrop-blur');
    expect(scrim.className).toContain('motion-scrim');
    expect(sheet.className).not.toContain('backdrop-blur');
    expect(sheet.className).toContain('motion-sheet');
    expect(sheet.className).toContain('max-h-5/6');
    // Phone sheet uses a div (no unnamed <aside> landmark) and a single visible title (not duplicated sr-only).
    expect(sheet.querySelector('aside')).toBeNull();
    expect(within(sheet).getAllByText('发布负责人')).toHaveLength(1);
    expect(within(sheet).getByRole('button', { name: '去它的对话' })).toBeTruthy();
    await within(sheet).findByRole('button', { name: /手机子任务/ });

    // Close sheet via close button.
    await act(async () => {
      fireEvent.click(within(sheet).getByRole('button', { name: '关闭' }));
    });
    await waitFor(() => expect(document.querySelector('[data-live-panel-sheet]')).toBeNull());
  });

  it('keeps the phone sheet mounted across close so exit animation plays while dispatches reads stop immediately (S1)', async () => {
    const origGetComputedStyle = window.getComputedStyle;
    const spy = vi.spyOn(window, 'getComputedStyle').mockImplementation((el, pseudo) => {
      const style = origGetComputedStyle.call(window, el, pseudo);
      if (
        el instanceof HTMLElement &&
        (el.hasAttribute('data-live-panel-sheet') || el.hasAttribute('data-live-panel-scrim'))
      ) {
        return new Proxy(style, {
          get(target, prop) {
            if (prop === 'animationName') return 'motion-sheet-out';
            const value = Reflect.get(target, prop);
            return typeof value === 'function' ? value.bind(target) : value;
          },
        });
      }
      return style;
    });

    try {
      mockApiFetch.mockResolvedValue(
        jsonResponse({
          line: '退出动画测试',
          finished_more: 0,
          truncated: false,
          rows: [],
        }),
      );

      const session = {
        id: 'ses_exit',
        title: '退出动效会话',
        phase: 'go' as const,
        stateAt: minsAgo(2),
        line: '正在收尾',
        waitsOn: null,
        hold: false,
      };
      const lane = { bot: 'pm', name: '产品经理', avatar: null };

      const { rerender } = render(
        <InstanceAuthorizationContext.Provider
          value={{
            remote: false,
            instanceKind: null,
            instanceRole: 'owner',
            capabilities: OWNER_INSTANCE_CAPABILITIES,
            sessionWhiteboard: true,
          }}
        >
          <SessionPanelContainer
            form="sheet"
            session={session}
            lane={lane}
            now={NOW}
            still
            onClose={() => {}}
            onOpenChat={() => {}}
          />
        </InstanceAuthorizationContext.Provider>,
      );

      const sheet = await waitFor(() => {
        const el = document.querySelector<HTMLElement>('[data-live-panel-sheet]');
        expect(el).toBeTruthy();
        return el!;
      });
      const scrim = document.querySelector<HTMLElement>('[data-live-panel-scrim]')!;
      expect(sheet.getAttribute('data-state')).toBe('open');
      expect(scrim.getAttribute('data-state')).toBe('open');
      await waitFor(() => expect(mockApiFetch).toHaveBeenCalledTimes(1));

      // Closing transitions Root to open=false without unmounting: exit state runs and last title remains visible.
      rerender(
        <InstanceAuthorizationContext.Provider
          value={{
            remote: false,
            instanceKind: null,
            instanceRole: 'owner',
            capabilities: OWNER_INSTANCE_CAPABILITIES,
            sessionWhiteboard: true,
          }}
        >
          <SessionPanelContainer
            form="sheet"
            session={null}
            lane={null}
            now={NOW}
            still
            onClose={() => {}}
            onOpenChat={() => {}}
          />
        </InstanceAuthorizationContext.Provider>,
      );

      expect(sheet.getAttribute('data-state')).toBe('closed');
      expect(scrim.getAttribute('data-state')).toBe('closed');
      expect(within(sheet).getByText('退出动效会话')).toBeTruthy();
      expect(mockApiFetch).toHaveBeenCalledTimes(1);

      // Once exit animation finishes, Radix unmounts the portal cleanly.
      fireEvent.animationEnd(sheet, { animationName: 'motion-sheet-out' });
      fireEvent.animationEnd(scrim, { animationName: 'motion-sheet-out' });
      await waitFor(() => expect(document.querySelector('[data-live-panel-sheet]')).toBeNull());
    } finally {
      spy.mockRestore();
    }
  });

  it('draws no state mark or phase label when phase is unknown (null) and populates live state from E6 self block (S3)', async () => {
    const { rerender } = render(
      <SessionPanel
        session={{
          id: 'ses_unknown',
          title: '未知状态会话',
          phase: null,
          stateAt: '',
          line: '尚未收到状态',
          waitsOn: null,
          hold: false,
        }}
        lane={{ bot: 'pm', name: '产品经理', avatar: null }}
        dispatchesAvailable={false}
        now={NOW}
        still
        onClose={() => {}}
        onOpenChat={() => {}}
      />,
    );

    expect(screen.getByRole('dialog', { name: '未知状态会话' })).toBeTruthy();
    expect(document.querySelector('[data-live-panel-state]')).toBeNull();
    expect(screen.queryByText('今天完成')).toBeNull();

    // Now test SessionPanelContainer filling live state + parent from the dispatches `self` block.
    mockApiFetch.mockResolvedValueOnce(
      jsonResponse({
        self: {
          session_id: 'ses_offboard',
          title: '离线派发节点',
          state: 'stuck',
          state_at: minsAgo(9),
          blocked: false,
          line: '来自 self 的实时描述',
          dispatched_by_session_id: 'ses_root',
          dispatched_by_title: '顶层总控',
        },
        line: null,
        finished_more: 0,
        truncated: false,
        rows: [],
      }),
    );

    const onParentClick = vi.fn();
    rerender(
      <InstanceAuthorizationContext.Provider
        value={{
          remote: false,
          instanceKind: null,
          instanceRole: 'owner',
          capabilities: OWNER_INSTANCE_CAPABILITIES,
          sessionWhiteboard: true,
        }}
      >
        <SessionPanelContainer
          form="side"
          session={{
            id: 'ses_offboard',
            title: '旧标题',
            phase: null,
            stateAt: '',
            line: null,
            waitsOn: null,
            hold: false,
          }}
          lane={{ bot: 'pm', name: '产品经理', avatar: null }}
          resolveParentFromSelf={(self) =>
            self.dispatched_by_title
              ? {
                  title: self.dispatched_by_title,
                  onOpen: self.dispatched_by_session_id ? onParentClick : undefined,
                }
              : null
          }
          now={NOW}
          still
          onClose={() => {}}
          onOpenChat={() => {}}
        />
      </InstanceAuthorizationContext.Provider>,
    );

    const dialog = await screen.findByRole('dialog', { name: '离线派发节点' });
    expect(within(dialog).getByText('卡住')).toBeTruthy();
    expect(within(dialog).getByText('来自 self 的实时描述')).toBeTruthy();
    fireEvent.click(within(dialog).getByRole('button', { name: '顶层总控' }));
    expect(onParentClick).toHaveBeenCalledTimes(1);
  });

  it('shows dispatcher name as plain text (not a link) when dispatched_by_session_id is unknown even if another card shares the title (S4)', async () => {
    const duplicateTitleSessions: BoardSession[] = [
      {
        session_id: 'ses_decoy',
        title: '同名总控',
        lane_bot_handle: 'pm',
        dispatched_by_title: null,
        state: 'go',
        state_source: 'digest',
        state_at: minsAgo(3),
        line: '这是另一个同名会话',
        waits_on: null,
        blocked: false,
        asks_open: 0,
      },
      {
        session_id: 'ses_risen_no_id',
        title: '无上级ID的子卡',
        lane_bot_handle: 'pm',
        dispatched_by_title: '同名总控',
        state: 'wait',
        state_source: 'digest',
        state_at: minsAgo(5),
        line: '停着等你',
        waits_on: null,
        blocked: true,
        asks_open: 0,
      },
    ];

    mockApiFetch.mockImplementation(async (url: string) => {
      if (url === '/api/board') {
        return jsonResponse({ enabled: true, bots: BOTS, sessions: duplicateTitleSessions });
      }
      if (url === '/api/inbox/envelopes') {
        return jsonResponse({ enabled: true, rows: [], truncated: false });
      }
      return jsonResponse({ error: 'not_found' }, 404);
    });

    const { container } = renderLiveBoard({ phone: false });
    await waitFor(() =>
      expect(container.querySelector('[data-live-card="ses_risen_no_id"]')).toBeTruthy(),
    );

    fireEvent.click(container.querySelector('[data-live-card="ses_risen_no_id"]')!);
    const dialog = await screen.findByRole('dialog', { name: '无上级ID的子卡' });
    const parentEl = dialog.querySelector('[data-live-panel-parent]');
    expect(parentEl?.tagName).toBe('SPAN');
    expect(parentEl?.textContent).toBe('同名总控');
    expect(within(dialog).queryByRole('button', { name: '同名总控' })).toBeNull();
  });

  it('caps rendered row dots to fit 64 px, keeps fade mask, staggers working dots, and emits sr-only counts (S5 + Nits 1-2)', () => {
    const sixtyUnder = [
      's' as const,
      'g' as const,
      'g' as const,
      'b' as const,
      ...Array.from({ length: 56 }, () => 'd' as const),
    ];
    const row = makeDispatchRow('ses_many_dots', '大任务', 'go', {
      under: sixtyUnder,
      under_total: 75,
      under_counts: { s: 1, g: 2, b: 1, w: 0, d: 71 },
    });

    render(
      <SessionPanel
        session={{
          id: 'ses_owner',
          title: '总控',
          phase: 'go',
          stateAt: minsAgo(1),
          line: '调度中',
          waitsOn: null,
          hold: false,
        }}
        lane={{ bot: 'pm', name: '产品经理', avatar: null }}
        dispatchesAvailable
        dispatches={[row]}
        finishedMore={0}
        now={NOW}
        still={false}
        onClose={() => {}}
        onOpenChat={() => {}}
      />,
    );

    const dotsHost = document.querySelector<HTMLElement>('[data-live-row-dots]')!;
    expect(dotsHost).toBeTruthy();
    expect(dotsHost.className).toContain('mask-r-from-70%');
    const renderedDots = dotsHost.querySelectorAll<HTMLElement>('[data-phase]');
    expect(renderedDots.length).toBeGreaterThan(0);
    expect(renderedDots.length).toBeLessThanOrEqual(MAX_ROW_DOTS_RENDERED);

    // Working dots inside the row have distinct pulse delays (not pulsing in lockstep).
    const workingDots = Array.from(renderedDots).filter(
      (el) => el.getAttribute('data-phase') === 'go',
    );
    expect(workingDots.length).toBe(2);
    expect(workingDots[0]?.style.animationDelay).toBeTruthy();
    expect(workingDots[1]?.style.animationDelay).toBeTruthy();
    expect(workingDots[0]?.style.animationDelay).not.toBe(workingDots[1]?.style.animationDelay);

    // Warm dot ('b') renders with blocked phase.
    expect(dotsHost.querySelector('[data-phase="blocked"]')).toBeTruthy();

    // Screen-reader count line reflects uncapped under_counts, worded and joined as a card's dot row.
    const srEl = document.querySelector<HTMLElement>('[data-live-row-dots-sr]')!;
    expect(srEl).toBeTruthy();
    expect(srEl.textContent).toBe('卡住 1，推进中 2，等待中 1，其中 1 个停着等，今天完成 71');
  });

  it('reads a panel row the same as a card dot row in both languages (walk 3, problem 8b)', async () => {
    const under = ['g' as const, 'd' as const, 'd' as const, 'd' as const, 'd' as const];
    const renderRow = () =>
      render(
        <SessionPanel
          session={{
            id: 'ses_owner',
            title: '总控',
            phase: 'go',
            stateAt: minsAgo(1),
            line: null,
            waitsOn: null,
            hold: false,
          }}
          lane={{ bot: 'pm', name: '产品经理', avatar: null }}
          dispatchesAvailable
          dispatches={[
            makeDispatchRow('ses_row', '子任务', 'go', {
              under,
              under_total: 5,
              under_counts: { s: 0, g: 1, b: 0, w: 0, d: 4 },
            }),
          ]}
          now={NOW}
          still
          onClose={() => {}}
          onOpenChat={() => {}}
        />,
      );
    const srText = () => document.querySelector('[data-live-row-dots-sr]')?.textContent;

    renderRow();
    expect(srText()).toBe('推进中 1，今天完成 4');
    cleanup();

    await i18n.changeLanguage('en');
    try {
      renderRow();
      expect(srText()).toBe('Working 1, Done today 4');
    } finally {
      await i18n.changeLanguage('zh');
    }
  });

  it('titles a panel row with no title of its own by the untitled word, not 「X 派出」 under its own 「它派出的」, never by its id', () => {
    render(
      <SessionPanel
        session={{
          id: 'ses_owner',
          title: '总控',
          phase: 'go',
          stateAt: minsAgo(1),
          line: null,
          waitsOn: null,
          hold: false,
        }}
        lane={{ bot: 'pm', name: '产品经理', avatar: null }}
        dispatchesAvailable
        dispatches={[makeDispatchRow('ses_untitled_row', '', 'go', { title: null })]}
        now={NOW}
        still
        onClose={() => {}}
        onOpenChat={() => {}}
      />,
    );
    const row = document.querySelector<HTMLElement>('[data-live-dispatch-row="ses_untitled_row"]')!;
    expect(row.textContent).toContain('未命名会话');
    expect(row.textContent).not.toContain('派出');
    expect(row.textContent).not.toContain('ses_untitled_row');
  });

  it('draws 「X 派出」 on one line in the panel heading and the path line, cutting only X (walk 3 stills)', () => {
    const long = '[产品经理 -> 看板负责人] 你负责 avibe 仓库里现场界面的搭建：先把四列看板接上真实数据';
    const phrase = { before: '', who: long, after: ' 派出' };
    render(
      <SessionPanel
        session={{
          id: 'ses_untitled',
          title: `${long} 派出`,
          titleFrom: phrase,
          phase: 'go',
          stateAt: minsAgo(1),
          line: null,
          waitsOn: null,
          hold: false,
        }}
        lane={{ bot: 'pm', name: '产品经理', avatar: null }}
        parent={{ title: `${long} 派出`, titleFrom: phrase, onOpen: () => {} }}
        now={NOW}
        still
        onClose={() => {}}
        onOpenChat={() => {}}
      />,
    );
    const heading = document.querySelector<HTMLElement>('[data-live-panel-title]')!;
    expect(heading.className).not.toContain('line-clamp-2');
    expect(heading.querySelector('.sr-only')?.textContent).toBe(`${long} 派出`);
    const parentLink = document.querySelector<HTMLElement>('[data-live-panel-parent]')!;
    for (const host of [heading, parentLink]) {
      const who = host.querySelector<HTMLElement>('[data-live-from-who]')!;
      expect(who.className).toContain('truncate');
      expect((who.nextElementSibling as HTMLElement).textContent).toBe(' 派出');
      expect((who.nextElementSibling as HTMLElement).className).toContain('shrink-0');
    }
    // The dialog keeps the whole phrase as its accessible name.
    expect(screen.getByRole('dialog', { name: `${long} 派出` })).toBeTruthy();
  });

  it('splits 「X 派出」 / "from X" from the catalog template, not from hard-coded words', async () => {
    const zh = renderHook(() => useSessionTitleWords());
    expect(zh.result.current.from).toEqual({ before: '', after: ' 派出' });
    zh.unmount();
    await i18n.changeLanguage('en');
    try {
      const en = renderHook(() => useSessionTitleWords());
      expect(en.result.current.from).toEqual({ before: 'from ', after: '' });
      expect(en.result.current.untitled).toBe('Untitled session');
    } finally {
      await i18n.changeLanguage('zh');
    }
  });

  it('uses distinct live.panel.showLess copy in English ("Show less") vs live.panel.close ("Close") (Nit 5)', async () => {
    expect((zhCatalog as { live: { panel: Record<string, string> } }).live.panel.showLess).toBe('收起');
    expect((enCatalog as { live: { panel: Record<string, string> } }).live.panel.showLess).toBe('Show less');
    expect((enCatalog as { live: { panel: Record<string, string> } }).live.panel.close).toBe('Close');

    await i18n.changeLanguage('en');
    const rows: SessionDispatchRow[] = [
      makeDispatchRow('d1', 'Done 1', 'done'),
      makeDispatchRow('d2', 'Done 2', 'done'),
      makeDispatchRow('d3', 'Done 3', 'done'),
      makeDispatchRow('d4', 'Done 4', 'done'),
      makeDispatchRow('d5', 'Done 5', 'done'),
      makeDispatchRow('d6', 'Done 6', 'done'),
    ];
    render(
      <SessionPanel
        session={{
          id: 'ses_en_fold',
          title: 'Release train',
          phase: 'go',
          stateAt: minsAgo(2),
          line: 'Coordinating',
          waitsOn: null,
          hold: false,
        }}
        lane={{ bot: 'pm', name: 'Product', avatar: null }}
        dispatchesAvailable
        dispatches={rows}
        finishedMore={0}
        now={NOW}
        still
        onClose={() => {}}
        onOpenChat={() => {}}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: '1 more' }));
    expect(screen.getByRole('button', { name: 'Show less' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Close' })).toBeTruthy();
  });

  it('clears a stale captured line when the live E6 self record returns line: null', async () => {
    mockApiFetch.mockResolvedValueOnce(
      jsonResponse({
        self: {
          session_id: 'ses_cleared_line',
          title: '已清空描述的会话',
          state: 'done',
          state_at: minsAgo(3),
          blocked: false,
          line: null,
          dispatched_by_session_id: null,
          dispatched_by_title: null,
        },
        line: null,
        finished_more: 0,
        truncated: false,
        rows: [],
      }),
    );

    render(
      <InstanceAuthorizationContext.Provider
        value={{
          remote: false,
          instanceKind: null,
          instanceRole: 'owner',
          capabilities: OWNER_INSTANCE_CAPABILITIES,
          sessionWhiteboard: true,
        }}
      >
        <SessionPanelContainer
          form="side"
          session={{
            id: 'ses_cleared_line',
            title: '已清空描述的会话',
            phase: 'go',
            stateAt: minsAgo(10),
            line: '旧的点击快照文案',
            waitsOn: null,
            hold: false,
          }}
          lane={{ bot: 'pm', name: '产品经理', avatar: null }}
          now={NOW}
          still
          onClose={() => {}}
          onOpenChat={() => {}}
        />
      </InstanceAuthorizationContext.Provider>,
    );

    const dialog = await screen.findByRole('dialog', { name: '已清空描述的会话' });
    await waitFor(() => expect(within(dialog).getByText('今天完成')).toBeTruthy());
    expect(within(dialog).queryByText('旧的点击快照文案')).toBeNull();
    expect(within(dialog).queryByText('在做')).toBeNull();
  });

  it('unwinds open desktop panel history when navigating from a lane asks list so Back lands directly on closed Inbox', async () => {
    mockApiFetch.mockImplementation(async (url: string) => {
      if (url === '/api/board') {
        return jsonResponse({ enabled: true, bots: BOTS, sessions: SESSIONS });
      }
      if (url === '/api/inbox/envelopes') {
        return jsonResponse({ enabled: true, rows: ASKS, truncated: false });
      }
      if (url === '/api/board/sessions/ses_lead/dispatches') {
        return jsonResponse({
          line: '2.5 列车推进中',
          finished_more: 0,
          truncated: false,
          rows: [makeDispatchRow('ses_c1', '子任务一', 'go', { line: '推进中' })],
        });
      }
      if (url === '/api/board/sessions/ses_c1/dispatches') {
        return jsonResponse({ line: '推进中', finished_more: 0, truncated: false, rows: [] });
      }
      return jsonResponse({ error: 'not_found' }, 404);
    });

    const { container } = renderLiveBoard({ phone: false, initialOpen: false });
    await waitFor(() =>
      expect(container.querySelector('[data-live-handle="closed"]')).toBeTruthy(),
    );

    // Open board (L1), open Session panel (L2), and drill one level deeper (L3, panelDepth 2).
    fireEvent.click(container.querySelector('[data-live-handle="closed"]')!);
    await waitFor(() =>
      expect(container.querySelector('[data-live-card="ses_lead"]')).toBeTruthy(),
    );
    fireEvent.click(container.querySelector('[data-live-card="ses_lead"]')!);
    let dialog = await screen.findByRole('dialog', { name: '发布负责人' });
    const childRow = await within(dialog).findByRole('button', { name: /子任务一/ });
    fireEvent.click(childRow);
    dialog = await screen.findByRole('dialog', { name: '子任务一' });
    expect(dialog).toBeTruthy();

    // While the non-modal desktop panel is open, open the lane's 找你 list and click an ask row.
    const asksTrigger = container.querySelector<HTMLButtonElement>('[data-board-asks="pm"]')!;
    fireEvent.click(asksTrigger);
    const askRow = await screen.findByRole('button', { name: /把签名密码改为保护档/ });
    fireEvent.click(askRow);

    await waitFor(() =>
      expect(screen.getByTestId('route-probe').textContent).toBe('/chat/ses_risen?msg=msg_sign_1'),
    );

    // One Back press returns directly to closed /inbox (no leftover panel or board entries).
    fireEvent.click(screen.getByTestId('browser-back'));
    await waitFor(() => expect(screen.getByTestId('route-probe').textContent).toBe('/inbox'));
    expect(container.querySelector('[data-live-page]')?.getAttribute('data-state')).toBe('closed');
    expect(screen.queryByRole('dialog')).toBeNull();

    // A second Back press leaves /inbox cleanly to /home (zero synthetic Inbox entries left).
    fireEvent.click(screen.getByTestId('browser-back'));
    await waitFor(() => expect(screen.getByTestId('route-probe').textContent).toBe('/home'));
  });
});
