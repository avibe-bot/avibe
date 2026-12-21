// @vitest-environment jsdom
import * as React from 'react';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import i18n from '@/i18n';
import enCatalog from '@/i18n/en.json';
import zhCatalog from '@/i18n/zh.json';
import {
  type BoardBot,
  type BoardPhase,
  type BoardSession,
  type EnvelopeRow,
  type SessionDispatchRow,
} from '@/lib/board';
import { MotionPreferenceContext } from '@/lib/motion';
import { OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';

import { LiveBoardMount } from './LivePage';
import { orderAndFoldDispatches, SessionPanel } from './SessionPanel';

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
        : undefined,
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
        <MemoryRouter initialEntries={['/inbox']}>
          <Routes>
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
    expect(enPanel.dispatched).toBe('It started');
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

    // Dispatches render as a list with buttons and 「还有 1」.
    const list = await within(dialog).findByRole('list', { name: '它派出的' });
    const rowButton = within(list).getByRole('button', { name: /PR C12 摘要规则/ });
    expect(rowButton).toBeTruthy();
    expect(within(dialog).getByText('还有 1')).toBeTruthy();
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
    dialog = await screen.findByRole('dialog', { name: '发布负责人' });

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
    expect(sheet.className).not.toContain('backdrop-blur');
    expect(sheet.className).toContain('max-h-5/6');
    expect(within(sheet).getByRole('button', { name: '去它的对话' })).toBeTruthy();
    await within(sheet).findByRole('button', { name: /手机子任务/ });

    // Close sheet via close button.
    await act(async () => {
      fireEvent.click(within(sheet).getByRole('button', { name: '关闭' }));
    });
    await waitFor(() => expect(document.querySelector('[data-live-panel-sheet]')).toBeNull());
  });
});
