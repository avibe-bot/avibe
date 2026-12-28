// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, useLocation, useNavigate } from 'react-router-dom';
import { I18nextProvider } from 'react-i18next';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import i18n from '@/i18n';
import { RouteSurfaceActivityBoundary } from '@/components/RouteSurfaceActivityBoundary';
import { ApiCallError, modelsApi } from '@/components/settings/models/modelsApi';
import { setSourceDetailsHidden } from '@/components/settings/models/sourcePrivacyPreference';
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
        {
          currency: 'USD',
          amount: 12345.6,
          topped_up: null,
          granted: null,
          daily_fall: null,
          days_left: null,
          state: 'ok',
          fetched_at: new Date().toISOString(),
          source_ids: ['src_relay'],
        },
        {
          currency: 'USD',
          amount: 0.004,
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
  botsListed?: boolean;
  surfaceActive?: boolean;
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
    listed: opts.botsListed ?? (opts.botsLoaded ?? true),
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

  const makeTree = (surfaceActive: boolean) => (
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
          <RouteSurfaceActivityBoundary active={surfaceActive}>
            <BotsContext.Provider value={botsState}>
              <IntelligencePage {...opts.props} />
              <LocationProbe />
            </BotsContext.Provider>
          </RouteSurfaceActivityBoundary>
        </InstanceAuthorizationContext.Provider>
      </MemoryRouter>
    </I18nextProvider>
  );

  const view = render(makeTree(opts.surfaceActive ?? true));
  const setSurfaceActive = (active: boolean) => view.rerender(makeTree(active));

  return { view, api, openProfile, holdOrder, holdOrderRelease, setSurfaceActive };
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

  it('names a model as the settings do, and only by its id until the catalog has answered', async () => {
    // What the server really gives: the sources know ids alone, the catalog of the partners' backend the names.
    vi.mocked(modelsApi.listSources).mockResolvedValue([{ ...SAMPLE_SOURCES[0], models: [{ id: 'claude-opus-5-6', display_name: null, origin: 'discovered' }] } as unknown as Source]);
    let answer: (value: unknown) => void = () => {};
    const readModelHubAgentCatalogForModelPicker = vi.fn(() => new Promise((resolve) => { answer = resolve; }));
    renderPage({ api: { readModelHubAgentCatalogForModelPicker } as unknown as Partial<ApiContextType> });
    expect((await screen.findByText('首席安全官')).closest('button')!.textContent).toContain('claude-opus-5-6');
    await waitFor(() => expect(readModelHubAgentCatalogForModelPicker).toHaveBeenCalledExactlyOnceWith('vibey'));
    await act(async () => answer({ backend: 'vibey', mode: 'hub', catalog_models: [{ id: 'claude-opus-5-6', display_name: 'Claude Opus 5.6', routeable: true }] }));
    await waitFor(() => expect(screen.getByText('首席安全官').closest('button')!.textContent).toContain('Claude Opus 5.6 · 极高'));
  });

  it('sends zero restricted requests for a viewer and opens partner chat on tap', async () => {
    const readModelHubAgentCatalogForModelPicker = vi.fn();
    const { api } = renderPage({ role: 'viewer', api: { readModelHubAgentCatalogForModelPicker } as unknown as Partial<ApiContextType> });
    await screen.findByText('2 位伙伴。');

    expect(modelsApi.listSources).not.toHaveBeenCalled();
    expect(modelsApi.getQuota).not.toHaveBeenCalled();
    expect(modelsApi.getBalance).not.toHaveBeenCalled();
    expect(api.getModelBots).not.toHaveBeenCalled();
    expect(api.getRunningAgents).not.toHaveBeenCalled();
    expect(api.listVibeAgents).not.toHaveBeenCalled();
    expect(readModelHubAgentCatalogForModelPicker).not.toHaveBeenCalled();

    expect(screen.queryByRole('button', { name: '添加' })).toBeNull();
    expect(screen.queryByText('模型网关')).toBeNull();
    expect(screen.queryByText('运行中')).toBeNull();
    expect(screen.queryByText('Agent 模板')).toBeNull();

    fireEvent.click(screen.getByText('首席安全官').closest('button')!);
    expect(screen.getByTestId('location').textContent).toBe('/chat/ses_cso');
  });

  it('degrades gracefully on 404 without reverting to skeleton or unmounting detail on retries', async () => {
    vi.useFakeTimers();
    vi.mocked(modelsApi.getBalance).mockRejectedValue(
      new ApiCallError('http_404', undefined, false, [], [], [], 404),
    );
    let resolveRetry: ((value: unknown) => void) | null = null;
    const getModelBots = vi
      .fn()
      .mockResolvedValueOnce({ available: false })
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveRetry = resolve;
          }),
      );

    renderPage({
      api: { getModelBots },
      props: {
        wide: true,
        selectedHandle: 'cso',
        detail: <div data-testid="partner-detail-panel">Detail Panel</div>,
      },
    });

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText('暂时读不到模型状态。')).toBeTruthy();
    const detailNodeBefore = screen.getByTestId('partner-detail-panel');

    // 60s retry hangs in flight: page must NOT revert to skeleton or unmount detail panel.
    await act(async () => {
      vi.advanceTimersByTime(60_000);
      await Promise.resolve();
    });
    expect(document.querySelector('[data-intelligence-skeleton]')).toBeNull();
    expect(screen.getByTestId('partner-detail-panel')).toBe(detailNodeBefore);
    expect(screen.getByText('暂时读不到模型状态。')).toBeTruthy();

    await act(async () => {
      resolveRetry?.({ available: false });
      await Promise.resolve();
    });
  });

  it('never reverts to "all have a model" while retrying after a failed /api/models/bots read', async () => {
    vi.useFakeTimers();
    let releaseRetry: ((value: unknown) => void) | null = null;
    const getModelBots = vi
      .fn()
      .mockResolvedValueOnce({ available: true, bots: SAMPLE_BOT_STATUSES })
      .mockRejectedValueOnce(new Error('outage'))
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            releaseRetry = resolve;
          }),
      );

    renderPage({ api: { getModelBots } });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText('2 位伙伴都有模型可用。')).toBeTruthy();

    // 1st poll fails -> subtitle becomes unknown.
    await act(async () => {
      vi.advanceTimersByTime(60_000);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText('暂时读不到模型状态。')).toBeTruthy();

    // 2nd poll hangs in flight -> subtitle MUST STAY unknown (never flash "all have a model").
    await act(async () => {
      vi.advanceTimersByTime(60_000);
      await Promise.resolve();
    });
    expect(screen.getByText('暂时读不到模型状态。')).toBeTruthy();
    expect(screen.queryByText('2 位伙伴都有模型可用。')).toBeNull();

    // When the retry finally succeeds, subtitle returns to healthy.
    await act(async () => {
      releaseRetry?.({ available: true, bots: SAMPLE_BOT_STATUSES });
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText('2 位伙伴都有模型可用。')).toBeTruthy();
  });

  it('ignores out-of-order slower /api/models/bots responses via sequence guard and draws stopped row red', async () => {
    let resolveFirst!: (val: unknown) => void;
    let resolveSecond!: (val: unknown) => void;
    let handlers: { onBotsChanged?: () => void } | null = null;
    const getModelBots = vi
      .fn()
      .mockImplementationOnce(() => new Promise((r) => { resolveFirst = r; }))
      .mockImplementationOnce(() => new Promise((r) => { resolveSecond = r; }));

    const stoppedStatuses: ModelBotStatus[] = [
      SAMPLE_BOT_STATUSES[0],
      {
        ...SAMPLE_BOT_STATUSES[1],
        state: 'interrupted',
        reason: 'gateway_off',
      },
    ];

    const { api } = renderPage({
      api: {
        getModelBots,
        connectWorkbenchEvents: vi.fn((h) => {
          handlers = h;
          return vi.fn();
        }),
      },
    });
    await act(async () => {
      await Promise.resolve();
    });
    expect(getModelBots).toHaveBeenCalledTimes(1);

    // `bots.changed` triggers both templates and `/api/models/bots` reads.
    const templatesBefore = vi.mocked(api.listVibeAgents).mock.calls.length;
    act(() => {
      handlers?.onBotsChanged?.();
    });
    expect(getModelBots).toHaveBeenCalledTimes(2);
    expect(vi.mocked(api.listVibeAgents).mock.calls.length).toBe(templatesBefore + 1);

    // Newer response settles FIRST with stopped status; older healthy response arrives LATER and must be ignored.
    await act(async () => {
      resolveSecond({ available: true, bots: stoppedStatuses });
      await Promise.resolve();
      await Promise.resolve();
    });
    await act(async () => {
      resolveFirst({ available: true, bots: SAMPLE_BOT_STATUSES });
      await Promise.resolve();
      await Promise.resolve();
    });

    const stoppedEl = document.querySelector('[data-stopped]');
    expect(stoppedEl).not.toBeNull();
    expect(stoppedEl?.className).toContain('text-destructive-ink');
    expect(stoppedEl?.textContent).toContain('模型网关未开启');
  });

  it('waits for sources, bots, templates, and up to 1.5s for slow quota/balance before showing placeholders', async () => {
    vi.useFakeTimers();
    let resolveSources!: (val: Source[]) => void;
    let resolveTemplates!: (val: unknown) => void;
    let resolveQuota!: (val: QuotaSummary) => void;
    let resolveBalance!: (val: BalanceSummary) => void;

    vi.mocked(modelsApi.listSources).mockImplementation(() => new Promise((r) => { resolveSources = r; }));
    vi.mocked(modelsApi.getQuota).mockImplementation(() => new Promise((r) => { resolveQuota = r; }));
    vi.mocked(modelsApi.getBalance).mockImplementation(() => new Promise((r) => { resolveBalance = r; }));

    renderPage({
      api: {
        listVibeAgents: vi.fn().mockImplementation(() => new Promise((r) => { resolveTemplates = r; })),
      },
    });

    await act(async () => {
      await Promise.resolve();
    });
    // Still in skeleton while sources and templates haven't settled (no false "0" templates).
    expect(document.querySelector('[data-intelligence-skeleton]')).not.toBeNull();

    await act(async () => {
      resolveSources(SAMPLE_SOURCES);
      resolveTemplates({ ok: true, default_agent_name: 'vibey', agents: [] });
      await Promise.resolve();
      await Promise.resolve();
    });
    // Within 1.5s, still waiting for quota & balance so doors don't jump immediately.
    expect(document.querySelector('[data-intelligence-skeleton]')).not.toBeNull();

    // After 1.5s, page paints with height-preserving placeholders for pending quota & balance.
    await act(async () => {
      vi.advanceTimersByTime(1_500);
      await Promise.resolve();
    });
    expect(document.querySelector('[data-intelligence-skeleton]')).toBeNull();
    expect(document.querySelector('[data-section-placeholder="quota"]')).not.toBeNull();
    expect(document.querySelector('[data-section-placeholder="balance"]')).not.toBeNull();

    await act(async () => {
      resolveQuota(SAMPLE_QUOTA);
      resolveBalance(SAMPLE_BALANCE);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(document.querySelector('[data-section-placeholder="quota"]')).toBeNull();
    expect(document.querySelector('[data-section-placeholder="balance"]')).toBeNull();
  });

  it('shows unread section cards when first quota or balance read fails instead of hiding them as empty', async () => {
    vi.mocked(modelsApi.getQuota).mockRejectedValue(new Error('quota unavailable'));
    vi.mocked(modelsApi.getBalance).mockRejectedValue(new Error('balance unavailable'));

    renderPage();
    await screen.findByText('暂时读不到额度。');
    expect(screen.getByText('暂时读不到余额。')).toBeTruthy();
  });

  it('formats money with formatMoney (negative red, grouped thousands, sub-cent <$0.01) and routes balance via modelHubBalancePath', async () => {
    renderPage({ props: { wide: true } });

    const negAmount = await screen.findByText('-$12.50');
    expect(negAmount.className).toContain('text-destructive-ink');
    expect(screen.getByText('$12,345.60')).toBeTruthy();
    expect(screen.getByText('<$0.01')).toBeTruthy();

    fireEvent.click(document.querySelector('[data-door="gateway"]')!);
    expect(screen.getByTestId('location').textContent).toBe('/settings/models');
    expect(screen.getByTestId('location').getAttribute('data-origin')).toBe('/agents');

    fireEvent.click(document.querySelector('[data-balance="bal_1"]')!);
    expect(screen.getByTestId('location').textContent).toBe('/balance/bal_1');
  });

  it('re-reads sources, quota, and balance->bots when Settings overlay closes, and polls sources+quota every 5m', async () => {
    vi.useFakeTimers();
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
      )
      .mockResolvedValue(SAMPLE_BALANCE);

    const getModelBots = vi
      .fn()
      .mockResolvedValueOnce({ available: true, bots: SAMPLE_BOT_STATUSES })
      .mockImplementationOnce(async () => {
        order.push('bots:start');
        return { available: true, bots: SAMPLE_BOT_STATUSES };
      })
      .mockResolvedValue({ available: true, bots: SAMPLE_BOT_STATUSES });

    const { setSurfaceActive } = renderPage({ api: { getModelBots } });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(modelsApi.listSources).toHaveBeenCalledTimes(1);
    expect(modelsApi.getQuota).toHaveBeenCalledTimes(1);

    // Settings overlay opens over Intelligence (`surfaceActive: false`) then closes (`surfaceActive: true`).
    setSurfaceActive(false);
    await act(async () => {
      vi.advanceTimersByTime(60_000);
      await Promise.resolve();
    });
    // No polling while Settings covers the page.
    expect(getModelBots).toHaveBeenCalledTimes(1);

    setSurfaceActive(true);
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(modelsApi.listSources).toHaveBeenCalledTimes(2);
    expect(modelsApi.getQuota).toHaveBeenCalledTimes(2);
    expect(order).toEqual(['balance:start']);
    expect(getModelBots).toHaveBeenCalledTimes(1);

    await act(async () => {
      releaseBalance?.(SAMPLE_BALANCE);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(order).toEqual(['balance:start', 'balance:end', 'bots:start']);

    // 5-minute visible poll refreshes sources and quota as well.
    await act(async () => {
      vi.advanceTimersByTime(5 * 60_000);
      await Promise.resolve();
    });
    expect(modelsApi.listSources).toHaveBeenCalledTimes(3);
    expect(modelsApi.getQuota).toHaveBeenCalledTimes(3);
  });

  it('holds quota order steady while pointer rests on quota section and updates on release', async () => {
    const quotaAFirst: QuotaSummary = {
      refresh_interval_seconds: 300,
      sources: [
        { source_id: 'q_a', vendor: 'anthropic', display_name: 'Anthropic', account_label: null, plan: null, fetched_at: new Date().toISOString(), state: 'ok', windows: [{ id: 'w', kind: 'weekly', label: 'w', used_pct: 80, window_seconds: 604800, resets_at: new Date(Date.now() + 3_600_000).toISOString() }] },
        { source_id: 'q_b', vendor: 'openai', display_name: 'OpenAI', account_label: null, plan: null, fetched_at: new Date().toISOString(), state: 'ok', windows: [{ id: 'w', kind: 'weekly', label: 'w', used_pct: 20, window_seconds: 604800, resets_at: new Date(Date.now() + 3_600_000).toISOString() }] },
      ],
    };
    const quotaBFirst: QuotaSummary = {
      refresh_interval_seconds: 300,
      sources: [
        { ...quotaAFirst.sources[0], windows: [{ ...quotaAFirst.sources[0].windows[0], used_pct: 10 }] },
        { ...quotaAFirst.sources[1], windows: [{ ...quotaAFirst.sources[1].windows[0], used_pct: 95 }] },
      ],
    };
    vi.mocked(modelsApi.getQuota)
      .mockResolvedValueOnce(quotaAFirst)
      .mockResolvedValueOnce(quotaBFirst);

    const { setSurfaceActive } = renderPage();
    await screen.findByText('Anthropic');
    const getQuotaOrder = () =>
      Array.from(document.querySelectorAll('[data-quota]')).map((el) => el.getAttribute('data-quota'));
    expect(getQuotaOrder()).toEqual(['q_a', 'q_b']);

    // Rest pointer on quota section and trigger a refresh that reverses urgency.
    const quotaSection = document.querySelector('[data-quota="q_a"]')?.closest('section');
    if (!quotaSection) throw new Error('expected quota section');
    fireEvent.pointerEnter(quotaSection);
    setSurfaceActive(false);
    setSurfaceActive(true);
    await waitFor(() => expect(modelsApi.getQuota).toHaveBeenCalledTimes(2));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    // Order stays held while pointer rests.
    expect(getQuotaOrder()).toEqual(['q_a', 'q_b']);

    // Releasing pointer allows the new order to settle.
    fireEvent.pointerLeave(quotaSection);
    await waitFor(() => expect(getQuotaOrder()).toEqual(['q_b', 'q_a']));
  });

  it('caps pending rereads at 6 even with delayed in-flight responses', async () => {
    vi.useFakeTimers();
    let resolveNextQuota: ((value: QuotaSummary) => void) | null = null;
    const pendingQuota: QuotaSummary = {
      refresh_interval_seconds: 300,
      sources: [],
      pending: ['src_1'],
    };
    const getQuota = vi.mocked(modelsApi.getQuota).mockImplementation(
      () => new Promise<QuotaSummary>((resolve) => { resolveNextQuota = resolve; }),
    );

    renderPage();
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(getQuota).toHaveBeenCalledTimes(1);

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
    expect(getQuota).toHaveBeenCalledTimes(7);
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
      await Promise.resolve();
    });
    expect(getRunningAgents).toHaveBeenCalledTimes(1);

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

  it('hides Add button for a member while keeping models/doors visible, and routes partner tap to chat', async () => {
    renderPage({ role: 'member' });
    await screen.findByText('2 位伙伴都有模型可用。');

    expect(screen.queryByRole('button', { name: '添加' })).toBeNull();
    expect(screen.getByText('模型网关')).toBeTruthy();
    expect(screen.getByText('运行中')).toBeTruthy();

    fireEvent.click(screen.getByText('首席安全官').closest('button')!);
    expect(screen.getByTestId('location').textContent).toBe('/chat/ses_cso');
  });

  it('renders 已重置，等待刷新 instead of 100% 剩余 for reset-passed limits and quota, red $0 balance, and 总限额', async () => {
    const pastIso = new Date(Date.now() - 30 * 60_000).toISOString();
    const fetchedIso = new Date(Date.now() - 90 * 60_000).toISOString();
    vi.spyOn(modelsApi, 'getBalance').mockResolvedValue({
      refresh_interval_seconds: 300,
      unsupported: [],
      pending: [],
      accounts: [
        {
          id: 'bal_reset',
          kind: 'direct',
          host: 'open.bigmodel.cn',
          display_name: 'Zhipu AI',
          state: 'ok',
          error_key: null,
          fetched_at: fetchedIso,
          balances: [],
          sources: [
            {
              source_id: 's_reset',
              display_name: 'Zhipu AI',
              vendor: 'zhipuai',
              state: 'ok',
              error_key: null,
              fetched_at: fetchedIso,
              basis: 'plan',
              limits: [
                { period: 'total', limit: null, used: null, remaining: null, used_pct: 90, resets_at: pastIso },
              ],
              expires_at: null,
              expiry_known: false,
              today_spend: null,
              month_spend: null,
              currency: null,
            },
          ],
        },
        {
          id: 'bal_zero',
          kind: 'relay',
          host: 'zero.example.com',
          display_name: null,
          state: 'ok',
          error_key: null,
          fetched_at: fetchedIso,
          balances: [
            {
              currency: 'USD',
              amount: 0,
              topped_up: null,
              granted: null,
              daily_fall: null,
              days_left: null,
              state: 'ok',
              fetched_at: fetchedIso,
              source_ids: ['s_zero'],
            },
          ],
          sources: [],
        },
      ],
    });
    vi.spyOn(modelsApi, 'getQuota').mockResolvedValue({
      refresh_interval_seconds: 300,
      sources: [
        {
          source_id: 'q_reset',
          vendor: 'anthropic',
          display_name: 'Anthropic',
          plan: 'max',
          fetched_at: fetchedIso,
          state: 'ok',
          windows: [
            { id: 'w5h', kind: 'session', label: '5h', used_pct: 85, window_seconds: 18000, resets_at: pastIso },
          ],
        },
      ],
    });

    renderPage();
    const resetRow = await waitFor(() => {
      const el = document.querySelector('[data-balance="bal_reset"]');
      expect(el).toBeTruthy();
      return el as HTMLElement;
    });
    expect(resetRow.textContent).toContain('已重置，等待刷新');
    expect(resetRow.textContent).not.toContain('100% 剩余');
    expect(resetRow.textContent).toContain('总限额');

    const zeroRow = document.querySelector('[data-balance="bal_zero"]') as HTMLElement;
    expect(zeroRow).toBeTruthy();
    expect(zeroRow.querySelector('.text-destructive-ink')?.textContent).toBe('$0');

    const quotaRow = document.querySelector('[data-quota="q_reset"]') as HTMLElement;
    expect(quotaRow).toBeTruthy();
    expect(quotaRow.textContent).toContain('已重置，等待刷新');
    expect(quotaRow.textContent).not.toContain('100% 剩余');
  });

  describe('the eye that hides accounts and addresses', () => {
    const EMAIL = 'lin@example.com';
    /** Two subscriptions of one provider: only then a row says whose it is. */
    const twoGemini = (labels: [string | null, string | null], used_pct = 40): QuotaSummary => ({
      refresh_interval_seconds: 300,
      sources: labels.map((account_label, index) => ({
        source_id: `q_g${index}`,
        vendor: 'gemini',
        display_name: 'Gemini',
        account_label,
        plan: null,
        fetched_at: new Date().toISOString(),
        state: 'ok',
        windows: [{
          id: 'w', kind: 'weekly', label: 'w', used_pct: index === 0 ? used_pct : 10, window_seconds: 604800,
          resets_at: new Date(Date.now() + 3_600_000).toISOString(),
        }],
      })),
    });
    const direct = (display_name: string, days_left: number | null): BalanceSummary => ({
      ...SAMPLE_BALANCE,
      accounts: [{
        ...SAMPLE_BALANCE.accounts[0], id: 'bal_direct', kind: 'direct', host: 'api.example.com', display_name,
        balances: [{ ...SAMPLE_BALANCE.accounts[0].balances[1], days_left }],
      }],
    });
    const eyes = () => screen.queryAllByRole('button', { name: /隐藏账号和 API 连接信息|显示账号和 API 连接信息/ });

    afterEach(() => setSourceDetailsHidden(false));

    it('stands once, at 额度, and one tap hides the accounts and hosts of both lists and shows them again', async () => {
      vi.mocked(modelsApi.getQuota).mockResolvedValue(twoGemini([EMAIL, null]));
      const { view } = renderPage();
      await screen.findByText(EMAIL);
      expect(screen.getByText('relay.example.com')).toBeTruthy();
      expect(eyes()).toHaveLength(1);
      expect(eyes()[0].closest('section')!.querySelector('h2')!.textContent).toBe('额度');

      fireEvent.click(eyes()[0]);
      expect(view.container.innerHTML).not.toContain(EMAIL);
      expect(view.container.innerHTML).not.toContain('relay.example.com');
      expect(screen.getAllByText('已隐藏')).toHaveLength(2);
      expect(screen.getAllByText('Gemini')).toHaveLength(2);
      expect(screen.getByText('账号 1')).toBeTruthy();
      expect(screen.getByText('60% 剩余')).toBeTruthy();
      expect(screen.getByTestId('location').textContent).toBe('/agents');

      fireEvent.click(eyes()[0]);
      expect(screen.getByText(EMAIL)).toBeTruthy();
      expect(screen.getByText('relay.example.com')).toBeTruthy();
    });

    it('stands at 余额 where there is no quota, and nowhere where nothing can be hidden', async () => {
      const first = renderPage();
      await screen.findByText('relay.example.com');
      expect(eyes()).toHaveLength(1);
      expect(eyes()[0].closest('section')!.querySelector('h2')!.textContent).toBe('余额');
      first.view.unmount();

      vi.mocked(modelsApi.getQuota).mockResolvedValue(twoGemini([null, null]));
      vi.mocked(modelsApi.getBalance).mockResolvedValue(direct('DeepSeek', null));
      renderPage();
      await screen.findByText('60% 剩余');
      expect(screen.getByText('DeepSeek')).toBeTruthy();
      expect(eyes()).toHaveLength(0);
    });

    it('is the switch of the Model Hub, and the sentences above name no address either', async () => {
      vi.mocked(modelsApi.getQuota).mockResolvedValue(twoGemini([EMAIL, null], 100));
      const via = { ...SAMPLE_BOT_STATUSES[0], usual: false, current_source: { id: 'src_relay', display_name: 'relay.example.com' } };
      const { view } = renderPage({
        api: { getModelBots: vi.fn().mockResolvedValue({ available: true, bots: [via, SAMPLE_BOT_STATUSES[1]] }) },
      });
      await screen.findByText(/现在走 relay\.example\.com/);
      await screen.findByText(new RegExp(`Gemini（${EMAIL}） 订阅已用完`));
      act(() => setSourceDetailsHidden(true));
      expect(view.container.textContent).not.toContain('relay.example.com');
      expect(view.container.textContent).not.toContain(EMAIL);
      expect(view.container.textContent).toContain('现在走 已隐藏');
      expect(view.container.textContent).toContain('Gemini（已隐藏） 订阅已用完');
    });

    it('hides a source called after its address in every row and sentence, and leaves a chosen name', async () => {
      const named = twoGemini([EMAIL, null]);
      named.sources[0].display_name = '林的工作号';
      named.sources.push({ ...named.sources[1], source_id: 'q_own', vendor: 'custom', display_name: '192.168.1.10:8080' });
      vi.mocked(modelsApi.getQuota).mockResolvedValue(named);
      vi.mocked(modelsApi.getBalance).mockResolvedValue(direct('Relay.example.com', 2));
      const stopped = {
        ...SAMPLE_BOT_STATUSES[1], state: 'interrupted', reason: 'credential_expired',
        action_source: { id: 'src_x', display_name: 'my-relay:9000' }, current_source: null,
      } as unknown as ModelBotStatus;
      const { view } = renderPage({
        api: { getModelBots: vi.fn().mockResolvedValue({ available: true, bots: [SAMPLE_BOT_STATUSES[0], stopped] }) },
      });
      await screen.findByText('192.168.1.10:8080');
      const addresses = ['192.168.1.10:8080', 'Relay.example.com', 'my-relay:9000'];
      for (const address of addresses) expect(view.container.textContent).toContain(address);
      fireEvent.click(eyes()[0]);
      for (const address of addresses) expect(view.container.innerHTML).not.toContain(address);
      expect(screen.getByText('林的工作号')).toBeTruthy();
    });

    it('stands at 伙伴 where only a line there carries an address', async () => {
      vi.mocked(modelsApi.getBalance).mockResolvedValue({ ...SAMPLE_BALANCE, accounts: [] });
      const via = { ...SAMPLE_BOT_STATUSES[0], usual: false, current_source: { id: 'src_relay', display_name: 'localhost' } };
      const { view } = renderPage({
        api: { getModelBots: vi.fn().mockResolvedValue({ available: true, bots: [via, SAMPLE_BOT_STATUSES[1]] }) },
      });
      await screen.findByText(/现在走 localhost/);
      expect(eyes()).toHaveLength(1);
      expect(eyes()[0].closest('section')!.querySelector('h2')!.textContent).toBe('伙伴');
      fireEvent.click(eyes()[0]);
      expect(view.container.textContent).not.toContain('localhost');
      expect(eyes()).toHaveLength(1);
    });
  });
});
