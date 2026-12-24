// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, useLocation, useNavigate } from 'react-router-dom';
import { I18nextProvider } from 'react-i18next';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import i18n from '@/i18n';
import { ApiCallError, modelsApi } from '@/components/settings/models/modelsApi';
import type { BalanceSummary, QuotaSummary, Source } from '@/components/settings/models/types';
import type { ApiContextType } from '@/context/ApiContext';
import { BotsContext, type BotsState } from '@/context/BotsContext';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import type { ModelBotStatus } from '@/lib/apiClient/types';
import type { Bot } from '@/lib/bots';
import { settingsOverlayOriginFromState } from '@/lib/settingsOverlay';
import {
  DENIED_INSTANCE_CAPABILITIES,
  OWNER_INSTANCE_CAPABILITIES,
  type InstanceCapabilities,
  type InstanceRole,
} from '@/lib/sessionInfo';

import { IntelligencePage, type IntelligencePageProps } from './IntelligencePage';

const apiRef = vi.hoisted(() => ({ current: null as ApiContextType | null }));

vi.mock('@/context/ApiContext', () => ({
  useApi: () => {
    if (!apiRef.current) throw new Error('apiRef not initialized');
    return apiRef.current;
  },
}));

const mockBot = (handle: string, name: string, builtin = false): Bot => ({
  handle,
  display_name: name,
  avatar: builtin ? { kind: 'mascot' } : null,
  role: '',
  agent_name: handle,
  session_id: `ses_${handle}`,
  builtin,
  hide_details: true,
});

const TEAM: Bot[] = [
  mockBot('main', '歪比', true),
  mockBot('cso', '首席安全官'),
];

const SAMPLE_SOURCES: Source[] = [
  {
    id: 'src_relay',
    last_discovered_at: null,
    kind: 'api_key',
    vendor: 'anthropic',
    display_name: 'Relay A',
    protocol: 'anthropic_messages',
    base_url: 'https://relay.example.com/v1',
    supply_channel: 'hub',
    billing: 'metered',
    state: { status: 'active' },
    models: [{ id: 'claude-opus-5-6', display_name: 'Claude Opus 5.6', origin: 'discovered' }],
  } as Source,
];

const SAMPLE_BOT_STATUSES: ModelBotStatus[] = [
  {
    handle: 'main',
    model: 'claude-opus-5-6',
    reasoning_effort: 'high',
    state: 'ok',
    retry_at: null,
    reason: null,
    action_source: null,
    current_source: { id: 'src_relay', display_name: 'Relay A' },
    usual: true,
  },
  {
    handle: 'cso',
    model: 'claude-opus-5-6',
    reasoning_effort: 'xhigh',
    state: 'ok',
    retry_at: null,
    reason: null,
    action_source: null,
    current_source: { id: 'src_relay', display_name: 'Relay A' },
    usual: true,
  },
];

const SAMPLE_QUOTA: QuotaSummary = {
  refresh_interval_seconds: 300,
  sources: [],
};

const SAMPLE_BALANCE: BalanceSummary = {
  refresh_interval_seconds: 300,
  unsupported: [],
  pending: [],
  accounts: [
    {
      id: 'bal_1',
      kind: 'relay',
      host: 'relay.example.com',
      display_name: null,
      state: 'ok',
      error_key: null,
      fetched_at: new Date().toISOString(),
      balances: [
        {
          currency: 'USD',
          amount: -12.5,
          topped_up: null,
          granted: null,
          daily_fall: null,
          days_left: null,
          state: 'ok',
          fetched_at: new Date().toISOString(),
          source_ids: ['src_relay'],
        },
      ],
      sources: [],
    },
  ],
};

function LocationProbe() {
  const loc = useLocation();
  const navigate = useNavigate();
  const origin = settingsOverlayOriginFromState(loc.state);
  return (
    <div>
      <div data-testid="location" data-origin={origin?.location.pathname ?? ''}>
        {`${loc.pathname}${loc.search}`}
      </div>
      <button type="button" data-testid="go-back-agents" onClick={() => navigate('/agents')}>
        back
      </button>
    </div>
  );
}

const VIEWER_CAPABILITIES: InstanceCapabilities = {
  ...DENIED_INSTANCE_CAPABILITIES,
  can_read_instance: true,
  can_use_show_pages: true,
};

const MEMBER_CAPABILITIES: InstanceCapabilities = {
  ...OWNER_INSTANCE_CAPABILITIES,
  is_instance_owner: false,
  can_manage_access_members: false,
  can_use_model_hub_reset_cards: false,
};

function renderPage(opts: {
  role?: InstanceRole;
  bots?: Bot[];
  botsLoaded?: boolean;
  api?: Partial<ApiContextType>;
  openProfile?: ReturnType<typeof vi.fn>;
  holdOrderRelease?: ReturnType<typeof vi.fn>;
  props?: IntelligencePageProps;
} = {}) {
  const role = opts.role ?? 'owner';
  const capabilities =
    role === 'owner'
      ? OWNER_INSTANCE_CAPABILITIES
      : role === 'member'
        ? MEMBER_CAPABILITIES
        : VIEWER_CAPABILITIES;

  const openProfile = opts.openProfile ?? vi.fn();
  const holdOrderRelease = opts.holdOrderRelease ?? vi.fn();
  const holdOrder = vi.fn(() => holdOrderRelease);

  const botsState: BotsState = {
    enabled: true,
    canManage: role === 'owner',
    bots: opts.bots ?? TEAM,
    loaded: opts.botsLoaded ?? true,
    listed: opts.botsLoaded ?? true,
    mainBot: (opts.bots ?? TEAM)[0] ?? null,
    limit: { count: 1, max: 8 },
    atLimit: false,
    statusBySession: {},
    botForSession: () => undefined,
    botForAgent: () => undefined,
    botForHandle: () => undefined,
    displayName: (b) => b.display_name || b.handle,
    afterWrite: async () => undefined,
    holdOrder,
    setHideDetails: async () => false,
    openProfile,
    profileRequest: null,
    closeProfile: () => undefined,
  };

  const api = {
    getModelBots: vi.fn().mockResolvedValue({ available: true, bots: SAMPLE_BOT_STATUSES }),
    getRunningAgents: vi.fn().mockResolvedValue({
      ok: true,
      agents: [],
      counts: { total: 9, active: 3, idle: 4, orphan: 2, by_backend: {} },
    }),
    listVibeAgents: vi.fn().mockResolvedValue({
      ok: true,
      default_agent_name: 'vibey',
      agents: [
        { id: 'a_main', name: 'main', backend: 'vibey', enabled: true, source: 'builtin', model: 'claude-opus-5-6', reasoning_effort: 'high', description: null, updated_at: '', bot: { handle: 'main', display_name: '歪比', builtin: true } },
        { id: 'a_cso', name: 'cso', backend: 'vibey', enabled: true, source: 'user', model: 'gemini-4-neon', reasoning_effort: 'medium', description: null, updated_at: '', bot: { handle: 'cso', display_name: '首席安全官', builtin: false } },
        { id: 'a_tpl', name: 'vibey', backend: 'vibey', enabled: true, source: 'builtin', model: 'claude-opus-5-6', reasoning_effort: 'high', description: null, updated_at: '', bot: null },
      ],
    }),
    connectWorkbenchEvents: vi.fn(() => vi.fn()),
    ...opts.api,
  } as unknown as ApiContextType;
  apiRef.current = api;

  const view = render(
    <I18nextProvider i18n={i18n}>
      <MemoryRouter initialEntries={['/agents']}>
        <InstanceAuthorizationContext.Provider
          value={{
            remote: role !== 'owner',
            authenticated: true,
            instanceKind: 'organization',
            instanceRole: role,
            capabilities,
            authorizationState: 'current',
            loading: false,
            authorId: null,
            reviseLatest: false,
            topicList: false,
          } as never}
        >
          <BotsContext.Provider value={botsState}>
            <IntelligencePage {...opts.props} />
            <LocationProbe />
          </BotsContext.Provider>
        </InstanceAuthorizationContext.Provider>
      </MemoryRouter>
    </I18nextProvider>,
  );

  return { view, api, openProfile, holdOrder, holdOrderRelease };
}

describe('IntelligencePage container', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh');
    vi.spyOn(modelsApi, 'listSources').mockResolvedValue(SAMPLE_SOURCES);
    vi.spyOn(modelsApi, 'getQuota').mockResolvedValue(SAMPLE_QUOTA);
    vi.spyOn(modelsApi, 'getBalance').mockResolvedValue(SAMPLE_BALANCE);
    vi.spyOn(document, 'hasFocus').mockReturnValue(true);
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    vi.useRealTimers();
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
  });

  it('sends zero restricted requests for a viewer and opens partner chat on tap', async () => {
    const { api } = renderPage({ role: 'viewer' });
    await screen.findByText('2 位伙伴。');

    expect(modelsApi.listSources).not.toHaveBeenCalled();
    expect(modelsApi.getQuota).not.toHaveBeenCalled();
    expect(modelsApi.getBalance).not.toHaveBeenCalled();
    expect(api.getModelBots).not.toHaveBeenCalled();
    expect(api.getRunningAgents).not.toHaveBeenCalled();
    expect(api.listVibeAgents).not.toHaveBeenCalled();

    expect(screen.queryByRole('button', { name: '添加' })).toBeNull();
    expect(screen.queryByText('模型网关')).toBeNull();
    expect(screen.queryByText('运行中')).toBeNull();
    expect(screen.queryByText('Agent 模板')).toBeNull();

    fireEvent.click(screen.getByText('首席安全官').closest('button')!);
    expect(screen.getByTestId('location').textContent).toBe('/chat/ses_cso');
  });

  it('degrades gracefully on 404 from /api/models/bots and /api/models/balance without claiming all well', async () => {
    vi.mocked(modelsApi.getBalance).mockRejectedValue(
      new ApiCallError('http_404', undefined, false, [], [], [], 404),
    );
    renderPage({
      api: {
        getModelBots: vi.fn().mockResolvedValue({ available: false }),
      },
    });

    await screen.findByText('暂时读不到模型状态。');
    // Fallback model from listVibeAgents appears on partner rows.
    expect(screen.getByText('Claude Opus 5.6 · 高')).toBeTruthy();
    expect(screen.getByText('gemini-4-neon · 中')).toBeTruthy();
    // 余额 section is omitted when balance returns 404.
    expect(screen.queryByText('余额')).toBeNull();
  });

  it('keeps last partner rows and shows unknown subtitle when a later /api/models/bots read fails', async () => {
    const getModelBots = vi
      .fn()
      .mockResolvedValueOnce({ available: true, bots: SAMPLE_BOT_STATUSES })
      .mockRejectedValueOnce(new Error('network blip'));

    renderPage({ api: { getModelBots } });
    await screen.findByText('2 位伙伴都有模型可用。');

    // Transition hidden -> visible so onPageReactivated fires a second read.
    await act(async () => {
      Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
      document.dispatchEvent(new Event('visibilitychange'));
      Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
      document.dispatchEvent(new Event('visibilitychange'));
      await Promise.resolve();
    });

    await screen.findByText('暂时读不到模型状态。');
    expect(screen.getByText('Claude Opus 5.6 · 高')).toBeTruthy();
  });

  it('renders first-load skeleton before reads settle and counts only active running sessions', async () => {
    let resolveRunning!: (value: unknown) => void;
    const runningPromise = new Promise((resolve) => {
      resolveRunning = resolve;
    });

    renderPage({
      api: {
        getRunningAgents: vi.fn().mockReturnValue(runningPromise),
      },
    });

    expect(document.querySelector('[data-intelligence-skeleton]')).not.toBeNull();
    expect(screen.queryByText('运行中')).toBeNull();

    await act(async () => {
      resolveRunning({
        ok: true,
        agents: [],
        counts: { total: 9, active: 3, idle: 4, orphan: 2, by_backend: {} },
      });
      await Promise.resolve();
    });

    await screen.findByText('运行中');
    const runningDoor = document.querySelector('[data-door="running"]');
    expect(runningDoor?.textContent).toContain('3');
    // Templates excludes the two Bot Agents, leaving only `vibey`.
    const templatesDoor = document.querySelector('[data-door="templates"]');
    expect(templatesDoor?.textContent).toContain('1');
  });

  it('renders negative balance in red with its sign and supports desktop selectedHandle + detail', async () => {
    renderPage({
      props: {
        wide: true,
        selectedHandle: 'cso',
        detail: <div data-testid="partner-detail-panel">Detail Panel</div>,
      },
    });

    await screen.findByTestId('partner-detail-panel');
    const selectedRow = document.querySelector('[data-partner="cso"]');
    expect(selectedRow?.getAttribute('aria-current')).toBe('true');
    expect(selectedRow?.className).toContain('session-row-selected');

    // Re-render without detail to inspect the negative balance row in the right column.
    cleanup();
    renderPage({ props: { wide: true } });
    const negAmount = await screen.findByText('-$12.50');
    expect(negAmount.className).toContain('text-destructive-ink');
  });

  it('does not poll while hidden and holds list order while pointer rests on partners', async () => {
    vi.useFakeTimers();
    const getModelBots = vi.fn().mockResolvedValue({ available: true, bots: SAMPLE_BOT_STATUSES });
    const getBalance = vi.mocked(modelsApi.getBalance);

    const { holdOrder, holdOrderRelease } = renderPage({
      api: { getModelBots },
    });

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(getModelBots).toHaveBeenCalledTimes(1);
    expect(getBalance).toHaveBeenCalledTimes(1);

    // Hide the tab and advance past 60s -> zero extra polls.
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
    act(() => {
      document.dispatchEvent(new Event('visibilitychange'));
    });
    await act(async () => {
      vi.advanceTimersByTime(120_000);
      await Promise.resolve();
    });
    expect(getModelBots).toHaveBeenCalledTimes(1);
    expect(getBalance).toHaveBeenCalledTimes(1);

    // Become visible again -> reactivates with an immediate read (call 2), then polls after 60s (call 3).
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'));
      await Promise.resolve();
    });
    expect(getModelBots).toHaveBeenCalledTimes(2);
    expect(getBalance).toHaveBeenCalledTimes(2);

    await act(async () => {
      vi.advanceTimersByTime(60_000);
      await Promise.resolve();
    });
    expect(getModelBots).toHaveBeenCalledTimes(3);
    expect(getBalance).toHaveBeenCalledTimes(3);

    // Pointer hold on partner list calls holdOrder and releases on leave.
    const partnersSection = document.querySelector('[data-partner="main"]')?.closest('section');
    expect(partnersSection).not.toBeNull();
    fireEvent.pointerEnter(partnersSection!);
    expect(holdOrder).toHaveBeenCalledTimes(1);
    fireEvent.pointerLeave(partnersSection!);
    expect(holdOrderRelease).toHaveBeenCalledTimes(1);
  });

  it('hides Add button for a member while keeping models/doors visible, and routes partner tap to chat', async () => {
    renderPage({ role: 'member' });
    await screen.findByText('2 位伙伴都有模型可用。');

    expect(screen.queryByRole('button', { name: '添加' })).toBeNull();
    expect(screen.getByText('模型网关')).toBeTruthy();
    expect(screen.getByText('运行中')).toBeTruthy();

    fireEvent.click(screen.getByText('首席安全官').closest('button')!);
    expect(screen.getByTestId('location').textContent).toBe('/chat/ses_cso');
  });

  it('opens /settings/models with settingsOverlayContinuationState so closing returns to Intelligence', async () => {
    renderPage();
    await screen.findByText('模型网关');

    fireEvent.click(document.querySelector('[data-door="gateway"]')!);
    expect(screen.getByTestId('location').textContent).toBe('/settings/models');
    expect(screen.getByTestId('location').getAttribute('data-origin')).toBe('/agents');

    fireEvent.click(document.querySelector('[data-balance="bal_1"]')!);
    expect(screen.getByTestId('location').textContent).toBe('/settings/models?balance=bal_1');
    expect(screen.getByTestId('location').getAttribute('data-origin')).toBe('/agents');
  });

  it('coalesces event-driven reads to at most once per 5s and defers while hidden', async () => {
    vi.useFakeTimers();
    let handlers: { onTurnStart?: () => void } | null = null;
    const getRunningAgents = vi.fn().mockResolvedValue({
      ok: true,
      agents: [],
      counts: { total: 1, active: 1, idle: 0, orphan: 0, by_backend: {} },
    });
    renderPage({
      api: {
        getRunningAgents,
        connectWorkbenchEvents: vi.fn((h) => {
          handlers = h;
          return vi.fn();
        }),
      },
    });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(getRunningAgents).toHaveBeenCalledTimes(1);

    // Burst of 3 events inside 5s -> 1 immediate + 1 trailing after 5s.
    await act(async () => {
      handlers?.onTurnStart?.();
      handlers?.onTurnStart?.();
      handlers?.onTurnStart?.();
      await Promise.resolve();
    });
    expect(getRunningAgents).toHaveBeenCalledTimes(2);
    await act(async () => {
      vi.advanceTimersByTime(5_000);
      await Promise.resolve();
    });
    expect(getRunningAgents).toHaveBeenCalledTimes(3);

    // Event while hidden -> deferred until visible.
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
    await act(async () => {
      handlers?.onTurnStart?.();
      vi.advanceTimersByTime(10_000);
      await Promise.resolve();
    });
    expect(getRunningAgents).toHaveBeenCalledTimes(3);

    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'));
      await Promise.resolve();
    });
    expect(getRunningAgents).toHaveBeenCalledTimes(4);
  });

  it('shows unread text when running-agents controller is unreachable and recovers on reactivation', async () => {
    const getRunningAgents = vi
      .fn()
      .mockResolvedValueOnce({ ok: false, unreachable: true, agents: [], counts: {} })
      .mockResolvedValueOnce({ ok: true, agents: [], counts: { total: 2, active: 2, idle: 0, orphan: 0, by_backend: {} } });

    renderPage({ api: { getRunningAgents } });
    await screen.findByText('运行中');
    await waitFor(() => {
      expect(document.querySelector('[data-door="running"]')?.textContent).toContain('读不到');
    });

    // Reactivating the page reconciles running count even with no SSE event.
    await act(async () => {
      Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
      document.dispatchEvent(new Event('visibilitychange'));
      Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
      document.dispatchEvent(new Event('visibilitychange'));
      await Promise.resolve();
    });

    await waitFor(() => {
      expect(document.querySelector('[data-door="running"]')?.textContent).toContain('2');
    });
  });

  it('caps pending rereads at 6 across in-flight refreshes and periodically refreshes settled quota', async () => {
    vi.useFakeTimers();
    let resolveNextQuota: ((value: QuotaSummary) => void) | null = null;
    const pendingQuota: QuotaSummary = {
      refresh_interval_seconds: 300,
      sources: [],
      pending: ['src_1'],
    };
    const getQuota = vi.mocked(modelsApi.getQuota).mockImplementation(() => {
      return new Promise<QuotaSummary>((resolve) => {
        resolveNextQuota = resolve;
      });
    });

    renderPage();
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(getQuota).toHaveBeenCalledTimes(1);

    // Resolve initial + 6 pending rereads; each subsequent reread stays in-flight (degraded) before resolving.
    for (let i = 0; i < 8; i += 1) {
      await act(async () => {
        resolveNextQuota?.(pendingQuota);
        resolveNextQuota = null;
        await Promise.resolve();
      });
      await act(async () => {
        vi.advanceTimersByTime(2_000);
        await Promise.resolve();
      });
    }
    // 1 initial + at most 6 pending rereads = 7 total (cap preserved across degraded states).
    expect(getQuota).toHaveBeenCalledTimes(7);

    // Once settled (no pending), periodic 5-minute visible refresh keeps quota current.
    await act(async () => {
      resolveNextQuota?.({ refresh_interval_seconds: 300, sources: [] });
      resolveNextQuota = null;
      await Promise.resolve();
    });
    await act(async () => {
      vi.advanceTimersByTime(5 * 60_000);
      await Promise.resolve();
    });
    expect(getQuota).toHaveBeenCalledTimes(8);
  });

  it('reads balance before /api/models/bots when returning from Settings', async () => {
    const order: string[] = [];
    let releaseBalance: ((value: BalanceSummary) => void) | null = null;
    vi.mocked(modelsApi.getBalance)
      .mockResolvedValueOnce(SAMPLE_BALANCE)
      .mockImplementationOnce(
        () =>
          new Promise<BalanceSummary>((resolve) => {
            order.push('balance:start');
            releaseBalance = (val) => {
              order.push('balance:end');
              resolve(val);
            };
          }),
      );
    const getModelBots = vi
      .fn()
      .mockResolvedValueOnce({ available: true, bots: SAMPLE_BOT_STATUSES })
      .mockImplementationOnce(async () => {
        order.push('bots:start');
        return { available: true, bots: SAMPLE_BOT_STATUSES };
      });

    renderPage({ api: { getModelBots } });
    await screen.findByText('模型网关');

    // Open Settings balance detail, then return to Intelligence (`/agents`).
    fireEvent.click(document.querySelector('[data-balance="bal_1"]')!);
    expect(screen.getByTestId('location').textContent).toBe('/settings/models?balance=bal_1');

    fireEvent.click(screen.getByTestId('go-back-agents'));
    expect(screen.getByTestId('location').textContent).toBe('/agents');

    await waitFor(() => expect(order).toEqual(['balance:start']));
    expect(getModelBots).toHaveBeenCalledTimes(1);

    await act(async () => {
      releaseBalance?.(SAMPLE_BALANCE);
      await Promise.resolve();
      await Promise.resolve();
    });

    await waitFor(() => expect(order).toEqual(['balance:start', 'balance:end', 'bots:start']));
  });
});
