// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { BotsContext, type BotsState } from '../../context/BotsContext';
import {
  InstanceAuthorizationContext,
  type InstanceAuthorizationValue,
} from '../../context/InstanceAuthorizationContext';
import { filterGraphSpawnedBy, type AgentGraphEdge, type AgentGraphNode } from '../../lib/agentGraph';
import type { Bot } from '../../lib/bots';
import { DENIED_INSTANCE_CAPABILITIES, OWNER_INSTANCE_CAPABILITIES } from '../../lib/sessionInfo';

const mockState = vi.hoisted(() => ({
  isDesktop: true,
}));

vi.mock('../../lib/useIsDesktop', () => ({
  useIsDesktop: () => mockState.isDesktop,
  isDesktopViewport: () => mockState.isDesktop,
}));

vi.mock('../../routePages', () => ({
  IntelligencePage: ({
    selectedHandle,
    detail,
  }: {
    topSlot?: React.ReactNode;
    selectedHandle?: string | null;
    detail?: React.ReactNode;
  }) => (
    <div data-testid="intelligence-page" data-selected={selectedHandle ?? ''}>
      {detail ? <div data-testid="intelligence-detail-slot">{detail}</div> : <div data-testid="intelligence-right-default">quota-balance-gateway</div>}
    </div>
  ),
  AgentsPage: ({ hidePartners }: { hidePartners?: boolean }) => {
    const loc = useLocation();
    return (
      <div
        data-testid="agents-page"
        data-hide-partners={String(Boolean(hidePartners))}
        data-search={loc.search}
      />
    );
  },
  PartnerAgentDetail: ({
    agentName,
    phone,
    onClose,
  }: {
    agentName: string;
    phone?: boolean;
    onClose: () => void;
  }) => (
    <div data-testid="partner-agent-detail" data-agent={agentName} data-phone={String(Boolean(phone))}>
      <button type="button" onClick={onClose}>close-detail</button>
    </div>
  ),
  WaitsPage: () => {
    const loc = useLocation();
    return <div data-testid="waits-page" data-search={loc.search} />;
  },
  HarnessPage: () => {
    const loc = useLocation();
    return <div data-testid="harness-page" data-search={loc.search} />;
  },
}));

import { AgentsRoute } from './AgentsRoute';
import { HarnessRoute } from './HarnessRoute';
import { isHarnessRunsRoute } from '../../lib/harnessRoutes';

const TEAM: Bot[] = [
  {
    handle: 'main',
    display_name: '歪比',
    avatar: { kind: 'mascot' },
    role: '',
    agent_name: 'main',
    session_id: 'ses_main',
    builtin: true,
    hide_details: true,
  },
  {
    handle: 'cso',
    display_name: '首席安全官',
    avatar: null,
    role: '',
    agent_name: 'cso',
    session_id: 'ses_cso',
    builtin: false,
    hide_details: true,
  },
];

function LocationReadout() {
  const loc = useLocation();
  return <div data-testid="location">{`${loc.pathname}${loc.search}`}</div>;
}

function renderRoutes(
  initialEntries: string[],
  opts: { auth?: InstanceAuthorizationValue; botsLoaded?: boolean; desktop?: boolean } = {},
) {
  mockState.isDesktop = opts.desktop ?? true;
  const auth: InstanceAuthorizationValue = opts.auth ?? {
    remote: false,
    instanceKind: null,
    instanceRole: 'owner',
    capabilities: OWNER_INSTANCE_CAPABILITIES,
  };
  const botsState: BotsState = {
    enabled: true,
    canManage: auth.capabilities.is_instance_owner,
    bots: opts.botsLoaded === false ? [] : TEAM,
    loaded: opts.botsLoaded ?? true,
    listed: opts.botsLoaded ?? true,
    mainBot: TEAM[0],
    limit: { count: 1, max: 8 },
    atLimit: false,
    statusBySession: {},
    botForSession: () => undefined,
    botForAgent: () => undefined,
    botForHandle: () => undefined,
    displayName: (b) => b.display_name || b.handle,
    afterWrite: async () => undefined,
    holdOrder: () => () => undefined,
    setHideDetails: async () => false,
    openProfile: () => undefined,
    profileRequest: null,
    closeProfile: () => undefined,
  };
  return render(
    <InstanceAuthorizationContext.Provider value={auth}>
      <BotsContext.Provider value={botsState}>
        <MemoryRouter initialEntries={initialEntries}>
          <LocationReadout />
          <Routes>
            <Route path="/agents" element={<AgentsRoute />} />
            <Route path="/harness" element={<HarnessRoute />} />
          </Routes>
        </MemoryRouter>
      </BotsContext.Provider>
    </InstanceAuthorizationContext.Provider>,
  );
}

beforeEach(() => {
  localStorage.clear();
  mockState.isDesktop = true;
});

afterEach(() => {
  cleanup();
});

describe('P5 turn-over: /agents routing', () => {
  it('opens Intelligence on bare /agents even when legacy avibe.agents.tab.v1 remembers running', () => {
    localStorage.setItem('avibe.agents.tab.v1', 'running');
    renderRoutes(['/agents']);

    expect(screen.getByTestId('intelligence-page')).toBeTruthy();
    expect(screen.getByTestId('intelligence-right-default')).toBeTruthy();
    expect(screen.queryByTestId('agents-page')).toBeNull();
  });

  it('opens partner settings in Intelligence right column on desktop, and close restores quota/balance/gateway', async () => {
    renderRoutes(['/agents?agent=cso'], { desktop: true });

    expect(screen.getByTestId('intelligence-page').getAttribute('data-selected')).toBe('cso');
    const detail = screen.getByTestId('partner-agent-detail');
    expect(detail.getAttribute('data-agent')).toBe('cso');
    expect(detail.getAttribute('data-phone')).toBe('false');

    fireEvent.click(screen.getByRole('button', { name: 'close-detail' }));
    await waitFor(() => {
      expect(screen.getByTestId('location').textContent).toBe('/agents');
    });
    expect(screen.getByTestId('intelligence-right-default')).toBeTruthy();
    expect(screen.queryByTestId('partner-agent-detail')).toBeNull();
  });

  it('opens partner settings one level down full-screen on phone', () => {
    renderRoutes(['/agents?agent=cso'], { desktop: false });

    expect(screen.queryByTestId('intelligence-page')).toBeNull();
    const detail = screen.getByTestId('partner-agent-detail');
    expect(detail.getAttribute('data-agent')).toBe('cso');
    expect(detail.getAttribute('data-phone')).toBe('true');
  });

  it('routes legacy /agents?tab=definitions&agent=<partner> to partner settings and non-partner templates to Agent 模板 without partners', () => {
    const r1 = renderRoutes(['/agents?tab=definitions&agent=cso'], { desktop: true });
    expect(screen.getByTestId('partner-agent-detail').getAttribute('data-agent')).toBe('cso');
    r1.unmount();

    const r2 = renderRoutes(['/agents?tab=definitions']);
    expect(screen.getByTestId('agents-page').getAttribute('data-hide-partners')).toBe('true');
    expect(screen.getByTestId('agents-page').getAttribute('data-search')).toBe('?tab=definitions');
    r2.unmount();

    const r3 = renderRoutes(['/agents?agent=vibey']);
    expect(screen.getByTestId('agents-page').getAttribute('data-hide-partners')).toBe('true');
    expect(screen.getByTestId('agents-page').getAttribute('data-search')).toBe('?agent=vibey');
    r3.unmount();

    renderRoutes(['/agents?tab=running&from=cso']);
    expect(screen.getByTestId('agents-page').getAttribute('data-search')).toBe('?tab=running&from=cso');
  });

  it('draws and reads nothing of the templates while it does not know yet whose name is asked for', () => {
    for (const url of ['/agents?agent=cso', '/agents?tab=definitions&agent=cso']) {
      const view = renderRoutes([url], { botsLoaded: false });
      expect(screen.queryByTestId('agents-page'), url).toBeNull();
      expect(screen.getByTestId('intelligence-page'), url).toBeTruthy();
      view.unmount();
    }
    // The templates themselves wait for nobody.
    renderRoutes(['/agents?tab=definitions'], { botsLoaded: false });
    expect(screen.getByTestId('agents-page')).toBeTruthy();
  });

  it('keeps a viewer on Intelligence viewer mode even if URL asks for ?tab=definitions, ?tab=running, or ?agent=', () => {
    const viewerAuth: InstanceAuthorizationValue = {
      remote: true,
      instanceKind: null,
      instanceRole: 'viewer',
      capabilities: {
        ...DENIED_INSTANCE_CAPABILITIES,
        can_read_instance: true,
        can_use_show_pages: true,
      },
    };
    for (const url of ['/agents', '/agents?tab=definitions', '/agents?tab=running', '/agents?agent=cso']) {
      const view = renderRoutes([url], { auth: viewerAuth });
      expect(screen.getByTestId('intelligence-page'), url).toBeTruthy();
      expect(screen.queryByTestId('agents-page'), url).toBeNull();
      expect(screen.queryByTestId('partner-agent-detail'), url).toBeNull();
      view.unmount();
    }
  });
});

describe('P5 turn-over: /harness routing & old links', () => {
  it.each([
    '/harness',
    '/harness?tab=tasks',
    '/harness?tab=watches',
    '/harness?tab=webhooks',
    '/harness?owner=ses_cso',
    '/harness?session=ses_cso',
    '/harness?tab=tasks&session=ses_cso',
    '/harness?tab=watches&session=ses_cso',
    '/harness?task=t_1',
    '/harness?watch=w_1',
    '/harness?tab=tasks&definition=t_1',
    '/harness?tab=watches&definition=w_1',
  ])('routes %s to WaitsPage (定时和等待)', (url) => {
    renderRoutes([url]);
    expect(screen.getByTestId('waits-page')).toBeTruthy();
    expect(screen.queryByTestId('harness-page')).toBeNull();
  });

  it.each([
    '/harness?tab=runs',
    '/harness?tab=runs&run=run_1',
    '/harness?tab=runs&session=ses_cso',
    '/harness?run=run_1',
  ])('routes %s to HarnessPage (Runs ledger)', (url) => {
    renderRoutes([url]);
    expect(screen.getByTestId('harness-page')).toBeTruthy();
    expect(screen.queryByTestId('waits-page')).toBeNull();
  });

  it('classifies URLSearchParams consistently via isHarnessRunsRoute', () => {
    expect(isHarnessRunsRoute(new URLSearchParams('tab=runs'))).toBe(true);
    expect(isHarnessRunsRoute(new URLSearchParams('tab=runs&run=r1'))).toBe(true);
    expect(isHarnessRunsRoute(new URLSearchParams('tab=tasks'))).toBe(false);
    expect(isHarnessRunsRoute(new URLSearchParams('tab=watches'))).toBe(false);
    expect(isHarnessRunsRoute(new URLSearchParams('tab=tasks&definition=d1'))).toBe(false);
    expect(isHarnessRunsRoute(new URLSearchParams('session=ses_1'))).toBe(false);
    expect(isHarnessRunsRoute(new URLSearchParams(''))).toBe(false);
  });
});

describe('P5 turn-over: /agents?tab=running&from=<handle> spawn filter', () => {
  const makeNode = (id: string, status: AgentGraphNode['status']): AgentGraphNode => ({
    session_id: id,
    title: id,
    agent_name: 'vibey',
    agent_backend: 'vibey',
    model: null,
    reasoning_effort: null,
    status,
    live: status === 'active' || status === 'idle',
    scope_id: null,
    project_id: null,
    scope_label: null,
    platform: null,
    workdir: null,
    openable_in_chat: true,
    created_at: '2026-12-25T00:00:00Z',
    last_active_at: null,
    elapsed_seconds: 10,
    run_counts: { total: 1, running: status === 'active' ? 1 : 0 },
  });

  it('keeps only active sessions spawned by the partner, excluding idle, self, and unrelated sessions', () => {
    const nodes = [
      makeNode('ses_cso', 'active'),
      makeNode('ses_active_child', 'active'),
      makeNode('ses_idle_child', 'idle'),
      makeNode('ses_other_active', 'active'),
      makeNode('ses_callback_only', 'active'),
    ];
    const edges: AgentGraphEdge[] = [
      { kind: 'spawn', from: 'ses_cso', to: 'ses_cso' },
      { kind: 'spawn', from: 'ses_cso', to: 'ses_active_child' },
      { kind: 'spawn', from: 'ses_cso', to: 'ses_idle_child' },
      { kind: 'spawn', from: 'ses_main', to: 'ses_other_active' },
      { kind: 'callback', from: 'ses_cso', to: 'ses_callback_only' },
    ];

    const filtered = filterGraphSpawnedBy(nodes, edges, [], 'ses_cso');
    expect(filtered.nodes.map((n) => n.session_id)).toEqual(['ses_active_child']);
    expect(filtered.triggerNodes).toEqual([]);

    // Unknown/missing partner session returns empty list.
    expect(filterGraphSpawnedBy(nodes, edges, [], null).nodes).toEqual([]);
  });
});
