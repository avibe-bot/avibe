/* @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import { MemoryRouter, useLocation } from 'react-router-dom';

import { BotsContext, type BotsState } from '../../context/BotsContext';
import { InstanceAuthorizationContext } from '../../context/InstanceAuthorizationContext';
import type { Bot } from '../../lib/bots';
import type { VibeAgentBrief, WorkbenchEventHandlers, WorkbenchProject } from '../../context/ApiContext';
import type { InstanceCapabilities, InstanceRole } from '../../lib/sessionInfo';
import { OWNER_INSTANCE_CAPABILITIES } from '../../lib/sessionInfo';
import { RouteSurfaceActiveContext } from '../../lib/routeSurfaceActivity';
import { invalidateEffortMenus } from '../../lib/modelLabelMemory';
import { capabilitiesFor, USE_WITHOUT_MANAGE_CAPABILITIES } from '../../lib/testing/instanceRoleCapabilities';
import { modelsApi } from '../settings/models/modelsApi';
import type { AgentSupply } from '../settings/models/types';
import { AgentsPage, PartnerAgentDetail } from './AgentsPage';

// The Add model dialog loads on demand (lib/useAddModelDialog); have its code here before a case opens it.
// cmdk scrolls its highlighted row into view; jsdom implements no scrolling.
beforeAll(async () => {
  Element.prototype.scrollIntoView = vi.fn();
  await import('../settings/models/AddModelsDialog');
});

type FakeApi = {
  listVibeAgents: ReturnType<typeof vi.fn>;
  getVibeAgent: ReturnType<typeof vi.fn>;
  getVibeAgentOnboarding: ReturnType<typeof vi.fn>;
  onboardVibeAgents: ReturnType<typeof vi.fn>;
  updateVibeAgent: ReturnType<typeof vi.fn>;
  removeVibeAgent: ReturnType<typeof vi.fn>;
  getRunningAgents: ReturnType<typeof vi.fn>;
  listProjects: ReturnType<typeof vi.fn>;
  createSession: ReturnType<typeof vi.fn>;
  connectWorkbenchEvents: ReturnType<typeof vi.fn>;
  readModelHubAgentCatalogForModelPicker: ReturnType<typeof vi.fn>;
  removeBot: ReturnType<typeof vi.fn>;
  getBotRemovalCounts: ReturnType<typeof vi.fn>;
};

const apiRef = vi.hoisted(() => ({ current: null as FakeApi | null }));
const showToast = vi.hoisted(() => vi.fn());
let handlers: WorkbenchEventHandlers | null = null;

vi.stubGlobal('ResizeObserver', class {
  observe() {}
  unobserve() {}
  disconnect() {}
});

vi.mock('../../context/ApiContext', async () => {
  const actual = await vi.importActual<typeof import('../../context/ApiContext')>('../../context/ApiContext');
  return { ...actual, useApi: () => apiRef.current };
});

vi.mock('../../context/ToastContext', () => ({ useToast: () => ({ showToast }) }));
vi.mock('./CapabilityTabs', () => ({ CapabilityTabs: () => null }));
// What the catalog answers for this render. The default is an empty list, which
// is every test that types its own model; a test about per-model efforts states
// the entries the Hub catalog would have projected.
type FakeModelCatalog = {
  models: string[];
  reasoningOptions?: Record<string, { value: string; label: string }[]>;
  effortMenus?: Record<string, { omitted: string[]; not_on: Record<string, string[]>; aliases?: Record<string, string> }>;
  hubUnread?: true;
  catalogRefreshPending?: boolean;
};
let modelCatalog: FakeModelCatalog = { models: [] };
let modelCatalogReads = 0;
let deferModelReads = false;
const pendingModelReads: (() => void)[] = [];

vi.mock('../../lib/backendModels', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../lib/backendModels')>()),
  loadBackendModelsWithRefresh: (_api: unknown, _backend: string, onLoaded: (payload: FakeModelCatalog) => void) => {
    modelCatalogReads += 1;
    const catalog = modelCatalog;
    // As the real loader: a cancelled read never answers.
    let cancelled = false;
    const answer = () => { if (!cancelled) onLoaded(catalog); };
    if (deferModelReads) pendingModelReads.push(answer);
    else answer();
    return () => { cancelled = true; };
  },
}));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, values?: Record<string, unknown>) => {
      if (!values) return key;
      const { defaultValue: _defaultValue, ...rest } = values;
      return Object.keys(rest).length > 0 ? `${key}:${JSON.stringify(rest)}` : key;
    },
  }),
}));

const brief = (name: string, description: string): VibeAgentBrief => ({
  id: `id-${name}`,
  name,
  display_name: name,
  description,
  backend: 'codex',
  model: null,
  reasoning_effort: null,
  enabled: true,
  archived: false,
  archived_at: null,
  source: 'custom',
  updated_at: '2026-08-21T00:00:00Z',
});

const listResult = (agents: VibeAgentBrief | VibeAgentBrief[]) => ({
  ok: true,
  agents: Array.isArray(agents) ? agents : [agents],
  default_agent_name: Array.isArray(agents) ? agents[0]?.name ?? null : agents.name,
});

const fullAgent = (briefAgent: VibeAgentBrief, systemPrompt: string) => ({
  ok: true,
  default_agent_name: briefAgent.name,
  agent: {
    ...briefAgent,
    model: briefAgent.model ?? 'gpt-5',
    reasoning_effort: briefAgent.reasoning_effort ?? 'medium',
    system_prompt: systemPrompt,
    created_at: '2026-08-21T00:00:00Z',
    metadata: {},
  },
});

// What the selected Agent's panel shows for a field: an editable field by its
// value, or, where the reader cannot change it, the same value as text.
function queryShown(text: string): HTMLElement | null {
  const field = screen.queryByDisplayValue(text);
  if (field) return field;
  const panel = document.querySelector('aside');
  return panel ? within(panel as HTMLElement).queryByText(text) : null;
}

function shown(text: string): HTMLElement {
  return queryShown(text) ?? screen.getByDisplayValue(text);
}

const findShown = (text: string) => waitFor(() => shown(text));

// AgentDetailPanel loads its backend model catalog in a passive useEffect;
// until that read settles, `[data-effort-field]` renders the disabled fallback
// ladder and `modelCatalogReads` is still 0. Wait for the read and its commit
// before asserting catalog-derived effort/model UI or counting subsequent reads.
const waitForModelCatalogReady = () => waitFor(() => {
  expect(modelCatalogReads).toBeGreaterThan(0);
  const effortField = document.querySelector('[data-effort-field]');
  if (effortField) {
    const buttons = within(effortField as HTMLElement).queryAllByRole('button') as HTMLButtonElement[];
    expect(buttons.every((button) => !button.disabled)).toBe(true);
  }
});

const deferred = <T,>() => {
  let resolve!: (value: T) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<T>((next, fail) => {
    resolve = next;
    reject = fail;
  });
  return { promise, resolve, reject };
};

function makeApi(
  listVibeAgents: FakeApi['listVibeAgents'],
  getVibeAgent: FakeApi['getVibeAgent'] = vi.fn().mockResolvedValue({ ok: false }),
  getVibeAgentOnboarding: FakeApi['getVibeAgentOnboarding'] = vi.fn().mockResolvedValue({ available: false }),
  onboardVibeAgents: FakeApi['onboardVibeAgents'] = vi.fn().mockResolvedValue({ available: false }),
  updateVibeAgent: FakeApi['updateVibeAgent'] = vi.fn().mockResolvedValue({ ok: false }),
  removeVibeAgent: FakeApi['removeVibeAgent'] = vi.fn().mockResolvedValue({ ok: true }),
): FakeApi {
  return {
    listVibeAgents,
    getVibeAgent,
    getVibeAgentOnboarding,
    onboardVibeAgents,
    updateVibeAgent,
    removeVibeAgent,
    getRunningAgents: vi.fn().mockResolvedValue({ ok: true, counts: { total: 2 } }),
    listProjects: vi.fn().mockResolvedValue({ projects: [] }),
    createSession: vi.fn().mockResolvedValue({ id: 'ses_created' }),
    connectWorkbenchEvents: vi.fn((next: WorkbenchEventHandlers) => {
      handlers = next;
      return vi.fn();
    }),
    // No Model Hub record: the model field offers no Add model exit.
    readModelHubAgentCatalogForModelPicker: vi.fn().mockResolvedValue(null),
    removeBot: vi.fn().mockResolvedValue(undefined),
    getBotRemovalCounts: vi.fn().mockResolvedValue({ waits: 0, stoppedCommands: 0, groups: 0, direct: 0 }),
  };
}

const MEMBER_CAPABILITIES = capabilitiesFor('member');

const project = (id: string, canChat: boolean): WorkbenchProject => ({
  id,
  scope_id: `proj_${id}`,
  display_name: `project ${id}`,
  folder_path: `/tmp/${id}`,
  created_at: '2026-08-21T00:00:00Z',
  last_active_at: null,
  archived: false,
  capabilities: { can_chat: canChat, has_folder: true },
});

function renderPage(
  api: FakeApi,
  {
    remote = false,
    instanceKind = null,
    instanceRole = 'owner' as InstanceRole,
    canManageAgents = false,
    capabilities,
    entry = '/agents',
    bots,
    element = <AgentsPage />,
  }: {
    remote?: boolean;
    instanceKind?: 'organization' | 'personal' | null;
    instanceRole?: InstanceRole;
    canManageAgents?: boolean;
    capabilities?: InstanceCapabilities;
    entry?: string;
    /** The Owner's live Bot list; absent, the page has no Bots (as for anyone but the Owner). */
    bots?: BotsState;
    element?: React.ReactNode;
  } = {},
) {
  apiRef.current = api;
  const effectiveCapabilities = capabilities ?? { ...OWNER_INSTANCE_CAPABILITIES, can_manage_agents: canManageAgents };
  const page = (
    <InstanceAuthorizationContext.Provider
      value={{ remote, instanceKind, instanceRole, capabilities: effectiveCapabilities }}
    >
      <MemoryRouter initialEntries={[entry]}>
        {element}
      </MemoryRouter>
    </InstanceAuthorizationContext.Provider>
  );
  return render(bots ? <BotsContext.Provider value={bots}>{page}</BotsContext.Provider> : page);
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  apiRef.current = null;
  handlers = null;
  showToast.mockReset();
  modelCatalog = { models: [] };
  invalidateEffortMenus();
  modelCatalogReads = 0;
  deferModelReads = false;
  pendingModelReads.length = 0;
});

describe('AgentsPage load requests follow the rank that can serve them', () => {
  it('does not request the Owner-only onboarding inventory for a member', async () => {
    const listVibeAgents = vi.fn().mockResolvedValue(listResult(brief('claude', '')));
    const api = makeApi(listVibeAgents);
    const view = renderPage(api, {
      remote: true,
      instanceKind: 'organization',
      instanceRole: 'member',
      capabilities: MEMBER_CAPABILITIES,
    });

    await waitFor(() => expect(api.listVibeAgents).toHaveBeenCalled());
    await waitFor(() => expect(api.getVibeAgent).toHaveBeenCalled());
    expect(api.getVibeAgentOnboarding).not.toHaveBeenCalled();
    view.unmount();
  });

  it('still requests the onboarding inventory for the instance owner', async () => {
    const listVibeAgents = vi.fn().mockResolvedValue(listResult(brief('claude', '')));
    const api = makeApi(listVibeAgents);
    const view = renderPage(api, {
      remote: true,
      instanceKind: 'organization',
      instanceRole: 'owner',
      capabilities: OWNER_INSTANCE_CAPABILITIES,
    });

    await waitFor(() => expect(api.getVibeAgentOnboarding).toHaveBeenCalled());
    view.unmount();
  });
});

describe('AgentsPage contextual selection', () => {
  it('marks an enabled Agent the gateway reports without a model, as the Models page does', async () => {
    // The built-in Vibey Agent exists before Model Hub gives it a model.
    vi.spyOn(modelsApi, 'listAgents').mockResolvedValue([
      {
        backend: 'vibey', cli_present: false, mode: 'hub', menu_kind: 'fixed',
        named_agents: [{ name: 'vibey', effective_model_id: null, supply_status: null }],
      },
      {
        backend: 'codex', cli_present: true, mode: 'hub', menu_kind: 'fixed',
        named_agents: [{ name: 'codex', effective_model_id: 'gpt-5', supply_status: 'ok' }],
      },
    ] as AgentSupply[]);
    const api = makeApi(vi.fn().mockResolvedValue(listResult([
      { ...brief('vibey', 'Default Agent'), backend: 'vibey' },
      { ...brief('codex', ''), model: 'gpt-5' },
    ])));
    renderPage(api);
    const row = (name: string) => screen.getAllByText(name).find((node) => node.closest('button'))!.closest('button')!;

    await waitFor(() => expect(
      within(row('vibey')).getByText('settings.models.gateway.agentIssues.modelMissing'),
    ).toBeTruthy());
    expect(within(row('codex')).queryByText('settings.models.gateway.agentIssues.modelMissing')).toBeNull();
  });

  it('lists, selects and edits a Vibey Agent without a native import option or CLI detail', async () => {
    const agent = { ...brief('local-helper', 'before'), backend: 'vibey' };
    const changed = { ...agent, description: 'updated in place' };
    const updateVibeAgent = vi.fn().mockResolvedValue(fullAgent(changed, 'prompt'));
    const api = makeApi(
      vi.fn().mockResolvedValue(listResult(agent)),
      vi.fn().mockResolvedValue(fullAgent(agent, 'prompt')),
      undefined, undefined, updateVibeAgent,
    );
    renderPage(api, { canManageAgents: true, entry: '/agents?agent=local-helper' });
    expect(await screen.findByText('Vibey')).toBeTruthy();
    const row = screen.getAllByText('local-helper').find((node) => node.closest('button'))?.closest('button');
    expect(row).toBeTruthy();
    fireEvent.click(row!);
    const description = await findShown('before');
    fireEvent.change(description, { target: { value: 'updated in place' } });
    fireEvent.blur(description);
    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledWith('local-helper', { description: 'updated in place' }));
    expect(screen.queryByText(/Vibey CLI/)).toBeNull();
    // The panel names its backend by the catalog's display name, under the title.
    expect(within(document.querySelector('aside') as HTMLElement).getByText('Vibey')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'agents.import' }));
    expect(screen.queryByText('agents.importFrom:{"backend":"Vibey"}')).toBeNull();
    // Display names are not translation-key suffixes: a catalog brand change
    // must keep the native import actions translated and correctly scoped.
    for (const label of ['Claude Code', 'OpenCode', 'Codex']) {
      expect(screen.getByText(`agents.importFrom:{"backend":"${label}"}`)).toBeTruthy();
    }
  });

  // The built-in Vibey is part of the platform: model, effort and prompt
  // stay editable, but nothing turns it off, so it has no switch at all
  // (ui/design: agents/bots-redesign/default-agent). Another Agent on its backend is ordinary.
  it.each([
    ['vibey', 'builtin', { builtin: true, builtin_default: true, lock_delete: true }, true],
    ['local-helper', 'custom', {}, false],
  ])('offers the enable switch of %s only when it is not the built-in Vibey', async (name, source, metadata, locked) => {
    const agent = { ...brief(name, 'vibey agent'), backend: 'vibey', source };
    const full = fullAgent(agent, 'prompt');
    const api = makeApi(
      vi.fn().mockResolvedValue(listResult(agent)),
      vi.fn().mockResolvedValue({ ...full, agent: { ...full.agent, metadata } }),
    );
    renderPage(api, { canManageAgents: true, entry: `/agents?agent=${name}` });

    await findShown('vibey agent');
    const toggle = screen.queryByRole('switch', { name: 'agents.detail.enabled' });
    expect(toggle === null).toBe(locked);
    if (toggle) expect(toggle.hasAttribute('disabled')).toBe(false);
  });

  it('opens the Agent named by ?agent= instead of the default one', async () => {
    const agentA = brief('agent-a', 'A');
    const agentB = brief('agent-b', 'B');
    const getVibeAgent = vi.fn().mockImplementation((name: string) =>
      Promise.resolve(fullAgent(name === 'agent-b' ? agentB : agentA, `${name} loaded`)));
    const api = makeApi(vi.fn().mockResolvedValue(listResult([agentA, agentB])), getVibeAgent);
    const view = renderPage(api, { entry: '/agents?agent=agent-b' });

    await waitFor(() => expect(shown('B')).toBeTruthy());
    // The default selection never runs: a read for `agent-a` would be spent on
    // a panel the param immediately replaces.
    expect(getVibeAgent.mock.calls.map(([name]) => name)).toEqual(['agent-b']);
    view.unmount();
  });

  it('stays among the templates when another one is chosen after ?agent= opened the page', async () => {
    const agentA = brief('agent-a', 'A');
    const agentB = brief('agent-b', 'B');
    apiRef.current = makeApi(
      vi.fn().mockResolvedValue(listResult([agentA, agentB])),
      vi.fn().mockImplementation((name: string) => Promise.resolve(fullAgent(name === 'agent-b' ? agentB : agentA, `${name} loaded`))),
    );
    const LocationProbe = () => <output data-testid="search">{useLocation().search}</output>;
    render(
      <InstanceAuthorizationContext.Provider
        value={{ remote: false, instanceKind: null, instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
      >
        <MemoryRouter initialEntries={['/agents?agent=agent-b']}>
          <AgentsPage />
          <LocationProbe />
        </MemoryRouter>
      </InstanceAuthorizationContext.Provider>,
    );
    await waitFor(() => expect(shown('B')).toBeTruthy());

    fireEvent.click(screen.getAllByText('agent-a').find((node) => node.closest('button'))!.closest('button')!);
    await waitFor(() => expect(shown('A')).toBeTruthy());
    // A bare `/agents` would be 智能 (`AgentsRoute`), and the chosen template gone with this page.
    expect(screen.getByTestId('search').textContent).toBe('?tab=definitions');
  });

  it('leaves the default selection alone when ?agent= names an Agent the list does not have', async () => {
    const agentA = brief('agent-a', 'A');
    const getVibeAgent = vi.fn().mockResolvedValue(fullAgent(agentA, 'A loaded'));
    const api = makeApi(vi.fn().mockResolvedValue(listResult([agentA])), getVibeAgent);
    const view = renderPage(api, { entry: '/agents?agent=agent-gone' });

    await waitFor(() => expect(shown('A')).toBeTruthy());
    expect(getVibeAgent.mock.calls.map(([name]) => name)).toEqual(['agent-a']);
    view.unmount();
  });
});

describe('Organization access summary presentation', () => {
  it('renders the summary as a self-contained card', async () => {
    const listVibeAgents = vi.fn().mockResolvedValue(listResult(brief('claude', '')));
    const getVibeAgentOnboarding = vi.fn().mockResolvedValue({
      ok: true,
      available: true,
      organization_id: 'org-1',
      agents: [],
      counts: { total: 1, system: 0, custom: 1, not_onboarded: 1, private: 0, published: 0, conflicts: 0 },
    });
    const api = makeApi(listVibeAgents, undefined, getVibeAgentOnboarding);
    const view = renderPage(api, {
      remote: true,
      instanceKind: 'organization',
      instanceRole: 'owner',
      capabilities: OWNER_INSTANCE_CAPABILITIES,
    });

    const title = await screen.findByText('agents.onboarding.title');
    const card = title.closest('section');
    // A card is enclosed on every side: a radius plus one full border. The
    // full-bleed band it replaced had edge rules only, which `border-y` states.
    expect(card?.className).toContain('rounded-2xl');
    expect(card?.className).toContain('border-edge');
    expect(card?.className).not.toContain('border-y');
    view.unmount();
  });
});

describe('AgentsPage reconnect reconciliation', () => {
  it('refreshes definitions from the server on the gap edge without bridge-status duplication', async () => {
    const stale = brief('stale-agent', 'before the gap');
    const fresh = brief('fresh-agent', 'changed during the gap');
    const listVibeAgents = vi.fn()
      .mockResolvedValueOnce(listResult(stale))
      .mockResolvedValueOnce(listResult(fresh));
    const api = makeApi(listVibeAgents);
    renderPage(api);

    await waitFor(() => expect(screen.getByText('stale-agent')).toBeTruthy());
    expect(handlers).not.toBeNull();

    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(screen.getByText('fresh-agent')).toBeTruthy());

    expect(listVibeAgents).toHaveBeenNthCalledWith(1, { includeDisabled: true, cache: false, quiet: true });
    expect(listVibeAgents).toHaveBeenNthCalledWith(2, { includeDisabled: true, cache: false, quiet: true });
    expect(api.getRunningAgents).toHaveBeenCalledTimes(2);

    act(() => {
      handlers?.onEventBridgeStatus?.({ connected: false });
      handlers?.onEventBridgeStatus?.({ connected: true });
    });
    await act(async () => {
      await Promise.resolve();
    });
    expect(listVibeAgents).toHaveBeenCalledTimes(2);
  });

  it('does not retry a failed reconciliation debt until the next reconnect edge', async () => {
    const agent = brief('agent-a', 'A');
    const update = vi.fn().mockResolvedValue(fullAgent(agent, 'ack'));
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(agent, 'initial'))
      .mockRejectedValueOnce({ code: 'agent_backend_unavailable', message: 'temporary failure' })
      .mockResolvedValueOnce(fullAgent({ ...agent, description: 'after reconnect' }, 'after reconnect'));
    const api = makeApi(vi.fn().mockResolvedValue(listResult(agent)), getVibeAgent, undefined, undefined, update);
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('A')).toBeTruthy());
    fireEvent.change(shown('A'), { target: { value: 'A edited' } });
    fireEvent.blur(shown('A edited'));
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.getByText('temporary failure')).toBeTruthy());
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(getVibeAgent).toHaveBeenCalledTimes(2);

    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(3));
    expect(getVibeAgent).toHaveBeenNthCalledWith(3, 'agent-a', {
      cache: false,
      expectedCodes: ['agent_not_found', 'agent_access_forbidden'],
    });
    await waitFor(() => expect(shown('after reconnect')).toBeTruthy());
  });

  it('does not create a follow-on reconciliation request after unmount', async () => {
    const agent = brief('agent-a', 'A');
    const pending = deferred<ReturnType<typeof fullAgent>>();
    const update = vi.fn().mockResolvedValue(fullAgent(agent, 'ack'));
    const getVibeAgent = vi.fn().mockResolvedValueOnce(fullAgent(agent, 'initial')).mockReturnValueOnce(pending.promise);
    const api = makeApi(vi.fn().mockResolvedValue(listResult(agent)), getVibeAgent, undefined, undefined, update);
    const view = renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('A')).toBeTruthy());
    fireEvent.change(shown('A'), { target: { value: 'A edited' } });
    fireEvent.blur(shown('A edited'));
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));
    view.unmount();
    act(() => pending.reject({ code: 'agent_backend_unavailable', message: 'unmounted failure' }));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(getVibeAgent).toHaveBeenCalledTimes(2);
  });

  it('keeps an explicit detail dismissal closed across reconnect list publication', async () => {
    const agent = brief('agent-a', 'A');
    const listVibeAgents = vi.fn().mockResolvedValue(listResult(agent));
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(agent, 'initial'))
      .mockResolvedValueOnce(fullAgent(agent, 'explicit selection'));
    const api = makeApi(listVibeAgents, getVibeAgent);
    renderPage(api);

    await waitFor(() => expect(shown('A')).toBeTruthy());
    fireEvent.click(screen.getByRole('button', { name: 'common.close' }));
    expect(queryShown('A')).toBeNull();
    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(listVibeAgents).toHaveBeenCalledTimes(2));
    expect(queryShown('A')).toBeNull();
    expect(getVibeAgent).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByText('agent-a').closest('button')!);
    await waitFor(() => expect(shown('A')).toBeTruthy());
    expect(getVibeAgent).toHaveBeenCalledTimes(2);
  });

  it('keeps an older pre-gap read from overwriting the post-gap definition snapshot', async () => {
    const stale = brief('stale-agent', 'before the gap');
    const fresh = brief('fresh-agent', 'changed during the gap');
    let resolvePreGap!: (value: ReturnType<typeof listResult>) => void;
    const preGap = new Promise<ReturnType<typeof listResult>>((resolve) => {
      resolvePreGap = resolve;
    });
    const listVibeAgents = vi.fn()
      .mockResolvedValueOnce(listResult(stale))
      .mockReturnValueOnce(preGap)
      .mockResolvedValueOnce(listResult(fresh));
    const api = makeApi(listVibeAgents);
    renderPage(api);

    await waitFor(() => expect(screen.getByText('stale-agent')).toBeTruthy());
    fireEvent.click(screen.getByRole('button', { name: 'common.refresh' }));
    await waitFor(() => expect(listVibeAgents).toHaveBeenCalledTimes(2));

    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(screen.getByText('fresh-agent')).toBeTruthy());

    resolvePreGap(listResult(stale));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(screen.getByText('fresh-agent')).toBeTruthy();
    expect(screen.queryByText('stale-agent')).toBeNull();
    expect(listVibeAgents).toHaveBeenNthCalledWith(3, { includeDisabled: true, cache: false, quiet: true });
    expect(api.getRunningAgents).toHaveBeenCalledTimes(2);
  });

  it('refreshes the selected full definition and keeps one stable subscription', async () => {
    const first = brief('agent-a', 'before gap');
    const second = brief('agent-b', 'another agent');
    const changed = { ...first, description: 'after gap' };
    const listVibeAgents = vi.fn()
      .mockResolvedValueOnce(listResult([first, second]))
      .mockResolvedValueOnce(listResult([changed, second]));
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(first, 'before prompt'))
      .mockResolvedValueOnce(fullAgent(changed, 'after prompt'))
      .mockResolvedValueOnce(fullAgent(second, 'second prompt'));
    const api = makeApi(listVibeAgents, getVibeAgent);
    renderPage(api);

    await waitFor(() => expect(shown('before gap')).toBeTruthy());
    expect(api.connectWorkbenchEvents).toHaveBeenCalledTimes(1);

    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(shown('after gap')).toBeTruthy());
    fireEvent.click(screen.getByText('agents.detail.systemPrompt').closest('button')!);
    expect(shown('after prompt')).toBeTruthy();
    expect(getVibeAgent).toHaveBeenNthCalledWith(2, 'agent-a', {
      cache: false,
      expectedCodes: ['agent_not_found', 'agent_access_forbidden'],
    });
    expect(api.getRunningAgents).toHaveBeenCalledTimes(2);

    const secondRow = screen.getByText('agent-b').closest('button');
    expect(secondRow).not.toBeNull();
    fireEvent.click(secondRow!);
    await waitFor(() => expect(shown('another agent')).toBeTruthy());
    expect(getVibeAgent).toHaveBeenNthCalledWith(3, 'agent-b', {
      cache: false,
      expectedCodes: ['agent_not_found', 'agent_access_forbidden'],
    });
    expect(api.connectWorkbenchEvents).toHaveBeenCalledTimes(1);
  });

  it('reissues the pending B selection at reconnect and suppresses the pre-gap B response', async () => {
    const agentA = brief('agent-a', 'A');
    const agentB = brief('agent-b', 'B');
    const oldB = deferred<ReturnType<typeof fullAgent>>();
    const freshB = deferred<ReturnType<typeof fullAgent>>();
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(agentA, 'A initial'))
      .mockReturnValueOnce(oldB.promise)
      .mockReturnValueOnce(freshB.promise);
    const api = makeApi(vi.fn().mockResolvedValue(listResult([agentA, agentB])), getVibeAgent);
    renderPage(api);

    await waitFor(() => expect(shown('A')).toBeTruthy());
    fireEvent.click(screen.getByText('agent-b').closest('button')!);
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));

    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(3));
    expect(getVibeAgent).toHaveBeenNthCalledWith(2, 'agent-b', {
      cache: false,
      expectedCodes: ['agent_not_found', 'agent_access_forbidden'],
    });
    expect(getVibeAgent).toHaveBeenNthCalledWith(3, 'agent-b', {
      cache: false,
      expectedCodes: ['agent_not_found', 'agent_access_forbidden'],
    });

    act(() => oldB.resolve(fullAgent({ ...agentB, description: 'old B' }, 'old B response')));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(shown('A')).toBeTruthy();
    expect(queryShown('old B')).toBeNull();

    act(() => freshB.resolve(fullAgent(agentB, 'B selected')));
    await waitFor(() => expect(shown('B')).toBeTruthy());
    expect(api.connectWorkbenchEvents).toHaveBeenCalledTimes(1);
  });

  it('does not reuse an invalidated A debt stage after B fails', async () => {
    const agentA = brief('agent-a', 'A');
    const agentB = brief('agent-b', 'B');
    const patch = deferred<unknown>();
    const oldDebt = deferred<ReturnType<typeof fullAgent>>();
    const pendingB = deferred<ReturnType<typeof fullAgent>>();
    const freshDebt = deferred<ReturnType<typeof fullAgent>>();
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(agentA, 'A initial'))
      .mockReturnValueOnce(oldDebt.promise)
      .mockReturnValueOnce(pendingB.promise)
      .mockReturnValueOnce(freshDebt.promise);
    const updateVibeAgent = vi.fn().mockReturnValue(patch.promise);
    const api = makeApi(
      vi.fn().mockResolvedValue(listResult([agentA, agentB])),
      getVibeAgent,
      undefined,
      undefined,
      updateVibeAgent,
    );
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('A')).toBeTruthy());
    fireEvent.change(shown('A'), { target: { value: 'A edited' } });
    fireEvent.blur(shown('A edited'));
    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledTimes(1));
    act(() => patch.resolve({ ok: true }));
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));

    fireEvent.click(screen.getByText('agent-b').closest('button')!);
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(3));
    act(() => pendingB.reject({ code: 'agent_backend_unavailable', message: 'B unavailable' }));
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(4));

    act(() => freshDebt.resolve(fullAgent({ ...agentA, description: 'A after B' }, 'fresh A')));
    await waitFor(() => expect(shown('A after B')).toBeTruthy());
    act(() => oldDebt.resolve(fullAgent(agentA, 'stale A')));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(shown('A after B')).toBeTruthy();
    expect(getVibeAgent).toHaveBeenCalledTimes(4);
  });

  it.each(['agent_not_found', 'agent_access_forbidden'] as const)(
    'tombstones a stale row on direct selection without a repeat read (%s)',
    async (code) => {
      const agentA = brief('agent-a', 'A');
      const agentB = brief('agent-b', 'B');
      const getVibeAgent = vi.fn()
        .mockResolvedValueOnce(fullAgent(agentA, 'A initial'))
        .mockRejectedValueOnce({ code, message: 'B disappeared' });
      const listVibeAgents = vi.fn().mockResolvedValue(listResult([agentA, agentB]));
      const api = makeApi(listVibeAgents, getVibeAgent);
      renderPage(api);

      await waitFor(() => expect(shown('A')).toBeTruthy());
      fireEvent.click(screen.getByText('agent-b').closest('button')!);
      await waitFor(() => expect(screen.queryByText('agent-b')).toBeNull());
      expect(shown('A')).toBeTruthy();
      expect(getVibeAgent).toHaveBeenCalledTimes(2);
      expect(listVibeAgents).toHaveBeenCalledTimes(2);
      expect(showToast).not.toHaveBeenCalled();
    },
  );

  it('orders a list-first gap retirement before the same-edge accepted-A read', async () => {
    const agentA = brief('agent-a', 'A before gap');
    const agentB = brief('agent-b', 'B pending');
    const staleB = deferred<ReturnType<typeof fullAgent>>();
    const catchupA = deferred<ReturnType<typeof fullAgent>>();
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(agentA, 'A initial'))
      .mockReturnValueOnce(staleB.promise)
      .mockReturnValueOnce(catchupA.promise);
    const listVibeAgents = vi.fn()
      .mockResolvedValueOnce(listResult([agentA, agentB]))
      .mockResolvedValueOnce(listResult(agentA));
    const api = makeApi(listVibeAgents, getVibeAgent);
    renderPage(api);

    await waitFor(() => expect(shown('A before gap')).toBeTruthy());
    fireEvent.click(screen.getByText('agent-b').closest('button')!);
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));

    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(3));
    expect(getVibeAgent).toHaveBeenNthCalledWith(3, 'agent-a', {
      cache: false,
      expectedCodes: ['agent_not_found', 'agent_access_forbidden'],
    });
    expect(listVibeAgents).toHaveBeenCalledTimes(2);

    act(() => catchupA.resolve(fullAgent({ ...agentA, description: 'A after gap' }, 'A changed prompt')));
    await waitFor(() => expect(shown('A after gap')).toBeTruthy());
    act(() => staleB.resolve(fullAgent(agentB, 'stale B')));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(shown('A after gap')).toBeTruthy();
    expect(getVibeAgent.mock.calls.slice(3).some(([name]) => name === 'agent-b')).toBe(false);
  });

  it.each([
    { label: 'rejected read', response: 'reject' as const },
    { label: 'HTTP ok false', response: 'okfalse' as const },
  ])('continues to accepted A after an unexpected B catch-up failure ($label)', async ({ response }) => {
    const agentA = brief('agent-a', 'A before gap');
    const agentB = brief('agent-b', 'B pending');
    const staleB = deferred<ReturnType<typeof fullAgent>>();
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(agentA, 'A initial'))
      .mockReturnValueOnce(staleB.promise)
      .mockImplementationOnce(() => response === 'reject'
        ? Promise.reject({ code: 'agent_backend_unavailable', message: 'B catch-up failed' })
        : Promise.resolve({ ok: false, message: 'B catch-up failed' }))
      .mockResolvedValueOnce(fullAgent({ ...agentA, description: 'A after failed B' }, 'A recovered'));
    const listVibeAgents = vi.fn().mockResolvedValue(listResult([agentA, agentB]));
    const api = makeApi(listVibeAgents, getVibeAgent);
    renderPage(api);

    await waitFor(() => expect(shown('A before gap')).toBeTruthy());
    fireEvent.click(screen.getByText('agent-b').closest('button')!);
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));
    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(shown('A after failed B')).toBeTruthy());
    expect(getVibeAgent).toHaveBeenNthCalledWith(3, 'agent-b', {
      cache: false,
      expectedCodes: ['agent_not_found', 'agent_access_forbidden'],
    });
    expect(getVibeAgent).toHaveBeenNthCalledWith(4, 'agent-a', {
      cache: false,
      expectedCodes: ['agent_not_found', 'agent_access_forbidden'],
    });
    expect(listVibeAgents).toHaveBeenCalledTimes(2);
    expect(screen.getByText('B catch-up failed')).toBeTruthy();
    act(() => staleB.resolve(fullAgent(agentB, 'stale B')));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(shown('A after failed B')).toBeTruthy();
    expect(getVibeAgent.mock.calls.slice(4).some(([name]) => name === 'agent-b')).toBe(false);
  });

  it('carries a row-tap drill-down intent through a reconnect replacement read', async () => {
    const agentA = brief('agent-a', 'A');
    const agentB = brief('agent-b', 'B');
    const staleB = deferred<ReturnType<typeof fullAgent>>();
    const freshB = deferred<ReturnType<typeof fullAgent>>();
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(agentA, 'A initial'))
      .mockReturnValueOnce(staleB.promise)
      .mockReturnValueOnce(freshB.promise);
    const api = makeApi(vi.fn().mockResolvedValue(listResult([agentA, agentB])), getVibeAgent);
    renderPage(api);

    await waitFor(() => expect(shown('A')).toBeTruthy());
    fireEvent.click(screen.getByText('agent-b').closest('button')!);
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));
    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(3));
    act(() => freshB.resolve(fullAgent({ ...agentB, description: 'B after reconnect' }, 'B after reconnect')));
    await waitFor(() => expect(shown('B after reconnect')).toBeTruthy());
    const detail = shown('B after reconnect').closest('.self-start');
    expect(detail?.className).not.toContain('max-lg:hidden');
    act(() => staleB.resolve(fullAgent(agentB, 'stale B')));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(shown('B after reconnect')).toBeTruthy();
  });

  it('joins the live debt producer when selecting the current Agent again', async () => {
    const agent = brief('agent-a', 'description');
    const debtRead = deferred<ReturnType<typeof fullAgent>>();
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(agent, 'initial prompt'))
      .mockReturnValueOnce(debtRead.promise);
    const updateVibeAgent = vi.fn().mockResolvedValue({ ok: true });
    const api = makeApi(vi.fn().mockResolvedValue(listResult(agent)), getVibeAgent, undefined, undefined, updateVibeAgent);
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('description')).toBeTruthy());
    fireEvent.click(screen.getByRole('button', { name: 'agents.detail.systemPromptExpand' }));
    fireEvent.change(screen.getByPlaceholderText('agents.create.systemPromptPlaceholder'), {
      target: { value: 'saved prompt' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'common.save' }));
    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));

    const row = screen.getAllByText('agent-a').find((node) => node.closest('button'))?.closest('button');
    expect(row).not.toBeNull();
    fireEvent.click(row!);
    expect(getVibeAgent).toHaveBeenCalledTimes(2);

    act(() => debtRead.resolve(fullAgent({ ...agent, description: 'after debt' }, 'saved prompt')));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await waitFor(() => expect(api.listVibeAgents).toHaveBeenCalledTimes(2));
    expect(shown('after debt')).toBeTruthy();
    expect(updateVibeAgent).toHaveBeenCalledTimes(1);
  });

  it('joins a pending reconnect producer when selecting the current Agent again', async () => {
    const agent = brief('agent-a', 'before');
    const reconnectRead = deferred<ReturnType<typeof fullAgent>>();
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(agent, 'initial prompt'))
      .mockReturnValueOnce(reconnectRead.promise);
    const api = makeApi(vi.fn().mockResolvedValue(listResult(agent)), getVibeAgent);
    renderPage(api);

    await waitFor(() => expect(shown('before')).toBeTruthy());
    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));

    const row = screen.getAllByText('agent-a').find((node) => node.closest('button'))?.closest('button');
    expect(row).not.toBeNull();
    fireEvent.click(row!);
    expect(getVibeAgent).toHaveBeenCalledTimes(2);

    act(() => reconnectRead.resolve(fullAgent({ ...agent, description: 'after reconnect' }, 'fresh prompt')));
    await waitFor(() => expect(shown('after reconnect')).toBeTruthy());
    const detail = shown('after reconnect').closest('.self-start');
    expect(detail?.className).not.toContain('max-lg:hidden');
  });

  it('does not let a lower-floor selection read satisfy later mutation debt', async () => {
    const agent = brief('agent-a', 'before');
    const selectionRead = deferred<ReturnType<typeof fullAgent>>();
    const debtRead = deferred<ReturnType<typeof fullAgent>>();
    const patch = deferred<unknown>();
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(agent, 'initial prompt'))
      .mockReturnValueOnce(selectionRead.promise)
      .mockReturnValueOnce(debtRead.promise);
    const updateVibeAgent = vi.fn().mockReturnValue(patch.promise);
    const api = makeApi(vi.fn().mockResolvedValue(listResult(agent)), getVibeAgent, undefined, undefined, updateVibeAgent);
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('before')).toBeTruthy());
    const row = screen.getAllByText('agent-a').find((node) => node.closest('button'))?.closest('button');
    expect(row).not.toBeNull();
    fireEvent.click(row!);
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));

    const description = shown('before');
    fireEvent.change(description, { target: { value: 'local mutation' } });
    fireEvent.blur(description);
    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledWith('agent-a', { description: 'local mutation' }));
    act(() => patch.resolve({ ok: true }));
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(3));

    act(() => selectionRead.resolve(fullAgent({ ...agent, description: 'stale selection' }, 'stale prompt')));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(shown('local mutation')).toBeTruthy();

    act(() => debtRead.resolve(fullAgent({ ...agent, description: 'authoritative mutation' }, 'fresh prompt')));
    await waitFor(() => expect(shown('authoritative mutation')).toBeTruthy());
    expect(getVibeAgent).toHaveBeenCalledTimes(3);
  });

  it.each([
    { label: 'rejected debt read', rejected: true },
    { label: 'ok-false debt read', rejected: false },
  ])('settles every same-agent consumer when the joined stage has a $label', async ({ rejected }) => {
    const agent = brief('agent-a', 'description');
    const debtRead = deferred<ReturnType<typeof fullAgent>>();
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(agent, 'initial prompt'))
      .mockReturnValueOnce(debtRead.promise);
    const updateVibeAgent = vi.fn().mockResolvedValue({ ok: true });
    const api = makeApi(vi.fn().mockResolvedValue(listResult(agent)), getVibeAgent, undefined, undefined, updateVibeAgent);
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('description')).toBeTruthy());
    fireEvent.click(screen.getByRole('button', { name: 'agents.detail.systemPromptExpand' }));
    fireEvent.change(screen.getByPlaceholderText('agents.create.systemPromptPlaceholder'), {
      target: { value: 'joined prompt' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'common.save' }));
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));
    const row = screen.getAllByText('agent-a').find((node) => node.closest('button'))?.closest('button');
    expect(row).not.toBeNull();
    fireEvent.click(row!);
    expect(getVibeAgent).toHaveBeenCalledTimes(2);

    if (rejected) {
      act(() => debtRead.reject({ message: 'joined debt failed' }));
    } else {
      act(() => debtRead.resolve({ ok: false, message: 'joined debt failed' } as never));
    }
    await waitFor(() => expect(screen.getByRole('dialog')).toBeTruthy());
    expect(screen.getByText('joined debt failed')).toBeTruthy();
    expect(updateVibeAgent).toHaveBeenCalledTimes(1);
  });

  it('lets a successful PATCH win over a reconnect GET that settles later', async () => {
    const initial = { ...brief('agent-a', 'before patch'), model: 'old-model' };
    const server = { ...initial, description: 'server description', model: 'server-model' };
    const patchResult = fullAgent({ ...initial, description: 'local patch', model: 'patched-model' }, 'patched prompt');
    const staleRead = deferred<ReturnType<typeof fullAgent>>();
    const drainRead = deferred<ReturnType<typeof fullAgent>>();
    const patch = deferred<ReturnType<typeof fullAgent>>();
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(initial, 'before prompt'))
      .mockReturnValueOnce(staleRead.promise)
      .mockReturnValueOnce(drainRead.promise);
    const listVibeAgents = vi.fn().mockResolvedValue(listResult(server));
    const updateVibeAgent = vi.fn().mockReturnValue(patch.promise);
    const api = makeApi(listVibeAgents, getVibeAgent, undefined, undefined, updateVibeAgent);
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('before patch')).toBeTruthy());
    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));

    const description = shown('before patch');
    fireEvent.change(description, { target: { value: 'local patch' } });
    fireEvent.blur(description);
    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledWith('agent-a', { description: 'local patch' }));
    act(() => patch.resolve(patchResult));
    await waitFor(() => expect(shown('local patch')).toBeTruthy());
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(3));
    expect(getVibeAgent).toHaveBeenNthCalledWith(3, 'agent-a', {
      cache: false,
      expectedCodes: ['agent_not_found', 'agent_access_forbidden'],
    });
    expect(screen.getByRole('combobox', { hidden: true }).textContent).toContain('old-model');

    act(() => staleRead.resolve(fullAgent(initial, 'stale reconnect prompt')));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(shown('local patch')).toBeTruthy();
    expect(queryShown('server description')).toBeNull();

    act(() => drainRead.resolve(fullAgent(server, 'authoritative prompt')));
    await waitFor(() => expect(screen.getByRole('combobox', { hidden: true }).textContent).toContain('server-model'));
    expect(shown('server description')).toBeTruthy();
  });

  it('uses operation epochs to suppress an old A -> B -> A selection response', async () => {
    const agentA = brief('agent-a', 'A before');
    const agentB = brief('agent-b', 'B');
    const oldA = deferred<ReturnType<typeof fullAgent>>();
    const readB = deferred<ReturnType<typeof fullAgent>>();
    const readAAgain = deferred<ReturnType<typeof fullAgent>>();
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(agentA, 'A initial'))
      .mockReturnValueOnce(oldA.promise)
      .mockReturnValueOnce(readB.promise)
      .mockReturnValueOnce(readAAgain.promise);
    const api = makeApi(vi.fn().mockResolvedValue(listResult([agentA, agentB])), getVibeAgent);
    renderPage(api);

    await waitFor(() => expect(shown('A before')).toBeTruthy());
    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));

    fireEvent.click(screen.getByText('agent-b').closest('button')!);
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(3));
    const agentARow = screen.getAllByText('agent-a').find((node) => node.closest('button'))?.closest('button');
    expect(agentARow).not.toBeNull();
    fireEvent.click(agentARow!);
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(4));

    act(() => oldA.resolve(fullAgent(agentA, 'old A response')));
    act(() => readB.resolve(fullAgent(agentB, 'B response')));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(shown('A before')).toBeTruthy();

    act(() => readAAgain.resolve(fullAgent({ ...agentA, description: 'A after ABA' }, 'new A response')));
    await waitFor(() => expect(shown('A after ABA')).toBeTruthy());
    expect(getVibeAgent).toHaveBeenNthCalledWith(2, 'agent-a', {
      cache: false,
      expectedCodes: ['agent_not_found', 'agent_access_forbidden'],
    });
    expect(getVibeAgent).toHaveBeenNthCalledWith(3, 'agent-b', {
      cache: false,
      expectedCodes: ['agent_not_found', 'agent_access_forbidden'],
    });
    expect(getVibeAgent).toHaveBeenNthCalledWith(4, 'agent-a', {
      cache: false,
      expectedCodes: ['agent_not_found', 'agent_access_forbidden'],
    });
  });

  it.each([
    { label: 'A succeeds', failA: false },
    { label: 'A fails', failA: true },
  ])('isolates field settlement across A/B panel instances when $label', async ({ failA }) => {
    const agentA = brief('agent-a', 'A initial');
    const agentB = brief('agent-b', 'B initial');
    const readB = deferred<ReturnType<typeof fullAgent>>();
    const drainB = deferred<ReturnType<typeof fullAgent>>();
    const patchA = deferred<unknown>();
    const patchB = deferred<unknown>();
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(agentA, 'A prompt'))
      .mockReturnValueOnce(readB.promise)
      .mockReturnValueOnce(drainB.promise);
    const updateVibeAgent = vi.fn()
      .mockReturnValueOnce(patchA.promise)
      .mockReturnValueOnce(patchB.promise);
    const api = makeApi(
      vi.fn().mockResolvedValue(listResult([agentA, agentB])),
      getVibeAgent,
      undefined,
      undefined,
      updateVibeAgent,
    );
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('A initial')).toBeTruthy());
    fireEvent.change(shown('A initial'), { target: { value: 'A local' } });
    fireEvent.blur(shown('A local'));
    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledWith('agent-a', { description: 'A local' }));

    fireEvent.click(screen.getByText('agent-b').closest('button')!);
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));
    act(() => readB.resolve(fullAgent(agentB, 'B prompt')));
    await waitFor(() => expect(shown('B initial')).toBeTruthy());

    fireEvent.change(shown('B initial'), { target: { value: 'B local' } });
    fireEvent.blur(shown('B local'));
    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledWith('agent-b', { description: 'B local' }));

    act(() => (failA ? patchA.reject({ message: 'A failed' }) : patchA.resolve({ ok: true })));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(shown('B local')).toBeTruthy();

    act(() => patchB.resolve({ ok: true }));
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(3));
    act(() => drainB.resolve(fullAgent({ ...agentB, description: 'B authoritative' }, 'B final prompt')));
    await waitFor(() => expect(shown('B authoritative')).toBeTruthy());
  });

  it('keeps the current selection intent when DELETE fails', async () => {
    const agent = brief('agent-a', 'A');
    const reconnect = deferred<ReturnType<typeof fullAgent>>();
    const removeVibeAgent = vi.fn().mockResolvedValue({ ok: false, message: 'delete rejected' });
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(agent, 'initial'))
      .mockReturnValueOnce(reconnect.promise);
    const api = makeApi(vi.fn().mockResolvedValue(listResult(agent)), getVibeAgent, undefined, undefined, undefined, removeVibeAgent);
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('A')).toBeTruthy());
    fireEvent.click(screen.getByRole('button', { name: 'common.delete' }));
    await waitFor(() => expect(removeVibeAgent).toHaveBeenCalledWith('agent-a'));
    expect(shown('A')).toBeTruthy();

    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));
    act(() => reconnect.resolve(fullAgent({ ...agent, description: 'A refreshed' }, 'reconciled')));
    await waitFor(() => expect(shown('A refreshed')).toBeTruthy());
  });

  it('does not let successful DELETE cancel a newer pending selection', async () => {
    const agentA = brief('agent-a', 'A');
    const agentB = brief('agent-b', 'B');
    const pendingB = deferred<ReturnType<typeof fullAgent>>();
    const removeVibeAgent = vi.fn().mockResolvedValue({ ok: true });
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(agentA, 'A initial'))
      .mockReturnValueOnce(pendingB.promise);
    const api = makeApi(vi.fn().mockResolvedValue(listResult([agentA, agentB])), getVibeAgent, undefined, undefined, undefined, removeVibeAgent);
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('A')).toBeTruthy());
    fireEvent.click(screen.getByText('agent-b').closest('button')!);
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));
    fireEvent.click(screen.getByRole('button', { name: 'common.delete' }));
    await waitFor(() => expect(removeVibeAgent).toHaveBeenCalledWith('agent-a'));
    act(() => pendingB.resolve(fullAgent(agentB, 'B selected')));
    await waitFor(() => expect(shown('B')).toBeTruthy());
    expect(queryShown('A initial')).toBeNull();
  });

  it('rolls a failed current selection back to the accepted Agent', async () => {
    const agentA = brief('agent-a', 'A');
    const agentB = brief('agent-b', 'B');
    const failedB = deferred<ReturnType<typeof fullAgent>>();
    const reconnectA = deferred<ReturnType<typeof fullAgent>>();
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(agentA, 'A initial'))
      .mockReturnValueOnce(failedB.promise)
      .mockReturnValueOnce(reconnectA.promise);
    const api = makeApi(vi.fn().mockResolvedValue(listResult([agentA, agentB])), getVibeAgent);
    renderPage(api);

    await waitFor(() => expect(shown('A')).toBeTruthy());
    fireEvent.click(screen.getByText('agent-b').closest('button')!);
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));
    act(() => failedB.reject({ code: 'agent_backend_unavailable', message: 'B unavailable' }));
    await waitFor(() => expect(screen.getByText('B unavailable')).toBeTruthy());
    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(3));
    act(() => reconnectA.resolve(fullAgent({ ...agentA, description: 'A after rollback' }, 'A reconciled')));
    await waitFor(() => expect(shown('A after rollback')).toBeTruthy());
  });

  it('treats concurrent PATCH responses as acknowledgements and drains once', async () => {
    const initial = { ...brief('agent-a', 'base description'), model: 'base-model', enabled: true };
    const patchOne = deferred<ReturnType<typeof fullAgent>>();
    const patchTwo = deferred<ReturnType<typeof fullAgent>>();
    const drain = deferred<ReturnType<typeof fullAgent>>();
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(initial, 'base prompt'))
      .mockReturnValueOnce(drain.promise);
    const updateVibeAgent = vi.fn()
      .mockReturnValueOnce(patchOne.promise)
      .mockReturnValueOnce(patchTwo.promise);
    const api = makeApi(vi.fn().mockResolvedValue(listResult(initial)), getVibeAgent, undefined, undefined, updateVibeAgent);
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('base description')).toBeTruthy());
    fireEvent.change(shown('base description'), { target: { value: 'local description' } });
    fireEvent.blur(shown('local description'));
    fireEvent.click(screen.getByRole('switch'));
    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledTimes(2));

    act(() => patchTwo.resolve(fullAgent({ ...initial, description: 'wrong second', enabled: false }, 'wrong second prompt')));
    act(() => patchOne.resolve(fullAgent({ ...initial, description: 'wrong first', enabled: true }, 'wrong first prompt')));
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));
    expect(queryShown('wrong first prompt')).toBeNull();
    expect(queryShown('wrong second prompt')).toBeNull();
    expect(getVibeAgent).toHaveBeenNthCalledWith(2, 'agent-a', {
      cache: false,
      expectedCodes: ['agent_not_found', 'agent_access_forbidden'],
    });
    fireEvent.click(screen.getByText('agents.detail.systemPrompt').closest('button')!);
    expect(shown('base prompt')).toBeTruthy();

    act(() => drain.resolve(fullAgent({ ...initial, description: 'final description', enabled: false }, 'final prompt')));
    await waitFor(() => expect(shown('local description')).toBeTruthy());
    await waitFor(() => expect(shown('final prompt')).toBeTruthy());
    expect(getVibeAgent).toHaveBeenCalledTimes(2);
    expect(api.connectWorkbenchEvents).toHaveBeenCalledTimes(1);
  });

  it('lets the post-batch read win across an A -> B -> A selection race', async () => {
    const agentA = { ...brief('agent-a', 'A'), model: 'base-model' };
    const agentB = brief('agent-b', 'B');
    const patch = deferred<ReturnType<typeof fullAgent>>();
    const oldB = deferred<ReturnType<typeof fullAgent>>();
    const oldA = deferred<ReturnType<typeof fullAgent>>();
    const drain = deferred<ReturnType<typeof fullAgent>>();
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(agentA, 'A initial'))
      .mockReturnValueOnce(oldB.promise)
      .mockReturnValueOnce(oldA.promise)
      .mockReturnValueOnce(drain.promise);
    const updateVibeAgent = vi.fn().mockReturnValue(patch.promise);
    const api = makeApi(vi.fn().mockResolvedValue(listResult([agentA, agentB])), getVibeAgent, undefined, undefined, updateVibeAgent);
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('A')).toBeTruthy());
    fireEvent.change(shown('A'), { target: { value: 'local A' } });
    fireEvent.blur(shown('local A'));
    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledTimes(1));

    fireEvent.click(screen.getByText('agent-b').closest('button')!);
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));
    const rowA = screen.getAllByText('agent-a').find((node) => node.closest('button'))?.closest('button');
    expect(rowA).not.toBeNull();
    fireEvent.click(rowA!);
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(3));

    act(() => patch.resolve(fullAgent({ ...agentA, description: 'wrong patch response' }, 'wrong patch prompt')));
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(4));
    act(() => oldB.resolve(fullAgent(agentB, 'old B')));
    act(() => oldA.resolve(fullAgent({ ...agentA, description: 'old A' }, 'old A')));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(queryShown('old A')).toBeNull();

    act(() => drain.resolve(fullAgent({ ...agentA, description: 'final A' }, 'final prompt')));
    await waitFor(() => expect(screen.getByText('agents.detail.systemPrompt').closest('button')).toBeTruthy());
    fireEvent.click(screen.getByText('agents.detail.systemPrompt').closest('button')!);
    await waitFor(() => expect(shown('final prompt')).toBeTruthy());
    expect(shown('final A')).toBeTruthy();
    expect(getVibeAgent).toHaveBeenCalledTimes(4);
  });

  it('preserves dirty drafts while clean detail fields adopt a same-agent snapshot', async () => {
    const initial = { ...brief('agent-a', 'clean description'), model: 'old-model' };
    const changed = { ...initial, description: 'server description', model: 'new-model' };
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(initial, 'clean prompt'))
      .mockResolvedValueOnce(fullAgent(changed, 'server prompt'));
    const api = makeApi(
      vi.fn()
        .mockResolvedValueOnce(listResult(initial))
        .mockResolvedValueOnce(listResult(changed)),
      getVibeAgent,
    );
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('clean description')).toBeTruthy());
    fireEvent.change(shown('clean description'), { target: { value: 'dirty description' } });
    const promptToggle = screen.getByText('agents.detail.systemPrompt').closest('button');
    expect(promptToggle).not.toBeNull();
    fireEvent.click(promptToggle!);
    const inlinePrompt = screen.getByPlaceholderText('agents.create.systemPromptPlaceholder');
    fireEvent.change(inlinePrompt, { target: { value: 'dirty inline prompt' } });

    fireEvent.click(screen.getByRole('button', { name: 'agents.detail.systemPromptExpand' }));
    const modalPrompt = screen.getAllByPlaceholderText('agents.create.systemPromptPlaceholder').at(-1)!;
    fireEvent.change(modalPrompt, { target: { value: 'dirty modal prompt' } });

    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(screen.getByRole('combobox', { hidden: true }).textContent).toContain('new-model'));
    expect(shown('dirty description')).toBeTruthy();
    expect(shown('dirty inline prompt')).toBeTruthy();
    expect(shown('dirty modal prompt')).toBeTruthy();
    expect(screen.getByText('agents.detail.systemPromptEditorHint')).toBeTruthy();
  });

  it('canonicalizes trimmed description and inline prompt saves', async () => {
    const initial = brief('agent-a', 'before');
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(initial, 'old prompt'))
      .mockResolvedValueOnce(fullAgent({ ...initial, description: 'canonical description' }, 'old prompt'))
      .mockResolvedValueOnce(fullAgent({ ...initial, description: 'canonical description' }, 'canonical prompt'))
      .mockResolvedValueOnce(fullAgent({ ...initial, description: 'external description' }, 'external prompt'));
    const updateVibeAgent = vi.fn().mockResolvedValue({ ok: true, agent: fullAgent(initial, 'ack').agent });
    const api = makeApi(vi.fn().mockResolvedValue(listResult(initial)), getVibeAgent, undefined, undefined, updateVibeAgent);
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('before')).toBeTruthy());
    const description = shown('before');
    fireEvent.change(description, { target: { value: '  canonical description  ' } });
    fireEvent.blur(description);
    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledWith('agent-a', { description: 'canonical description' }));
    expect(shown('canonical description')).toBeTruthy();
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));

    fireEvent.click(screen.getByText('agents.detail.systemPrompt').closest('button')!);
    const inlinePrompt = screen.getByPlaceholderText('agents.create.systemPromptPlaceholder');
    fireEvent.change(inlinePrompt, { target: { value: '  canonical prompt  ' } });
    fireEvent.blur(inlinePrompt);
    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledWith('agent-a', { system_prompt: 'canonical prompt' }));
    expect(shown('canonical prompt')).toBeTruthy();
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(3));

    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(shown('external description')).toBeTruthy());
    expect(shown('external description')).toBeTruthy();
  });

  it.each([
    { field: 'name', initial: 'agent-a', draft: 'agent-a ', submitted: 'agent-a continued', patch: { name: 'agent-a continued' } },
    { field: 'description', initial: 'description', draft: 'description ', submitted: 'description continued', patch: { description: 'description continued' } },
    { field: 'systemPrompt', initial: 'system prompt', draft: 'system prompt ', submitted: 'system prompt continued', patch: { system_prompt: 'system prompt continued' } },
  ] as const)('preserves an active raw $field draft across same-agent reconciliation', async ({ field, initial, draft, submitted, patch }) => {
    const initialAgent = brief('agent-a', field === 'description' ? initial : 'description');
    const changedAgent = { ...initialAgent, model: 'reconciled-model' };
    const finalAgent = {
      ...changedAgent,
      ...(field === 'name' ? { name: submitted, display_name: submitted } : {}),
      ...(field === 'description' ? { description: submitted } : {}),
    };
    let readCount = 0;
    const getVibeAgent = vi.fn((requestedName: string) => {
      readCount += 1;
      if (readCount === 1) return Promise.resolve(fullAgent(initialAgent, field === 'systemPrompt' ? initial : 'prompt'));
      if (readCount === 2) return Promise.resolve(fullAgent(changedAgent, field === 'systemPrompt' ? initial : 'prompt'));
      return Promise.resolve(fullAgent({ ...finalAgent, name: field === 'name' ? requestedName : finalAgent.name }, submitted));
    });
    const updateVibeAgent = vi.fn().mockResolvedValue({ ok: true });
    const api = makeApi(vi.fn().mockResolvedValue(listResult(initialAgent)), getVibeAgent, undefined, undefined, updateVibeAgent);
    renderPage(api, { canManageAgents: true });

    let editedInput: HTMLInputElement | HTMLTextAreaElement;
    if (field === 'systemPrompt') {
      await waitFor(() => expect(shown('description')).toBeTruthy());
      fireEvent.click(screen.getByText('agents.detail.systemPrompt').closest('button')!);
      editedInput = screen.getByPlaceholderText('agents.create.systemPromptPlaceholder');
      fireEvent.change(editedInput, { target: { value: draft } });
    } else {
      await waitFor(() => expect(shown(initial)).toBeTruthy());
      editedInput = shown(initial);
      fireEvent.change(editedInput, { target: { value: draft } });
    }

    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));
    expect(editedInput.value).toBe(draft);

    fireEvent.change(editedInput, { target: { value: submitted } });
    fireEvent.blur(editedInput);
    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledWith('agent-a', patch));
  });

  it.each([
    { field: 'description', label: 'description' },
    { field: 'systemPrompt', label: 'inline system prompt' },
  ] as const)('adopts a newer server snapshot after a $label edit is restored to baseline', async ({ field }) => {
    const initial = brief('agent-a', 'before');
    const changed = { ...initial, description: 'server description' };
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(initial, 'before prompt'))
      .mockResolvedValueOnce(fullAgent(changed, 'server prompt'));
    const api = makeApi(vi.fn().mockResolvedValue(listResult(initial)), getVibeAgent);
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('before')).toBeTruthy());
    if (field === 'description') {
      const input = shown('before');
      fireEvent.change(input, { target: { value: 'local description' } });
      fireEvent.change(input, { target: { value: 'before' } });
      fireEvent.blur(input);
      expect(api.updateVibeAgent).not.toHaveBeenCalled();
    } else {
      fireEvent.click(screen.getByRole('button', { name: /agents\.detail\.systemPromptCount/ }));
      const input = shown('before prompt');
      fireEvent.change(input, { target: { value: 'local prompt' } });
      fireEvent.change(input, { target: { value: 'before prompt' } });
      fireEvent.blur(input);
      expect(api.updateVibeAgent).not.toHaveBeenCalled();
    }

    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(shown(field === 'description' ? 'server description' : 'server prompt')).toBeTruthy());
  });

  it('restores the authoritative name on Escape and does not rename on blur', async () => {
    const initial = brief('agent-a', 'description');
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(initial, 'prompt'))
      .mockResolvedValueOnce(fullAgent({ ...initial, description: 'after gap' }, 'prompt'));
    const api = makeApi(vi.fn().mockResolvedValue(listResult(initial)), getVibeAgent);
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('agent-a')).toBeTruthy());
    const input = shown('agent-a');
    fireEvent.change(input, { target: { value: 'local-name' } });
    fireEvent.keyDown(input, { key: 'Escape' });
    fireEvent.blur(input);
    expect(shown('agent-a')).toBeTruthy();
    expect(api.updateVibeAgent).not.toHaveBeenCalled();

    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(shown('after gap')).toBeTruthy());
    expect(api.updateVibeAgent).not.toHaveBeenCalled();
  });

  it.each([
    { label: 'rejected PATCH', patch: 'reject' as const },
    { label: 'ok-false PATCH', patch: 'okfalse' as const },
    { label: 'failed authoritative drain', patch: 'drain' as const },
  ])('keeps the prompt editor draft open after a $label and closes after retry', async ({ patch }) => {
    const initial = brief('agent-a', 'description');
    const getVibeAgent = vi.fn().mockResolvedValueOnce(fullAgent(initial, 'server prompt'));
    const updateVibeAgent = vi.fn();
    if (patch === 'drain') {
      getVibeAgent.mockRejectedValueOnce({ message: 'drain failed' });
      updateVibeAgent.mockResolvedValueOnce(fullAgent(initial, 'acknowledged'));
    } else {
      getVibeAgent.mockResolvedValueOnce(fullAgent(initial, 'server prompt'));
      if (patch === 'reject') updateVibeAgent.mockRejectedValueOnce({ message: 'save failed' });
      else updateVibeAgent.mockResolvedValueOnce({ ok: false, message: 'save failed' });
    }
    getVibeAgent.mockResolvedValueOnce(fullAgent({ ...initial, description: 'saved' }, 'saved prompt'));
    updateVibeAgent.mockResolvedValueOnce(fullAgent({ ...initial, description: 'saved' }, 'saved prompt'));
    const api = makeApi(vi.fn().mockResolvedValue(listResult(initial)), getVibeAgent, undefined, undefined, updateVibeAgent);
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('description')).toBeTruthy());
    fireEvent.click(screen.getByRole('button', { name: 'agents.detail.systemPromptExpand' }));
    const draft = screen.getByPlaceholderText('agents.create.systemPromptPlaceholder');
    fireEvent.change(draft, { target: { value: 'failed private draft' } });
    fireEvent.click(screen.getByRole('button', { name: 'common.save' }));

    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(shown('failed private draft')).toBeTruthy());
    expect(screen.getByRole('dialog')).toBeTruthy();
    expect(document.body.textContent).toContain(patch === 'drain' ? 'drain failed' : 'save failed');

    fireEvent.click(screen.getByRole('button', { name: 'common.save' }));
    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    fireEvent.click(screen.getByRole('button', { name: /agents\.detail\.systemPromptCount/ }));
    expect(shown('saved prompt')).toBeTruthy();
  });

  it('lets a newer reconnect publish satisfy a successful prompt save drain', async () => {
    const agent = brief('agent-a', 'description');
    const firstDrain = deferred<ReturnType<typeof fullAgent>>();
    const reconnect = deferred<ReturnType<typeof fullAgent>>();
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(agent, 'initial prompt'))
      .mockReturnValueOnce(firstDrain.promise)
      .mockReturnValueOnce(reconnect.promise);
    const updateVibeAgent = vi.fn().mockResolvedValue({ ok: true });
    const api = makeApi(vi.fn().mockResolvedValue(listResult(agent)), getVibeAgent, undefined, undefined, updateVibeAgent);
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('description')).toBeTruthy());
    fireEvent.click(screen.getByRole('button', { name: 'agents.detail.systemPromptExpand' }));
    fireEvent.change(screen.getByPlaceholderText('agents.create.systemPromptPlaceholder'), {
      target: { value: 'saved prompt' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'common.save' }));
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));

    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(3));
    act(() => reconnect.resolve(fullAgent(agent, 'saved prompt')));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(screen.queryByText('Agent reconciliation failed')).toBeNull();
    act(() => firstDrain.resolve(fullAgent(agent, 'stale drain')));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(updateVibeAgent).toHaveBeenCalledTimes(1);
  });

  it('keeps the selected catch-up barrier alive when a manual list refresh supersedes it', async () => {
    const agent = brief('agent-a', 'before');
    const gapList = deferred<ReturnType<typeof listResult>>();
    const manualList = deferred<ReturnType<typeof listResult>>();
    const detail = deferred<ReturnType<typeof fullAgent>>();
    const refreshed = { ...agent, description: 'after gap' };
    const listVibeAgents = vi.fn()
      .mockResolvedValueOnce(listResult(agent))
      .mockReturnValueOnce(gapList.promise)
      .mockReturnValueOnce(manualList.promise);
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(agent, 'initial'))
      .mockReturnValueOnce(detail.promise);
    const api = makeApi(listVibeAgents, getVibeAgent);
    renderPage(api);

    await waitFor(() => expect(shown('before')).toBeTruthy());
    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(listVibeAgents).toHaveBeenCalledTimes(2));
    fireEvent.click(screen.getByRole('button', { name: 'common.refresh' }));
    await waitFor(() => expect(listVibeAgents).toHaveBeenCalledTimes(3));

    act(() => manualList.resolve(listResult(refreshed)));
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));
    expect(getVibeAgent).toHaveBeenNthCalledWith(2, 'agent-a', {
      cache: false,
      expectedCodes: ['agent_not_found', 'agent_access_forbidden'],
    });
    act(() => detail.resolve(fullAgent(refreshed, 'reconciled')));
    await waitFor(() => expect(shown('after gap')).toBeTruthy());

    act(() => gapList.resolve(listResult(agent)));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(shown('after gap')).toBeTruthy();
    expect(getVibeAgent).toHaveBeenCalledTimes(2);
  });

  it('publishes the Definitions list only after the authoritative mutation detail drain', async () => {
    const agent = brief('agent-a', 'before');
    const preMutationList = deferred<ReturnType<typeof listResult>>();
    const postDrainList = deferred<ReturnType<typeof listResult>>();
    const drain = deferred<ReturnType<typeof fullAgent>>();
    const finalAgent = { ...agent, description: 'after mutation' };
    const listVibeAgents = vi.fn()
      .mockResolvedValueOnce(listResult(agent))
      .mockReturnValueOnce(preMutationList.promise)
      .mockReturnValueOnce(postDrainList.promise);
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(agent, 'initial'))
      .mockReturnValueOnce(drain.promise)
      .mockResolvedValue(fullAgent(finalAgent, 'final'));
    const updateVibeAgent = vi.fn().mockResolvedValue({ ok: true });
    const api = makeApi(listVibeAgents, getVibeAgent, undefined, undefined, updateVibeAgent);
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('before')).toBeTruthy());
    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(listVibeAgents).toHaveBeenCalledTimes(2));
    fireEvent.change(shown('before'), { target: { value: 'local' } });
    fireEvent.blur(shown('local'));
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));

    act(() => drain.resolve(fullAgent(finalAgent, 'final')));
    await waitFor(() => expect(listVibeAgents).toHaveBeenCalledTimes(3));
    fireEvent.click(screen.getByRole('button', { name: 'agents.detail.systemPromptExpand' }));
    expect(shown('final')).toBeTruthy();
    act(() => postDrainList.resolve(listResult(finalAgent)));
    await waitFor(() => expect(screen.getAllByText('after mutation').length).toBeGreaterThan(0));

    act(() => preMutationList.resolve(listResult(agent)));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getAllByText('after mutation').length).toBeGreaterThan(0);
  });

  it('keeps per-operation mutation outcomes independent within one detail barrier', async () => {
    const agent = brief('agent-a', 'before');
    const descriptionPatch = deferred<unknown>();
    const promptPatch = deferred<unknown>();
    const drain = deferred<ReturnType<typeof fullAgent>>();
    const finalAgent = { ...agent, description: 'server description' };
    const updateVibeAgent = vi.fn()
      .mockReturnValueOnce(descriptionPatch.promise)
      .mockReturnValueOnce(promptPatch.promise);
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(agent, 'initial prompt'))
      .mockReturnValueOnce(drain.promise);
    const api = makeApi(
      vi.fn().mockResolvedValue(listResult(finalAgent)),
      getVibeAgent,
      undefined,
      undefined,
      updateVibeAgent,
    );
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('before')).toBeTruthy());
    fireEvent.change(shown('before'), { target: { value: 'local description' } });
    fireEvent.blur(shown('local description'));
    fireEvent.click(screen.getByRole('button', { name: 'agents.detail.systemPromptExpand' }));
    fireEvent.change(screen.getByPlaceholderText('agents.create.systemPromptPlaceholder'), {
      target: { value: 'saved prompt' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'common.save' }));
    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledTimes(2));

    act(() => promptPatch.resolve({ ok: true }));
    act(() => descriptionPatch.reject({ message: 'description failed' }));
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));
    act(() => drain.resolve(fullAgent(finalAgent, 'saved prompt')));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(screen.getByText('description failed')).toBeTruthy();
    expect(updateVibeAgent).toHaveBeenCalledWith('agent-a', { system_prompt: 'saved prompt' });
  });

  it('clears the reasoning effort in the same patch as a model that has none', async () => {
    // The record must never keep an effort the selected model cannot run, and
    // "no efforts at all" is the case a fallback-shaped fix misses: there is no
    // valid value to swap in, so the field has to be cleared instead.
    modelCatalog = { models: [], reasoningOptions: { 'no-effort-model': [] } };
    const initial = {
      ...brief('agent-a', 'description'),
      model: 'old-model',
      reasoning_effort: 'medium' as const,
    };
    // What the server holds once the patch lands: the new model, and no effort.
    const cleared = fullAgent({ ...initial, model: 'no-effort-model' }, 'initial prompt');
    cleared.agent.reasoning_effort = null;
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(initial, 'initial prompt'))
      .mockResolvedValue(cleared);
    const updateVibeAgent = vi.fn().mockResolvedValue({ ok: true });
    const api = makeApi(vi.fn().mockResolvedValue(listResult(initial)), getVibeAgent, undefined, undefined, updateVibeAgent);
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('description')).toBeTruthy());
    await waitForModelCatalogReady();
    expect(screen.getByRole('button', { name: 'chat.picker.effortOptions.medium', exact: true }).className).toContain('bg-mint-soft');

    fireEvent.click(screen.getByRole('combobox'));
    fireEvent.change(screen.getByPlaceholderText('Search...'), { target: { value: 'no-effort-model' } });
    fireEvent.click(screen.getByText('Use "no-effort-model"'));

    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledWith('agent-a', {
      model: 'no-effort-model',
      reasoning_effort: null,
    }));
    expect(updateVibeAgent).toHaveBeenCalledTimes(1);
    // The whole field goes, not just its segments: an empty outline under a
    // heading reads as a control that failed to load.
    expect(screen.queryByRole('button', { name: 'chat.picker.effortOptions.medium', exact: true })).toBeNull();
    expect(screen.queryByText('agents.detail.effort')).toBeNull();
  });

  it("offers Add model from a Hub backend's model list in place, and reads the list again on return", async () => {
    modelCatalog = { models: ['gpt-hub'] };
    const initial = brief('agent-a', 'description');
    const api = makeApi(vi.fn().mockResolvedValue(listResult(initial)), vi.fn().mockResolvedValue(fullAgent(initial, 'prompt')));
    api.readModelHubAgentCatalogForModelPicker.mockResolvedValue({ backend: 'codex', mode: 'hub' });
    apiRef.current = api;
    vi.spyOn(modelsApi, 'getAgentSources').mockResolvedValue({ backend: 'codex', mode: 'hub', menu_kind: 'fixed', cli_present: true, catalog_models: [] } as never);
    vi.spyOn(modelsApi, 'getAgentModelCandidates').mockResolvedValue({ builtin: [], providers: [], in_list: [] });
    const LocationProbe = () => {
      const location = useLocation();
      return <output data-testid="location">{`${location.pathname}${location.search}`}</output>;
    };
    const page = (surfaceActive: boolean) => (
      <InstanceAuthorizationContext.Provider
        value={{ remote: false, instanceKind: null, instanceRole: 'owner', capabilities: { ...OWNER_INSTANCE_CAPABILITIES, can_manage_agents: true } }}
      >
        <RouteSurfaceActiveContext.Provider value={surfaceActive}>
          <MemoryRouter initialEntries={['/agents']}>
            <AgentsPage />
            <LocationProbe />
          </MemoryRouter>
        </RouteSurfaceActiveContext.Provider>
      </InstanceAuthorizationContext.Provider>
    );
    const view = render(page(true));
    await waitFor(() => expect(shown('description')).toBeTruthy());
    await waitForModelCatalogReady();
    const reads = modelCatalogReads;

    // Settings covers the page and uncovers it: the Model Hub may have edited the
    // list, so the rows read before the visit are not offered meanwhile.
    deferModelReads = true;
    view.rerender(page(false));
    view.rerender(page(true));
    expect(modelCatalogReads).toBe(reads + 1);

    // Neither a model nor an effort read before the visit can be picked meanwhile.
    expect((screen.getByRole('button', { name: 'chat.picker.effortOptions.medium', exact: true }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(screen.getByRole('combobox'));
    expect(screen.queryByRole('option', { name: 'gpt-hub' })).toBeNull();
    act(() => pendingModelReads.shift()!());
    expect(screen.getByRole('option', { name: 'gpt-hub' })).toBeTruthy();
    expect((screen.getByRole('button', { name: 'chat.picker.effortOptions.medium', exact: true, hidden: true }) as HTMLButtonElement).disabled).toBe(false);
    fireEvent.click(await screen.findByText('chat.picker.addModel'));
    // The add dialog opens over the page instead of leaving for Settings.
    expect(await screen.findByRole('dialog', { name: /^settings\.models\.gateway\.picker\.title/ })).toBeTruthy();
    expect(screen.getByTestId('location').textContent).toBe('/agents');
  });

  it('keeps an unset server effort unset instead of lighting a default', async () => {
    // The reported inconsistency: the panel showed `medium` for an agent the
    // server held at null, so switching models sent only `model` and the record
    // stayed effort-less while the UI claimed otherwise.
    modelCatalog = {
      models: [],
      reasoningOptions: {
        'no-effort-model': [],
        'reasoning-model': [{ value: 'medium', label: 'Medium' }],
      },
    };
    const initial = {
      ...brief('agent-a', 'description'),
      model: 'no-effort-model',
      reasoning_effort: null,
    };
    const full = fullAgent(initial, 'initial prompt');
    full.agent.reasoning_effort = null;
    // What the server holds after the patch: the new model, and still no effort.
    const switched = fullAgent({ ...initial, model: 'reasoning-model' }, 'initial prompt');
    switched.agent.reasoning_effort = null;
    const getVibeAgent = vi.fn().mockResolvedValueOnce(full).mockResolvedValue(switched);
    const updateVibeAgent = vi.fn().mockResolvedValue({ ok: true });
    const api = makeApi(vi.fn().mockResolvedValue(listResult(initial)), getVibeAgent, undefined, undefined, updateVibeAgent);
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('description')).toBeTruthy());
    await waitForModelCatalogReady();
    expect(screen.queryByText('agents.detail.effort')).toBeNull();

    fireEvent.click(screen.getByRole('combobox'));
    fireEvent.change(screen.getByPlaceholderText('Search...'), { target: { value: 'reasoning-model' } });
    fireEvent.click(screen.getByText('Use "reasoning-model"'));

    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledWith('agent-a', { model: 'reasoning-model' }));
    // The column is back because this model has one, but no segment is chosen:
    // the server holds no effort, and the panel may not invent one.
    expect(screen.getByText('agents.detail.effort')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'chat.picker.effortOptions.medium', exact: true }).className).not.toContain('bg-mint-soft');
  });

  it('MH-EFFORT-MENU-003: shows a saved effort routing now refuses on every hop as itself, and says so', async () => {
    // Model Hub leaves the explicit Off (`none`) out of the menu, but this Agent still sends it.
    modelCatalog = {
      models: [],
      reasoningOptions: { 'reasoning-model': [{ value: 'medium', label: 'Medium' }] },
      effortMenus: { 'reasoning-model': { omitted: ['none'], not_on: {} } },
    };
    const initial = { ...brief('agent-a', 'description'), model: 'reasoning-model', reasoning_effort: 'none' };
    const getVibeAgent = vi.fn().mockResolvedValue(fullAgent(initial, 'initial prompt'));
    const api = makeApi(vi.fn().mockResolvedValue(listResult(initial)), getVibeAgent);
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('description')).toBeTruthy());
    await waitForModelCatalogReady();
    // Named as the page names it anywhere else, not as the raw token.
    expect(screen.getByText('chat.picker.effortOptions.none').getAttribute('title')).toBe('chat.picker.effortRefused');
    expect(screen.queryByText('none', { exact: true })).toBeNull();
    expect(screen.getByText('chat.picker.effortRefused')).toBeTruthy();
    // It is not offered: only what routing still serves can be picked.
    expect(screen.queryByRole('button', { name: 'chat.picker.effortOptions.none' })).toBeNull();
    expect(screen.getByRole('button', { name: 'chat.picker.effortOptions.medium', exact: true }).className).not.toContain('bg-mint-soft');
  });

  it('writes nothing, and keeps a refused saved effort, when the current model is chosen again', async () => {
    modelCatalog = {
      models: [],
      reasoningOptions: { 'reasoning-model': [{ value: 'medium', label: 'Medium' }] },
      effortMenus: { 'reasoning-model': { omitted: ['xhigh'], not_on: {} } },
    };
    const initial = { ...brief('agent-a', 'description'), model: 'reasoning-model', reasoning_effort: 'xhigh' };
    const getVibeAgent = vi.fn().mockResolvedValue(fullAgent(initial, 'initial prompt'));
    const updateVibeAgent = vi.fn().mockResolvedValue({ ok: true });
    const api = makeApi(vi.fn().mockResolvedValue(listResult(initial)), getVibeAgent, undefined, undefined, updateVibeAgent);
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('description')).toBeTruthy());
    await waitForModelCatalogReady();
    fireEvent.click(screen.getByRole('combobox'));
    fireEvent.change(screen.getByPlaceholderText('Search...'), { target: { value: 'reasoning-model' } });
    fireEvent.click(screen.getByText('Use "reasoning-model"'));

    expect(updateVibeAgent).not.toHaveBeenCalled();
    expect(screen.getByText('chat.picker.effortOptions.xhigh', { exact: true }).getAttribute('title')).toBe('chat.picker.effortRefused');
  });

  it('highlights the single aliased effort without refusal and preserves raw saved xhigh across unrelated edits', async () => {
    modelCatalog = {
      models: ['gemini-4-carbon'],
      reasoningOptions: {
        'gemini-4-carbon': [
          { value: 'low', label: 'low' },
          { value: 'medium', label: 'medium' },
          { value: 'high', label: 'high' },
        ],
      },
      effortMenus: { 'gemini-4-carbon': { omitted: [], not_on: {}, aliases: { xhigh: 'high' } } },
    };
    const initial = { ...brief('agent-a', 'initial note'), model: 'gemini-4-carbon', reasoning_effort: 'xhigh' };
    const updated = { ...initial, description: 'edited note' };
    const getVibeAgent = vi.fn().mockResolvedValue(fullAgent(initial, 'initial prompt'));
    const updateVibeAgent = vi.fn().mockResolvedValue({ ok: true, agent: fullAgent(updated, 'initial prompt') });
    const api = makeApi(vi.fn().mockResolvedValue(listResult(initial)), getVibeAgent, undefined, undefined, updateVibeAgent);
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('initial note')).toBeTruthy());
    await waitForModelCatalogReady();
    // Both detail segmented control and list row summary display canonical `high`; no duplicate or refusal.
    expect(screen.getByRole('button', { name: 'chat.picker.effortOptions.high', exact: true }).className).toContain('bg-mint-soft');
    expect(screen.getByText('gemini-4-carbon · high')).toBeTruthy();
    expect(screen.queryByText('gemini-4-carbon · xhigh')).toBeNull();
    expect(screen.queryByRole('button', { name: 'chat.picker.effortOptions.xhigh', exact: true })).toBeNull();
    expect(screen.queryByText('chat.picker.effortRefused')).toBeNull();

    // Editing an unrelated field sends only that field, leaving raw saved `xhigh` intact.
    const desc = screen.getByDisplayValue('initial note');
    fireEvent.change(desc, { target: { value: 'edited note' } });
    fireEvent.blur(desc);
    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledWith('agent-a', { description: 'edited note' }));
    expect(updateVibeAgent).toHaveBeenCalledTimes(1);
  });

  it('keeps true refusal treatment when both an alias and its target are omitted', async () => {
    modelCatalog = {
      models: ['gemini-4-carbon'],
      reasoningOptions: {
        'gemini-4-carbon': [{ value: 'low', label: 'low' }, { value: 'medium', label: 'medium' }],
      },
      effortMenus: {
        'gemini-4-carbon': { omitted: ['high', 'xhigh'], not_on: {}, aliases: { xhigh: 'high' } },
      },
    };
    const initial = { ...brief('agent-a', 'refused note'), model: 'gemini-4-carbon', reasoning_effort: 'xhigh' };
    const getVibeAgent = vi.fn().mockResolvedValue(fullAgent(initial, 'initial prompt'));
    const api = makeApi(vi.fn().mockResolvedValue(listResult(initial)), getVibeAgent);
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('refused note')).toBeTruthy());
    await waitForModelCatalogReady();
    expect(screen.getByText('gemini-4-carbon · xhigh')).toBeTruthy();
    expect(screen.getByText('chat.picker.effortOptions.xhigh', { exact: true }).getAttribute('title')).toBe('chat.picker.effortRefused');
    expect(screen.getByText('chat.picker.effortRefused')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'chat.picker.effortOptions.medium', exact: true }).className).not.toContain('bg-mint-soft');
  });

  it('preserves raw saved xhigh across GPT -> Carbon -> GPT model switches and falls back only on incompatible models', async () => {
    modelCatalog = {
      models: ['gpt-6-astra', 'gemini-4-carbon', 'gemini-basic'],
      reasoningOptions: {
        'gpt-6-astra': [
          { value: 'low', label: 'low' },
          { value: 'medium', label: 'medium' },
          { value: 'high', label: 'high' },
          { value: 'xhigh', label: 'xhigh' },
        ],
        'gemini-4-carbon': [
          { value: 'low', label: 'low' },
          { value: 'medium', label: 'medium' },
          { value: 'high', label: 'high' },
        ],
        'gemini-basic': [
          { value: 'low', label: 'low' },
          { value: 'medium', label: 'medium' },
        ],
      },
      effortMenus: {
        'gpt-6-astra': { omitted: [], not_on: {} },
        'gemini-4-carbon': { omitted: [], not_on: {}, aliases: { xhigh: 'high' } },
        'gemini-basic': { omitted: [], not_on: {} },
      },
    };
    let stored = { ...brief('agent-a', 'round-trip note'), model: 'gpt-6-astra', reasoning_effort: 'xhigh' as string | null };
    const listVibeAgents = vi.fn().mockImplementation(async () => listResult(stored));
    const getVibeAgent = vi.fn().mockImplementation(async () => fullAgent(stored, 'initial prompt'));
    const updateVibeAgent = vi.fn().mockImplementation(async (_name: string, patch: Partial<typeof stored>) => {
      stored = { ...stored, ...patch };
      return { ok: true, agent: fullAgent(stored, 'initial prompt') };
    });
    const api = makeApi(listVibeAgents, getVibeAgent, undefined, undefined, updateVibeAgent);
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('round-trip note')).toBeTruthy());
    await waitForModelCatalogReady();
    expect(screen.getByRole('button', { name: 'chat.picker.effortOptions.xhigh', exact: true }).className).toContain('bg-mint-soft');
    expect(screen.getByText('gpt-6-astra · xhigh')).toBeTruthy();

    const pickModel = (value: string) => {
      fireEvent.click(screen.getByRole('combobox'));
      fireEvent.click(screen.getByRole('option', { name: value }));
    };

    // GPT -> Carbon: persists only `{ model: 'gemini-4-carbon' }`, preserving raw `xhigh`, while displaying canonical `high`.
    pickModel('gemini-4-carbon');
    await waitFor(() => expect(updateVibeAgent).toHaveBeenNthCalledWith(1, 'agent-a', { model: 'gemini-4-carbon' }));
    await waitFor(() => expect(screen.getByRole('button', { name: 'chat.picker.effortOptions.high', exact: true }).className).toContain('bg-mint-soft'));
    expect(screen.getByText('gemini-4-carbon · high')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'chat.picker.effortOptions.xhigh', exact: true })).toBeNull();

    // Carbon -> GPT: raw `xhigh` survived and returns active on GPT.
    pickModel('gpt-6-astra');
    await waitFor(() => expect(updateVibeAgent).toHaveBeenNthCalledWith(2, 'agent-a', { model: 'gpt-6-astra' }));
    await waitFor(() => expect(screen.getByRole('button', { name: 'chat.picker.effortOptions.xhigh', exact: true }).className).toContain('bg-mint-soft'));
    expect(screen.getByText('gpt-6-astra · xhigh')).toBeTruthy();

    // GPT -> incompatible model without alias: falls back via compatibleEffort and persists the fallback.
    pickModel('gemini-basic');
    await waitFor(() => expect(updateVibeAgent).toHaveBeenNthCalledWith(3, 'agent-a', {
      model: 'gemini-basic',
      reasoning_effort: 'medium',
    }));
  });

  it('reads the effort menu again as the effort field is used, since any turn can change it', async () => {
    modelCatalog = {
      models: [],
      reasoningOptions: { 'reasoning-model': [{ value: 'medium', label: 'Medium' }, { value: 'xhigh', label: 'xhigh' }] },
      effortMenus: { 'reasoning-model': { omitted: [], not_on: {} } },
    };
    const initial = { ...brief('agent-a', 'description'), model: 'reasoning-model', reasoning_effort: 'medium' };
    const getVibeAgent = vi.fn().mockResolvedValue(fullAgent(initial, 'initial prompt'));
    const api = makeApi(vi.fn().mockResolvedValue(listResult(initial)), getVibeAgent);
    renderPage(api, { canManageAgents: true });
    await waitFor(() => expect(screen.getByRole('button', { name: 'chat.picker.effortOptions.xhigh', exact: true })).toBeTruthy());
    await waitForModelCatalogReady();

    // Another session's turn records that every hop refuses `xhigh`.
    modelCatalog = {
      models: [],
      reasoningOptions: { 'reasoning-model': [{ value: 'medium', label: 'Medium' }] },
      effortMenus: { 'reasoning-model': { omitted: ['xhigh'], not_on: {} } },
    };
    fireEvent.pointerEnter(document.querySelector('[data-effort-field]') as HTMLElement);
    await waitFor(() => expect(screen.queryByRole('button', { name: 'chat.picker.effortOptions.xhigh', exact: true })).toBeNull());
  });

  it.each(['settled hover', 'pending hover', 'keyboard', 'touch'] as const)(
    'saves a single effort choice after %s without losing it to catalog refresh',
    async (interaction) => {
      const user = userEvent.setup();
      modelCatalog = {
        models: [],
        reasoningOptions: { 'reasoning-model': [{ value: 'medium', label: 'Medium' }, { value: 'high', label: 'High' }] },
        effortMenus: { 'reasoning-model': { omitted: [], not_on: {} } },
      };
      const initial = { ...brief('agent-a', 'description'), model: 'reasoning-model', reasoning_effort: 'medium' };
      const saved = { ...initial, reasoning_effort: 'high' };
      const updateVibeAgent = vi.fn().mockResolvedValue({ ok: true });
      const api = makeApi(
        vi.fn().mockResolvedValue(listResult(initial)),
        vi.fn().mockResolvedValueOnce(fullAgent(initial, 'prompt')).mockResolvedValue(fullAgent(saved, 'prompt')),
        undefined, undefined, updateVibeAgent,
      );
      renderPage(api, { canManageAgents: true });
      const high = await screen.findByRole('button', { name: 'chat.picker.effortOptions.high', exact: true });
      await waitForModelCatalogReady();
      const reads = modelCatalogReads;
      deferModelReads = true;

      if (interaction === 'keyboard') {
        act(() => high.focus());
        await user.keyboard('{Enter}');
      } else if (interaction === 'touch') {
        await user.pointer([{ keys: '[TouchA>]', target: high }, { keys: '[/TouchA]' }]);
      } else {
        await user.hover(high);
        if (interaction === 'settled hover') act(() => pendingModelReads.shift()!());
        // Unlike fireEvent.click, this includes the pointer-induced focus that
        // used to start another read and disable the button before its click.
        await user.click(high);
      }

      if (interaction !== 'settled hover') {
        expect(updateVibeAgent).not.toHaveBeenCalled();
        act(() => pendingModelReads.shift()!());
      }
      await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledWith('agent-a', { reasoning_effort: 'high' }));
      expect(updateVibeAgent).toHaveBeenCalledTimes(1);
      expect(modelCatalogReads).toBe(reads + 1);
      await waitFor(() => expect(screen.getByRole('button', { name: 'chat.picker.effortOptions.high', exact: true }).className).toContain('bg-mint-soft'));
    },
  );

  it('keeps only the latest effort choice while the catalog read is pending', async () => {
    const user = userEvent.setup();
    modelCatalog = {
      models: [],
      reasoningOptions: { 'reasoning-model': [{ value: 'medium', label: 'Medium' }, { value: 'high', label: 'High' }] },
      effortMenus: { 'reasoning-model': { omitted: [], not_on: {} } },
    };
    const initial = { ...brief('agent-a', 'description'), model: 'reasoning-model', reasoning_effort: 'medium' };
    const updateVibeAgent = vi.fn().mockResolvedValue({ ok: true });
    const api = makeApi(
      vi.fn().mockResolvedValue(listResult(initial)), vi.fn().mockResolvedValue(fullAgent(initial, 'prompt')),
      undefined, undefined, updateVibeAgent,
    );
    renderPage(api, { canManageAgents: true });
    const high = await screen.findByRole('button', { name: 'chat.picker.effortOptions.high', exact: true });
    await waitForModelCatalogReady();
    deferModelReads = true;
    await user.click(high);
    await user.click(screen.getByRole('button', { name: 'chat.picker.effortOptions.medium', exact: true }));
    expect(updateVibeAgent).not.toHaveBeenCalled();
    act(() => pendingModelReads.shift()!());
    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledWith('agent-a', { reasoning_effort: 'medium' }));
    expect(updateVibeAgent).toHaveBeenCalledTimes(1);
  });

  it('MH-EFFORT-MENU-004: validates a queued effort choice against the refreshed menu before writing', async () => {
    modelCatalog = {
      models: [],
      reasoningOptions: { 'reasoning-model': [{ value: 'medium', label: 'Medium' }, { value: 'xhigh', label: 'xhigh' }] },
      effortMenus: { 'reasoning-model': { omitted: [], not_on: {} } },
    };
    const initial = { ...brief('agent-a', 'description'), model: 'reasoning-model', reasoning_effort: 'medium' };
    const updateVibeAgent = vi.fn().mockResolvedValue({ ok: true, agent: fullAgent(initial, 'prompt') });
    const api = makeApi(
      vi.fn().mockResolvedValue(listResult(initial)), vi.fn().mockResolvedValue(fullAgent(initial, 'prompt')),
      undefined, undefined, updateVibeAgent,
    );
    renderPage(api, { canManageAgents: true });
    await waitFor(() => expect(screen.getByRole('button', { name: 'chat.picker.effortOptions.xhigh', exact: true })).toBeTruthy());
    await waitForModelCatalogReady();

    // Another session's turn records that every hop refuses `xhigh`; the re-read is still out.
    modelCatalog = {
      models: [],
      reasoningOptions: { 'reasoning-model': [{ value: 'medium', label: 'Medium' }] },
      effortMenus: { 'reasoning-model': { omitted: ['xhigh'], not_on: {} } },
    };
    deferModelReads = true;
    fireEvent.pointerEnter(document.querySelector('[data-effort-field]') as HTMLElement);
    const xhigh = screen.getByRole('button', { name: 'chat.picker.effortOptions.xhigh', exact: true }) as HTMLButtonElement;
    expect(xhigh.disabled).toBe(false);
    fireEvent.click(xhigh);
    // A model choice keeps or falls back from the effort, so it waits for the answer too.
    expect((screen.getByRole('combobox') as HTMLButtonElement).disabled).toBe(true);
    expect(updateVibeAgent).not.toHaveBeenCalled();

    act(() => pendingModelReads.shift()!());
    expect(screen.queryByRole('button', { name: 'chat.picker.effortOptions.xhigh', exact: true })).toBeNull();
    expect(updateVibeAgent).not.toHaveBeenCalled();
    expect(showToast).toHaveBeenCalledWith('agents.detail.effortUnavailable:{"effort":"chat.picker.effortOptions.xhigh"}', 'error');
    expect((screen.getByRole('button', { name: 'chat.picker.effortOptions.medium', exact: true }) as HTMLButtonElement).disabled).toBe(false);
  });

  it('keeps the last Hub effort menu when a refresh falls back to the native list, and asks Hub again next time', async () => {
    const hub = {
      models: [],
      reasoningOptions: { 'reasoning-model': [{ value: 'medium', label: 'Medium' }] },
      effortMenus: { 'reasoning-model': { omitted: ['xhigh'], not_on: {} } },
    };
    modelCatalog = hub;
    const initial = { ...brief('agent-a', 'description'), model: 'reasoning-model', reasoning_effort: 'medium' };
    const api = makeApi(vi.fn().mockResolvedValue(listResult(initial)), vi.fn().mockResolvedValue(fullAgent(initial, 'prompt')));
    renderPage(api, { canManageAgents: true });
    await waitFor(() => expect(screen.getByRole('button', { name: 'chat.picker.effortOptions.medium', exact: true })).toBeTruthy());
    await waitForModelCatalogReady();
    const field = () => document.querySelector('[data-effort-field]') as HTMLElement;

    // A refresh whose Hub read failed answers with the native ladder, which offers `xhigh`.
    const native = { models: [], reasoningOptions: { 'reasoning-model': [{ value: 'medium', label: 'Medium' }, { value: 'xhigh', label: 'xhigh' }] } };
    modelCatalog = { ...native, hubUnread: true };
    fireEvent.pointerEnter(field());
    expect(screen.queryByRole('button', { name: 'chat.picker.effortOptions.xhigh', exact: true })).toBeNull();

    // Hub answers again, and the next use of the field still asks it.
    modelCatalog = hub;
    const reads = modelCatalogReads;
    fireEvent.pointerEnter(field());
    expect(modelCatalogReads).toBe(reads + 1);

    // Another tab switched the backend to Direct: a confirmed answer replaces the Hub one.
    modelCatalog = native;
    fireEvent.pointerEnter(field());
    expect(screen.getByRole('button', { name: 'chat.picker.effortOptions.xhigh', exact: true })).toBeTruthy();
    // And the Hub-only re-reads end with it: a native read may start a CLI.
    const directReads = modelCatalogReads;
    fireEvent.pointerEnter(field());
    expect(modelCatalogReads).toBe(directReads);
  });

  it('does not let an older catalog retry drain a choice waiting for a newer refresh', async () => {
    const hub = {
      models: [],
      reasoningOptions: { 'reasoning-model': [{ value: 'medium', label: 'Medium' }, { value: 'high', label: 'High' }] },
      effortMenus: { 'reasoning-model': { omitted: [], not_on: {} } },
    };
    modelCatalog = hub;
    const initial = { ...brief('agent-a', 'description'), model: 'reasoning-model', reasoning_effort: 'medium' };
    const updateVibeAgent = vi.fn().mockResolvedValue({ ok: true });
    const api = makeApi(
      vi.fn().mockResolvedValue(listResult(initial)), vi.fn().mockResolvedValue(fullAgent(initial, 'prompt')),
      undefined, undefined, updateVibeAgent,
    );
    renderPage(api, { canManageAgents: true });
    const high = await screen.findByRole('button', { name: 'chat.picker.effortOptions.high', exact: true });
    await waitForModelCatalogReady();
    const field = document.querySelector('[data-effort-field]') as HTMLElement;
    deferModelReads = true;
    modelCatalog = {
      models: [], reasoningOptions: hub.reasoningOptions, hubUnread: true, catalogRefreshPending: true,
    };
    fireEvent.pointerEnter(field);
    // A native fallback settles the approach but its loader can answer again
    // after a catalogRefreshPending retry. Retain that same loader callback.
    const oldAnswer = pendingModelReads.shift()!;
    act(() => oldAnswer());

    modelCatalog = {
      models: [],
      reasoningOptions: { 'reasoning-model': [{ value: 'medium', label: 'Medium' }] },
      effortMenus: { 'reasoning-model': { omitted: ['high'], not_on: {} } },
    };
    fireEvent.pointerLeave(field);
    fireEvent.pointerEnter(field);
    fireEvent.click(high);
    expect(updateVibeAgent).not.toHaveBeenCalled();

    // A retry from the older approach must not settle the new read or submit
    // its queued choice using an older menu that still offers high.
    await act(async () => oldAnswer());
    expect(updateVibeAgent).not.toHaveBeenCalled();
    expect(field.getAttribute('aria-busy')).toBe('true');
    act(() => pendingModelReads.shift()!());
    expect(updateVibeAgent).not.toHaveBeenCalled();
    expect(screen.queryByRole('button', { name: 'chat.picker.effortOptions.high', exact: true })).toBeNull();
    expect(showToast).toHaveBeenCalledWith('agents.detail.effortUnavailable:{"effort":"chat.picker.effortOptions.high"}', 'error');
  });

  it('validates a queued choice against the last Hub menu when the refresh falls back to a native list', async () => {
    modelCatalog = {
      models: [],
      reasoningOptions: { 'reasoning-model': [{ value: 'medium', label: 'Medium' }, { value: 'high', label: 'High' }] },
      effortMenus: { 'reasoning-model': { omitted: [], not_on: {} } },
    };
    const initial = { ...brief('agent-a', 'description'), model: 'reasoning-model', reasoning_effort: 'medium' };
    const saved = { ...initial, reasoning_effort: 'high' };
    const updateVibeAgent = vi.fn().mockResolvedValue({ ok: true });
    const api = makeApi(
      vi.fn().mockResolvedValue(listResult(initial)),
      vi.fn().mockResolvedValueOnce(fullAgent(initial, 'prompt')).mockResolvedValue(fullAgent(saved, 'prompt')),
      undefined, undefined, updateVibeAgent,
    );
    renderPage(api, { canManageAgents: true });
    const high = await screen.findByRole('button', { name: 'chat.picker.effortOptions.high', exact: true });
    await waitForModelCatalogReady();
    // The native fallback does not know about high, but an unread Hub cannot
    // revoke what its last accepted answer offered.
    modelCatalog = {
      models: [],
      reasoningOptions: { 'reasoning-model': [{ value: 'medium', label: 'Medium' }] },
      hubUnread: true,
    };
    deferModelReads = true;
    fireEvent.pointerEnter(high);
    fireEvent.click(high);
    expect(api.updateVibeAgent).not.toHaveBeenCalled();
    act(() => pendingModelReads.shift()!());
    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledWith('agent-a', { reasoning_effort: 'high' }));
    expect(updateVibeAgent).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(screen.getByRole('button', { name: 'chat.picker.effortOptions.high', exact: true }).className).toContain('bg-mint-soft'));
    expect(showToast).not.toHaveBeenCalledWith(expect.stringContaining('agents.detail.effortUnavailable'), 'error');
  });

  it('reads the effort menu once per approach to the field, not on every focus move inside it', async () => {
    modelCatalog = {
      models: [],
      reasoningOptions: { 'reasoning-model': [{ value: 'medium', label: 'Medium' }, { value: 'high', label: 'High' }] },
      effortMenus: { 'reasoning-model': { omitted: [], not_on: {} } },
    };
    const initial = { ...brief('agent-a', 'description'), model: 'reasoning-model', reasoning_effort: 'medium' };
    const api = makeApi(vi.fn().mockResolvedValue(listResult(initial)), vi.fn().mockResolvedValue(fullAgent(initial, 'prompt')));
    renderPage(api, { canManageAgents: true });
    await waitFor(() => expect(screen.getByRole('button', { name: 'chat.picker.effortOptions.high', exact: true })).toBeTruthy());
    await waitForModelCatalogReady();
    const field = document.querySelector('[data-effort-field]') as HTMLElement;
    const medium = screen.getByRole('button', { name: 'chat.picker.effortOptions.medium', exact: true });
    const high = screen.getByRole('button', { name: 'chat.picker.effortOptions.high', exact: true });

    deferModelReads = true;
    const reads = modelCatalogReads;
    // The pointer arrives and the click focuses a button: one approach, one read.
    fireEvent.pointerEnter(field);
    fireEvent.focusIn(medium);
    expect(modelCatalogReads).toBe(reads + 1);
    act(() => pendingModelReads.shift()!());

    // Tabbing between the field's own buttons is not a new approach.
    fireEvent.focusIn(high, { relatedTarget: medium });
    expect(modelCatalogReads).toBe(reads + 1);
  });

  it('drops a queued effort choice if reconciliation changes the model before the menu answers', async () => {
    modelCatalog = {
      models: ['old-model', 'new-model'],
      reasoningOptions: {
        'old-model': [{ value: 'medium', label: 'Medium' }, { value: 'high', label: 'High' }],
        'new-model': [],
      },
      effortMenus: { 'old-model': { omitted: [], not_on: {} }, 'new-model': { omitted: [], not_on: {} } },
    };
    const initial = { ...brief('agent-a', 'description'), model: 'old-model', reasoning_effort: 'medium' };
    const getVibeAgent = vi.fn().mockResolvedValue(fullAgent(initial, 'prompt'));
    const api = makeApi(vi.fn().mockResolvedValue(listResult(initial)), getVibeAgent);
    renderPage(api, { canManageAgents: true });
    const high = await screen.findByRole('button', { name: 'chat.picker.effortOptions.high', exact: true });
    await waitForModelCatalogReady();
    deferModelReads = true;
    fireEvent.pointerEnter(high);
    fireEvent.click(high);
    expect(api.updateVibeAgent).not.toHaveBeenCalled();

    getVibeAgent.mockResolvedValue(fullAgent({ ...initial, model: 'new-model' }, 'prompt'));
    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(screen.getByRole('combobox').textContent).toContain('new-model'));
    expect(document.querySelector('[data-effort-field]')).toBeNull();
    act(() => pendingModelReads.shift()!());
    expect(api.updateVibeAgent).not.toHaveBeenCalled();

    // Removing a hovered field sends no pointerleave. If it returns, keyboard
    // entry must still refresh rather than inheriting that old pointer presence.
    getVibeAgent.mockResolvedValue(fullAgent(initial, 'prompt'));
    act(() => handlers?.onConnected?.());
    const restoredHigh = await screen.findByRole('button', { name: 'chat.picker.effortOptions.high', exact: true });
    const reads = modelCatalogReads;
    act(() => restoredHigh.focus());
    expect(modelCatalogReads).toBe(reads + 1);
    act(() => pendingModelReads.shift()!());
    expect(api.updateVibeAgent).not.toHaveBeenCalled();
  });

  it('drops a queued effort choice when another Agent is selected', async () => {
    modelCatalog = {
      models: [],
      reasoningOptions: { 'reasoning-model': [{ value: 'medium', label: 'Medium' }, { value: 'high', label: 'High' }] },
      effortMenus: { 'reasoning-model': { omitted: [], not_on: {} } },
    };
    const a = { ...brief('agent-a', 'first description'), model: 'reasoning-model', reasoning_effort: 'medium' };
    const b = { ...brief('agent-b', 'second description'), model: 'reasoning-model', reasoning_effort: 'medium' };
    const api = makeApi(
      vi.fn().mockResolvedValue(listResult([a, b])),
      vi.fn((name: string) => Promise.resolve(fullAgent(name === a.name ? a : b, 'prompt'))),
    );
    renderPage(api, { canManageAgents: true });
    const high = await screen.findByRole('button', { name: 'chat.picker.effortOptions.high', exact: true });
    await waitForModelCatalogReady();
    deferModelReads = true;
    fireEvent.pointerEnter(high);
    fireEvent.click(high);
    fireEvent.click(screen.getByText('agent-b'));
    await findShown('second description');
    act(() => pendingModelReads.splice(0).forEach((answer) => answer()));
    expect(api.updateVibeAgent).not.toHaveBeenCalled();
  });

  it('drops an effort-menu read and queued choice when Settings covers the page', async () => {
    modelCatalog = {
      models: [],
      reasoningOptions: { 'reasoning-model': [{ value: 'medium', label: 'Medium' }, { value: 'xhigh', label: 'xhigh' }] },
      effortMenus: { 'reasoning-model': { omitted: [], not_on: {} } },
    };
    const initial = { ...brief('agent-a', 'description'), model: 'reasoning-model', reasoning_effort: 'medium' };
    const api = makeApi(vi.fn().mockResolvedValue(listResult(initial)), vi.fn().mockResolvedValue(fullAgent(initial, 'prompt')));
    apiRef.current = api;
    const page = (surfaceActive: boolean) => (
      <InstanceAuthorizationContext.Provider
        value={{ remote: false, instanceKind: null, instanceRole: 'owner', capabilities: { ...OWNER_INSTANCE_CAPABILITIES, can_manage_agents: true } }}
      >
        <RouteSurfaceActiveContext.Provider value={surfaceActive}>
          <MemoryRouter initialEntries={['/agents']}>
            <AgentsPage />
          </MemoryRouter>
        </RouteSurfaceActiveContext.Provider>
      </InstanceAuthorizationContext.Provider>
    );
    const view = render(page(true));
    await waitFor(() => expect(screen.getByRole('button', { name: 'chat.picker.effortOptions.xhigh', exact: true })).toBeTruthy());
    await waitForModelCatalogReady();

    // A refresh goes out with the old menu, then Settings covers the page while a
    // turn elsewhere records that every hop refuses `xhigh`.
    deferModelReads = true;
    fireEvent.pointerEnter(document.querySelector('[data-effort-field]') as HTMLElement);
    fireEvent.click(screen.getByRole('button', { name: 'chat.picker.effortOptions.xhigh', exact: true }));
    expect(api.updateVibeAgent).not.toHaveBeenCalled();
    modelCatalog = {
      models: [],
      reasoningOptions: { 'reasoning-model': [{ value: 'medium', label: 'Medium' }] },
      effortMenus: { 'reasoning-model': { omitted: ['xhigh'], not_on: {} } },
    };
    view.rerender(page(false));
    view.rerender(page(true));
    const [stale, fresh] = pendingModelReads;
    act(() => fresh());
    expect(screen.queryByRole('button', { name: 'chat.picker.effortOptions.xhigh', exact: true })).toBeNull();
    // The read from before the visit lands last, and must not bring `xhigh` back.
    act(() => stale());
    expect(screen.queryByRole('button', { name: 'chat.picker.effortOptions.xhigh', exact: true })).toBeNull();
    expect(api.updateVibeAgent).not.toHaveBeenCalled();
  });

  it('keeps an already selected stale model on the trigger and refreshes Hub routeable options on combobox open', async () => {
    modelCatalog = {
      models: ['gemini-3.8-flash-high', 'gemini-3.8-flash-tiered'],
      reasoningOptions: {
        'gemini-3.8-flash-high': [{ value: 'high', label: 'High' }],
        'gemini-3.8-flash-tiered': [{ value: 'high', label: 'High' }],
      },
      effortMenus: {
        'gemini-3.8-flash-high': { omitted: [], not_on: {} },
        'gemini-3.8-flash-tiered': { omitted: [], not_on: {} },
      },
    };
    const initial = {
      ...brief('agent-a', 'description'),
      model: 'gemini-3.8-flash-high',
      reasoning_effort: 'high' as const,
    };
    const updateVibeAgent = vi.fn().mockResolvedValue({ ok: true });
    const api = makeApi(
      vi.fn().mockResolvedValue(listResult(initial)),
      vi.fn().mockResolvedValue(fullAgent(initial, 'prompt')),
      undefined,
      undefined,
      updateVibeAgent,
    );
    renderPage(api, { canManageAgents: true });
    await waitFor(() => expect(screen.getByRole('combobox').textContent).toContain('gemini-3.8-flash-high'));
    await waitForModelCatalogReady();

    // The engine drops gemini-3.8-flash-high (routeable=false) while the page stays open.
    modelCatalog = {
      models: ['gemini-3.8-flash-tiered'],
      reasoningOptions: { 'gemini-3.8-flash-tiered': [{ value: 'high', label: 'High' }] },
      effortMenus: { 'gemini-3.8-flash-tiered': { omitted: [], not_on: {} } },
    };
    const trigger = screen.getByRole('combobox');
    fireEvent.click(trigger);

    // Trigger keeps the stale choice without silently replacing it; dropdown offers only routeable models.
    expect(trigger.textContent).toContain('gemini-3.8-flash-high');
    expect(screen.queryByRole('option', { name: 'gemini-3.8-flash-high' })).toBeNull();
    const routeable = screen.getByRole('option', { name: 'gemini-3.8-flash-tiered' });
    expect(updateVibeAgent).not.toHaveBeenCalled();

    fireEvent.click(routeable);
    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledWith('agent-a', { model: 'gemini-3.8-flash-tiered' }));
  });

  it('keeps a still-valid effort untouched when the model changes', async () => {
    modelCatalog = {
      models: [],
      reasoningOptions: { 'reasoning-model': [{ value: 'medium', label: 'Medium' }] },
    };
    const initial = {
      ...brief('agent-a', 'description'),
      model: 'old-model',
      reasoning_effort: 'medium' as const,
    };
    const getVibeAgent = vi.fn().mockResolvedValue(fullAgent(initial, 'initial prompt'));
    const updateVibeAgent = vi.fn().mockResolvedValue({ ok: true });
    const api = makeApi(vi.fn().mockResolvedValue(listResult(initial)), getVibeAgent, undefined, undefined, updateVibeAgent);
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('description')).toBeTruthy());
    await waitForModelCatalogReady();
    fireEvent.click(screen.getByRole('combobox'));
    fireEvent.change(screen.getByPlaceholderText('Search...'), { target: { value: 'reasoning-model' } });
    fireEvent.click(screen.getByText('Use "reasoning-model"'));

    // A model switch is not an effort edit: only the field the user changed goes.
    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledWith('agent-a', { model: 'reasoning-model' }));
    // A model that has an effort keeps the field, still showing the current one.
    expect(screen.getByText('agents.detail.effort')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'chat.picker.effortOptions.medium', exact: true }).className).toContain('bg-mint-soft');
  });

  it('preserves a declared Off while editing another Agent field, and allows selecting medium', async () => {
    modelCatalog = {
      models: [],
      reasoningOptions: {
        'with-off': [{ value: 'none', label: 'Off' }, { value: 'medium', label: 'Medium' }],
      },
    };
    const initial = { ...brief('agent-a', 'description'), model: 'with-off', reasoning_effort: 'none' };
    const updateVibeAgent = vi.fn().mockResolvedValue({ ok: true });
    const getVibeAgent = vi.fn().mockResolvedValue(fullAgent(initial, 'initial prompt'));
    renderPage(makeApi(
      vi.fn().mockResolvedValue(listResult(initial)), getVibeAgent, undefined, undefined, updateVibeAgent,
    ), { canManageAgents: true });

    const description = await findShown('description');
    await waitForModelCatalogReady();
    expect(screen.getByRole('button', { name: 'chat.picker.effortOptions.none' }).className).toContain('bg-mint-soft');
    expect(screen.getByRole('button', { name: 'chat.picker.effortOptions.medium', exact: true }).className).not.toContain('bg-mint-soft');
    expect(updateVibeAgent).not.toHaveBeenCalled();
    fireEvent.change(description, { target: { value: 'updated description' } });
    fireEvent.blur(description);
    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledWith('agent-a', { description: 'updated description' }));
    expect(updateVibeAgent).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole('button', { name: 'chat.picker.effortOptions.medium', exact: true }));
    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledWith('agent-a', { reasoning_effort: 'medium' }));
  });

  it.each(['model', 'effort'] as const)('restores the authoritative value after a failed %s mutation', async (field) => {
    const initial = {
      ...brief('agent-a', 'description'),
      model: 'old-model',
      reasoning_effort: 'medium' as const,
    };
    const update = deferred<ReturnType<typeof fullAgent>>();
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(initial, 'initial prompt'))
      .mockResolvedValueOnce(fullAgent(initial, 'authoritative prompt'));
    const updateVibeAgent = vi.fn().mockReturnValue(update.promise);
    const api = makeApi(vi.fn().mockResolvedValue(listResult(initial)), getVibeAgent, undefined, undefined, updateVibeAgent);
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('description')).toBeTruthy());
    await waitForModelCatalogReady();
    if (field === 'model') {
      fireEvent.click(screen.getByRole('combobox'));
      fireEvent.change(screen.getByPlaceholderText('Search...'), { target: { value: 'new-model' } });
      fireEvent.click(screen.getByText('Use "new-model"'));
      await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledWith('agent-a', { model: 'new-model' }));
    } else {
      fireEvent.click(screen.getByRole('button', { name: 'chat.picker.effortOptions.high', exact: true }));
      await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledWith('agent-a', { reasoning_effort: 'high' }));
    }

    act(() => update.reject({ message: `${field} failed` }));
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));
    if (field === 'model') {
      await waitFor(() => expect(screen.getByRole('combobox', { hidden: true }).textContent).toContain('old-model'));
    } else {
      await waitFor(() => expect(screen.getByRole('button', { name: 'chat.picker.effortOptions.medium', exact: true }).className).toContain('bg-mint-soft'));
    }
    expect(screen.queryByText(`${field} failed`)).toBeTruthy();
  });

  it.each([
    { label: 'underlying message', failure: { message: 'authoritative drain failed' }, expected: 'authoritative drain failed' },
    { label: 'message-less fallback', failure: {}, expected: 'errorBoundary.title' },
  ])('surfaces the $label from a current mutation drain', async ({ failure, expected }) => {
    const agent = brief('agent-a', 'before');
    const drain = deferred<ReturnType<typeof fullAgent>>();
    const updateVibeAgent = vi.fn().mockResolvedValue({ ok: true });
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(agent, 'prompt'))
      .mockReturnValueOnce(drain.promise);
    const api = makeApi(vi.fn().mockResolvedValue(listResult(agent)), getVibeAgent, undefined, undefined, updateVibeAgent);
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('before')).toBeTruthy());
    fireEvent.change(shown('before'), { target: { value: 'submitted' } });
    fireEvent.blur(shown('submitted'));
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));
    act(() => drain.reject(failure));
    await waitFor(() => expect(screen.getByText(expected)).toBeTruthy());
    expect(screen.queryByText('Agent reconciliation failed')).toBeNull();
  });

  it.each([
    { label: 'transport rejection', update: 'reject' as const, message: 'enabled transport failed' },
    { label: 'HTTP ok false', update: 'okfalse' as const, message: 'enabled server rejected' },
    { label: 'authoritative drain failure', update: 'drain' as const, message: 'enabled drain failed' },
  ])('consumes enabled background failures ($label)', async ({ update, message }) => {
    const agent = brief('agent-a', 'description');
    const getVibeAgent = vi.fn().mockResolvedValueOnce(fullAgent(agent, 'prompt'));
    const updateVibeAgent = vi.fn();
    if (update === 'reject') {
      updateVibeAgent.mockRejectedValueOnce({ message });
      getVibeAgent.mockResolvedValue(fullAgent(agent, 'prompt'));
    } else if (update === 'okfalse') {
      updateVibeAgent.mockResolvedValueOnce({ ok: false, message });
      getVibeAgent.mockResolvedValue(fullAgent(agent, 'prompt'));
    } else {
      updateVibeAgent.mockResolvedValueOnce({ ok: true });
      getVibeAgent.mockRejectedValueOnce({ message });
      getVibeAgent.mockResolvedValue(fullAgent(agent, 'prompt'));
    }
    const api = makeApi(vi.fn().mockResolvedValue(listResult(agent)), getVibeAgent, undefined, undefined, updateVibeAgent);
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('description')).toBeTruthy());
    const toggle = screen.getByRole('switch', { name: 'agents.detail.enabled' });
    fireEvent.click(toggle);
    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledWith('agent-a', { enabled: false }));
    await waitFor(() => expect(screen.getByText(message)).toBeTruthy());
    expect(toggle.getAttribute('aria-checked')).toBe('true');
  });

  it('preserves a newer model edit when an older mutation drain settles', async () => {
    const initial = { ...brief('agent-a', 'description'), model: 'old-model', reasoning_effort: 'medium' as const };
    const firstPatch = deferred<ReturnType<typeof fullAgent>>();
    const secondPatch = deferred<ReturnType<typeof fullAgent>>();
    const firstDrain = deferred<ReturnType<typeof fullAgent>>();
    const secondDrain = deferred<ReturnType<typeof fullAgent>>();
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(initial, 'initial prompt'))
      .mockReturnValueOnce(firstDrain.promise)
      .mockReturnValueOnce(secondDrain.promise);
    const updateVibeAgent = vi.fn()
      .mockReturnValueOnce(firstPatch.promise)
      .mockReturnValueOnce(secondPatch.promise);
    const api = makeApi(vi.fn().mockResolvedValue(listResult(initial)), getVibeAgent, undefined, undefined, updateVibeAgent);
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('description')).toBeTruthy());
    const chooseModel = (value: string) => {
      fireEvent.click(screen.getByRole('combobox'));
      fireEvent.change(screen.getByPlaceholderText('Search...'), { target: { value } });
      fireEvent.click(screen.getByText(`Use "${value}"`));
    };
    chooseModel('model-one');
    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledWith('agent-a', { model: 'model-one' }));
    act(() => firstPatch.resolve(fullAgent({ ...initial, model: 'model-one' }, 'first acknowledgement')));
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));
    chooseModel('model-two');
    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledWith('agent-a', { model: 'model-two' }));
    act(() => firstDrain.resolve(fullAgent({ ...initial, model: 'model-one' }, 'first drain')));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByRole('combobox', { hidden: true }).textContent).toContain('model-two');

    act(() => secondPatch.reject({ message: 'second failed' }));
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(3));
    act(() => secondDrain.resolve(fullAgent(initial, 'final authoritative')));
    await waitFor(() => expect(screen.getByRole('combobox', { hidden: true }).textContent).toContain('old-model'));
  });

  it('reseeds an untouched open prompt editor but preserves an edited modal draft', async () => {
    const initial = brief('agent-a', 'description');
    const changed = { ...initial, description: 'description', model: 'new-model' };
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(initial, 'old prompt'))
      .mockResolvedValueOnce(fullAgent(changed, 'new prompt'))
      .mockResolvedValueOnce(fullAgent({ ...changed, description: 'description 2' }, 'latest prompt'))
      .mockResolvedValueOnce(fullAgent({ ...changed, description: 'description 3' }, 'reconciled prompt'));
    const api = makeApi(vi.fn().mockResolvedValue(listResult(initial)), getVibeAgent);
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('description')).toBeTruthy());
    fireEvent.click(screen.getByRole('button', { name: 'agents.detail.systemPromptExpand' }));
    await waitFor(() => expect(screen.getAllByDisplayValue('old prompt').length).toBeGreaterThan(0));
    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(shown('new prompt')).toBeTruthy());
    fireEvent.click(screen.getByRole('button', { name: 'common.save' }));
    fireEvent.click(screen.getByRole('button', { name: 'agents.detail.systemPromptExpand' }));
    await waitFor(() => expect(shown('new prompt')).toBeTruthy());

    const modalPrompt = screen.getAllByPlaceholderText('agents.create.systemPromptPlaceholder').at(-1)!;
    fireEvent.change(modalPrompt, { target: { value: 'edited modal draft' } });
    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(shown('edited modal draft')).toBeTruthy());
  });

  it('orders onboarding reads around a mutation and ignores stale results', async () => {
    const agent = brief('agent-a', 'agent description');
    const initial = deferred<ReturnType<typeof onboardingResult>>();
    const reconnect = deferred<ReturnType<typeof onboardingResult>>();
    const gapAfterMutation = deferred<ReturnType<typeof onboardingResult>>();
    const settlement = deferred<ReturnType<typeof onboardingResult>>();
    const onboardingResult = (notOnboarded: number, privateCount: number) => ({
      ok: true,
      available: true,
      organization_id: 'org-1',
      agents: [],
      counts: { total: 1, system: 0, custom: 1, not_onboarded: notOnboarded, private: privateCount, published: 0, conflicts: 0 },
    });
    const getVibeAgentOnboarding = vi.fn()
      .mockReturnValueOnce(initial.promise)
      .mockReturnValueOnce(reconnect.promise)
      .mockReturnValueOnce(gapAfterMutation.promise)
      .mockReturnValueOnce(settlement.promise);
    const post = deferred<ReturnType<typeof onboardingResult>>();
    const api = makeApi(
      vi.fn().mockResolvedValue(listResult(agent)),
      vi.fn().mockResolvedValue({ ok: false }),
      getVibeAgentOnboarding,
      vi.fn().mockReturnValue(post.promise),
    );
    renderPage(api, { canManageAgents: true });
    await waitFor(() => expect(handlers).not.toBeNull());

    act(() => handlers?.onConnected?.());
    act(() => reconnect.resolve(onboardingResult(1, 0)));
    await waitFor(() => expect(screen.getByText('agents.onboarding.privateCount:{"count":0}')).toBeTruthy());
    act(() => initial.resolve(onboardingResult(1, 1)));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText('agents.onboarding.privateCount:{"count":0}')).toBeTruthy();

    fireEvent.click(screen.getByText('agents.onboarding.onboardPrivate'));
    await waitFor(() => expect(api.onboardVibeAgents).toHaveBeenCalledTimes(1));
    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(getVibeAgentOnboarding).toHaveBeenCalledTimes(3));
    act(() => gapAfterMutation.resolve(onboardingResult(0, 3)));
    await waitFor(() => expect(screen.getByText('agents.onboarding.privateCount:{"count":3}')).toBeTruthy());
    act(() => post.resolve(onboardingResult(0, 99)));
    act(() => settlement.resolve(onboardingResult(1, 2)));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    await waitFor(() => expect(screen.getByText('agents.onboarding.notOnboardedCount:{"count":1}')).toBeTruthy());
    expect(screen.getByText('agents.onboarding.privateCount:{"count":2}')).toBeTruthy();
    expect(getVibeAgentOnboarding).toHaveBeenCalledTimes(4);
  });

  it('keeps a newer reconnect onboarding snapshot over a settled mutation read', async () => {
    const agent = brief('agent-a', 'agent description');
    const settlement = deferred<{ available: boolean; counts: Record<string, number> }>();
    const reconnect = deferred<{ available: boolean; counts: Record<string, number> }>();
    const result = (privateCount: number) => ({
      ok: true,
      available: true,
      organization_id: 'org-1',
      agents: [],
      counts: { total: 1, system: 0, custom: 1, not_onboarded: 1, private: privateCount, published: 0, conflicts: 0 },
    });
    const getVibeAgentOnboarding = vi.fn()
      .mockResolvedValueOnce(result(0))
      .mockReturnValueOnce(settlement.promise)
      .mockReturnValueOnce(reconnect.promise);
    const post = vi.fn().mockResolvedValue(result(99));
    const api = makeApi(vi.fn().mockResolvedValue(listResult(agent)), vi.fn().mockResolvedValue({ ok: false }), getVibeAgentOnboarding, post);
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(screen.getByText('agents.onboarding.privateCount:{"count":0}')).toBeTruthy());
    fireEvent.click(screen.getByText('agents.onboarding.onboardPrivate'));
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(getVibeAgentOnboarding).toHaveBeenCalledTimes(3));
    act(() => settlement.resolve(result(1)));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText('agents.onboarding.privateCount:{"count":0}')).toBeTruthy();
    act(() => reconnect.resolve(result(2)));
    await waitFor(() => expect(screen.getByText('agents.onboarding.privateCount:{"count":2}')).toBeTruthy());
    expect(screen.queryByText('agents.onboarding.privateCount:{"count":99}')).toBeNull();
  });

  it('keeps onboarding submission locked until its settlement inventory publishes', async () => {
    const agent = brief('agent-a', 'agent description');
    const settlement = deferred<ReturnType<typeof onboardingResult>>();
    const onboardingResult = (notOnboarded: number) => ({
      ok: true,
      available: true,
      organization_id: 'org-1',
      agents: [],
      counts: { total: 1, system: 0, custom: 1, not_onboarded: notOnboarded, private: 0, published: 0, conflicts: 0 },
    });
    const getVibeAgentOnboarding = vi.fn()
      .mockResolvedValueOnce(onboardingResult(1))
      .mockReturnValueOnce(settlement.promise);
    const onboardVibeAgents = vi.fn().mockResolvedValue({ ok: true, created: 1 });
    const api = makeApi(vi.fn().mockResolvedValue(listResult(agent)), vi.fn().mockResolvedValue(fullAgent(agent, 'prompt')), getVibeAgentOnboarding, onboardVibeAgents);
    renderPage(api, { canManageAgents: true });

    const button = await screen.findByRole('button', { name: 'agents.onboarding.onboardPrivate' });
    fireEvent.click(button);
    await waitFor(() => expect(onboardVibeAgents).toHaveBeenCalledTimes(1));
    expect((button as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(button);
    expect(onboardVibeAgents).toHaveBeenCalledTimes(1);

    act(() => settlement.resolve(onboardingResult(0)));
    await waitFor(() => expect((screen.getByRole('button', { name: 'agents.onboarding.onboarded' }) as HTMLButtonElement).disabled).toBe(true));
  });

  it('does not re-enable stale onboarding inventory after settlement failure', async () => {
    const agent = brief('agent-a', 'agent description');
    const settlement = deferred<ReturnType<typeof onboardingResult>>();
    const onboardingResult = (notOnboarded: number) => ({
      ok: true,
      available: true,
      organization_id: 'org-1',
      agents: [],
      counts: { total: 1, system: 0, custom: 1, not_onboarded: notOnboarded, private: 0, published: 0, conflicts: 0 },
    });
    const getVibeAgentOnboarding = vi.fn()
      .mockResolvedValueOnce(onboardingResult(1))
      .mockReturnValueOnce(settlement.promise);
    const onboardVibeAgents = vi.fn().mockResolvedValue({ ok: true, created: 1 });
    const api = makeApi(vi.fn().mockResolvedValue(listResult(agent)), vi.fn().mockResolvedValue(fullAgent(agent, 'prompt')), getVibeAgentOnboarding, onboardVibeAgents);
    renderPage(api, { canManageAgents: true });

    const button = await screen.findByRole('button', { name: 'agents.onboarding.onboardPrivate' });
    fireEvent.click(button);
    await waitFor(() => expect(onboardVibeAgents).toHaveBeenCalledTimes(1));
    act(() => settlement.reject(new Error('inventory unavailable')));
    await waitFor(() => expect(screen.queryByRole('button', { name: 'agents.onboarding.onboardPrivate' })).toBeNull());
    expect(onboardVibeAgents).toHaveBeenCalledTimes(1);
  });

  it('does not drain a non-selected mutation and retires it before returning to that agent', async () => {
    const agentA = { ...brief('agent-a', 'A'), model: 'a-model' };
    const agentB = brief('agent-b', 'B');
    const pendingB = deferred<ReturnType<typeof fullAgent>>();
    const finalA = fullAgent({ ...agentA, description: 'A after return' }, 'A after return');
    const patch = deferred<ReturnType<typeof fullAgent>>();
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(agentA, 'A initial'))
      .mockReturnValueOnce(pendingB.promise)
      .mockResolvedValueOnce(finalA);
    const listVibeAgents = vi.fn().mockResolvedValue(listResult([agentA, agentB]));
    const updateVibeAgent = vi.fn().mockReturnValue(patch.promise);
    const api = makeApi(listVibeAgents, getVibeAgent, undefined, undefined, updateVibeAgent);
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('A')).toBeTruthy());
    fireEvent.change(shown('A'), { target: { value: 'A local' } });
    fireEvent.blur(shown('A local'));
    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledTimes(1));

    fireEvent.click(screen.getByText('agent-b').closest('button')!);
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));
    act(() => patch.resolve(fullAgent({ ...agentA, description: 'A local' }, 'A ack')));
    await waitFor(() => expect(listVibeAgents).toHaveBeenCalledTimes(2));
    expect(getVibeAgent).toHaveBeenCalledTimes(2);

    act(() => pendingB.resolve(fullAgent(agentB, 'B selected')));
    await waitFor(() => expect(shown('B')).toBeTruthy());
    const rowA = screen.getAllByText('agent-a').find((node) => node.closest('button'))?.closest('button');
    expect(rowA).not.toBeNull();
    fireEvent.click(rowA!);
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(3));
    await waitFor(() => expect(shown('A after return')).toBeTruthy());
    expect(getVibeAgent).toHaveBeenNthCalledWith(3, 'agent-a', {
      cache: false,
      expectedCodes: ['agent_not_found', 'agent_access_forbidden'],
    });
  });

  it.each([
    { label: 'thrown failure', reject: true },
    { label: 'HTTP ok false', reject: false },
  ])('keeps a non-selected mutation $label visible after Definitions refresh', async ({ reject }) => {
    const agentA = brief('agent-a', 'A');
    const agentB = brief('agent-b', 'B');
    const pendingB = deferred<ReturnType<typeof fullAgent>>();
    const patch = deferred<unknown>();
    const finalA = fullAgent({ ...agentA, description: 'A after failed return' }, 'A after failed return');
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(agentA, 'A initial'))
      .mockReturnValueOnce(pendingB.promise)
      .mockResolvedValueOnce(finalA);
    const updateVibeAgent = vi.fn().mockReturnValue(patch.promise);
    const api = makeApi(
      vi.fn().mockResolvedValue(listResult([agentA, agentB])),
      getVibeAgent,
      undefined,
      undefined,
      updateVibeAgent,
    );
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('A')).toBeTruthy());
    fireEvent.change(shown('A'), { target: { value: 'A local' } });
    fireEvent.blur(shown('A local'));
    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByText('agent-b').closest('button')!);
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));

    if (reject) {
      act(() => patch.reject({ message: 'A mutation failed' }));
    } else {
      act(() => patch.resolve({ ok: false, message: 'A mutation failed' }));
    }
    await waitFor(() => expect(screen.getByText('A mutation failed')).toBeTruthy());
    act(() => pendingB.resolve(fullAgent(agentB, 'B selected')));
    await waitFor(() => expect(shown('B')).toBeTruthy());
    expect(screen.getByText('A mutation failed')).toBeTruthy();
    fireEvent.click(screen.getByText('agent-a').closest('button')!);
    await waitFor(() => expect(shown('A after failed return')).toBeTruthy());
    expect(getVibeAgent).toHaveBeenNthCalledWith(3, 'agent-a', {
      cache: false,
      expectedCodes: ['agent_not_found', 'agent_access_forbidden'],
    });
  });

  it.each([
    { label: 'thrown failure', reject: true },
    { label: 'HTTP ok false', reject: false },
  ])('drains a settled mutation after selection rollback for $label', async ({ reject }) => {
    const agentA = { ...brief('agent-a', 'A'), model: 'a-model' };
    const agentB = brief('agent-b', 'B');
    const pendingB = deferred<ReturnType<typeof fullAgent>>();
    const patch = deferred<unknown>();
    const rollbackA = deferred<ReturnType<typeof fullAgent>>();
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(agentA, 'A initial'))
      .mockReturnValueOnce(pendingB.promise)
      .mockReturnValueOnce(rollbackA.promise);
    const updateVibeAgent = vi.fn().mockReturnValue(patch.promise);
    const api = makeApi(
      vi.fn().mockResolvedValue(listResult([agentA, agentB])),
      getVibeAgent,
      undefined,
      undefined,
      updateVibeAgent,
    );
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('A')).toBeTruthy());
    fireEvent.change(shown('A'), { target: { value: 'A local' } });
    fireEvent.blur(shown('A local'));
    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByText('agent-b').closest('button')!);
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));

    if (reject) act(() => patch.reject({ message: 'A mutation failed' }));
    else act(() => patch.resolve({ ok: false, message: 'A mutation failed' }));
    await waitFor(() => expect(screen.getByText('A mutation failed')).toBeTruthy());
    expect(getVibeAgent).toHaveBeenCalledTimes(2);

    act(() => pendingB.reject({ code: 'agent_backend_unavailable', message: 'B unavailable' }));
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(3));
    expect(getVibeAgent).toHaveBeenNthCalledWith(3, 'agent-a', {
      cache: false,
      expectedCodes: ['agent_not_found', 'agent_access_forbidden'],
    });
    act(() => rollbackA.resolve(fullAgent({ ...agentA, description: 'A after patch' }, 'A reconciled')));
    await waitFor(() => expect(shown('A after patch')).toBeTruthy());
    fireEvent.click(screen.getByText('agents.detail.systemPrompt').closest('button')!);
    expect(shown('A reconciled')).toBeTruthy();
    expect(screen.getByText('A mutation failed')).toBeTruthy();
  });

  it.each([
    { label: 'rejected', reject: true, code: 'agent_not_found' },
    { label: 'ok-false', reject: false, code: 'agent_access_forbidden' },
  ])('drains accepted-A debt after pending B disappears on the same edge ($label)', async ({ reject, code }) => {
    const agentA = { ...brief('agent-a', 'A before'), model: 'a-model' };
    const agentB = brief('agent-b', 'B');
    const pendingB = deferred<ReturnType<typeof fullAgent>>();
    const patch = deferred<unknown>();
    const catchupB = deferred<ReturnType<typeof fullAgent>>();
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(agentA, 'A initial'))
      .mockReturnValueOnce(pendingB.promise)
      .mockReturnValueOnce(catchupB.promise)
      .mockResolvedValueOnce(fullAgent({ ...agentA, description: 'A after debt' }, 'A reconciled'));
    const updateVibeAgent = vi.fn().mockReturnValue(patch.promise);
    const api = makeApi(
      vi.fn().mockResolvedValue(listResult([agentA, agentB])),
      getVibeAgent,
      undefined,
      undefined,
      updateVibeAgent,
    );
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('A before')).toBeTruthy());
    fireEvent.change(shown('A before'), { target: { value: 'A local' } });
    fireEvent.blur(shown('A local'));
    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByText('agent-b').closest('button')!);
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));

    act(() => patch.resolve({ ok: true }));
    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(3));
    if (reject) act(() => catchupB.reject({ code, message: 'B disappeared' }));
    else act(() => catchupB.resolve({ ok: false, code, message: 'B disappeared' } as never));

    await waitFor(() => expect(shown('A after debt')).toBeTruthy());
    expect(getVibeAgent).toHaveBeenNthCalledWith(4, 'agent-a', {
      cache: false,
      expectedCodes: ['agent_not_found', 'agent_access_forbidden'],
    });
    expect(screen.queryByText('agent-b')).toBeNull();
  });

  it.each([
    { label: 'HTTP ok false', rejected: false, result: { ok: false, message: 'delete rejected' } },
    { label: 'transport rejection', rejected: true, result: { code: 'delete_failed', message: 'delete failed' } },
  ])('keeps an in-flight selection read valid after DELETE $label', async ({ rejected, result }) => {
    const agent = brief('agent-a', 'A');
    const reconnect = deferred<ReturnType<typeof fullAgent>>();
    const removeVibeAgent = rejected ? vi.fn().mockRejectedValue(result) : vi.fn().mockResolvedValue(result);
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(agent, 'initial'))
      .mockReturnValueOnce(reconnect.promise);
    const api = makeApi(vi.fn().mockResolvedValue(listResult(agent)), getVibeAgent, undefined, undefined, undefined, removeVibeAgent);
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('A')).toBeTruthy());
    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));
    fireEvent.click(screen.getByRole('button', { name: 'common.delete' }));
    await waitFor(() => expect(removeVibeAgent).toHaveBeenCalledWith('agent-a'));
    act(() => reconnect.resolve(fullAgent({ ...agent, description: 'A remains' }, 'fresh A')));
    await waitFor(() => expect(shown('A remains')).toBeTruthy());
    expect(screen.getByText(result.message)).toBeTruthy();
    expect(getVibeAgent).toHaveBeenCalledTimes(2);
  });

  it('does not restore or auto-select a deleted A when a pending B selection fails', async () => {
    const agentA = brief('agent-a', 'A');
    const agentB = brief('agent-b', 'B');
    const pendingB = deferred<ReturnType<typeof fullAgent>>();
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(agentA, 'A initial'))
      .mockReturnValueOnce(pendingB.promise)
      .mockResolvedValue(fullAgent(agentB, 'B retry'));
    const removeVibeAgent = vi.fn().mockResolvedValue({ ok: true });
    const api = makeApi(
      vi.fn().mockResolvedValue(listResult([agentA, agentB])),
      getVibeAgent,
      undefined,
      undefined,
      undefined,
      removeVibeAgent,
    );
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('A')).toBeTruthy());
    fireEvent.click(screen.getByText('agent-b').closest('button')!);
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));
    fireEvent.click(screen.getByRole('button', { name: 'common.delete' }));
    await waitFor(() => expect(removeVibeAgent).toHaveBeenCalledWith('agent-a'));
    act(() => pendingB.reject({ code: 'agent_backend_unavailable', message: 'B unavailable' }));
    await waitFor(() => expect(queryShown('A initial')).toBeNull());
    expect(getVibeAgent.mock.calls.slice(2).some(([name]) => name === 'agent-a')).toBe(false);
  });

  it.each(['agent_not_found', 'agent_access_forbidden'] as const)(
    'retires an expected disappearance without recursively refreshing Definitions (%s)',
    async (code) => {
      const agentA = brief('agent-a', 'A');
      const getVibeAgent = vi.fn()
        .mockResolvedValueOnce(fullAgent(agentA, 'A initial'))
        .mockRejectedValueOnce({ code, message: 'gone' });
      const listVibeAgents = vi.fn().mockResolvedValue(listResult(agentA));
      const api = makeApi(listVibeAgents, getVibeAgent);
      renderPage(api);

      await waitFor(() => expect(shown('A')).toBeTruthy());
      act(() => handlers?.onConnected?.());
      await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });
      // Detail retirement schedules one bounded Definitions follow-up so a
      // replacement identity can be discovered; it must not recurse further.
      expect(listVibeAgents).toHaveBeenCalledTimes(3);
      expect(queryShown('A')).toBeNull();
      expect(screen.queryByText('agent-a')).toBeNull();
      expect(showToast).not.toHaveBeenCalled();
    },
  );

  it.each([
    { label: 'thrown failure', reject: true },
    { label: 'HTTP ok false', reject: false },
  ])('keeps a current mutation $label visible through its drain and Definitions refresh', async ({ reject }) => {
    const agentA = brief('agent-a', 'A');
    const drain = deferred<ReturnType<typeof fullAgent>>();
    const patch = deferred<unknown>();
    const getVibeAgent = vi.fn().mockResolvedValueOnce(fullAgent(agentA, 'A initial')).mockReturnValueOnce(drain.promise);
    const updateVibeAgent = vi.fn().mockReturnValue(patch.promise);
    const api = makeApi(vi.fn().mockResolvedValue(listResult(agentA)), getVibeAgent, undefined, undefined, updateVibeAgent);
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('A')).toBeTruthy());
    fireEvent.change(shown('A'), { target: { value: 'A local' } });
    fireEvent.blur(shown('A local'));
    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledTimes(1));
    if (reject) {
      act(() => patch.reject({ message: 'A mutation failed' }));
    } else {
      act(() => patch.resolve({ ok: false, message: 'A mutation failed' }));
    }
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));
    act(() => drain.resolve(fullAgent({ ...agentA, description: 'A server' }, 'A server prompt')));
    await waitFor(() => expect(screen.getByText('A mutation failed')).toBeTruthy());
    expect(screen.getByText('A mutation failed')).toBeTruthy();
  });

  it.each([
    {
      label: 'an ok-false response',
      response: { ok: false, message: 'server detail rejected' },
      expected: 'server detail rejected',
    },
    {
      label: 'a mismatched response',
      response: fullAgent(brief('agent-b', 'B'), 'wrong identity'),
      expected: 'errorBoundary.title',
    },
  ])('rolls back a selected load for $label with a localized fallback', async ({ response, expected }) => {
    const agentA = brief('agent-a', 'A');
    const getVibeAgent = vi.fn().mockResolvedValueOnce(fullAgent(agentA, 'A initial')).mockResolvedValueOnce(response);
    const api = makeApi(vi.fn().mockResolvedValue(listResult(agentA)), getVibeAgent);
    renderPage(api);

    await waitFor(() => expect(shown('A')).toBeTruthy());
    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(screen.getByText(expected)).toBeTruthy());
    expect(shown('A')).toBeTruthy();
  });

  it('silences expected selected disappearance but surfaces unexpected current failures', async () => {
    const agent = brief('agent-a', 'agent description');
    const expectedApi = makeApi(
      vi.fn().mockResolvedValue(listResult(agent)),
      vi.fn()
        .mockResolvedValueOnce(fullAgent(agent, 'prompt'))
        .mockRejectedValueOnce({ code: 'agent_not_found', message: 'gone' }),
    );
    renderPage(expectedApi);
    await waitFor(() => expect(shown('agent description')).toBeTruthy());
    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(queryShown('agent description')).toBeNull());
    expect(showToast).not.toHaveBeenCalled();

    cleanup();
    handlers = null;
    const unexpectedApi = makeApi(
      vi.fn().mockResolvedValue(listResult(agent)),
      vi.fn()
        .mockResolvedValueOnce(fullAgent(agent, 'prompt'))
        .mockRejectedValueOnce({ code: 'agent_backend_unavailable', message: 'backend unavailable' }),
    );
    renderPage(unexpectedApi);
    await waitFor(() => expect(shown('agent description')).toBeTruthy());
    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(screen.getByText('backend unavailable')).toBeTruthy());
  });

  it('reconciles organization onboarding inventory only from the gap owner', async () => {
    const agent = brief('agent-a', 'agent');
    const onboarding = (notOnboarded: number) => ({
      ok: true,
      available: true,
      organization_id: 'org-1',
      agents: [],
      counts: { total: 1, system: 0, custom: 1, not_onboarded: notOnboarded, private: 1 - notOnboarded, published: 0, conflicts: 0 },
    });
    const getVibeAgentOnboarding = vi.fn()
      .mockResolvedValueOnce(onboarding(1))
      .mockResolvedValueOnce(onboarding(0));
    const api = makeApi(vi.fn().mockResolvedValue(listResult(agent)), vi.fn().mockResolvedValue({ ok: false }), getVibeAgentOnboarding);
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(screen.getByText('agents.onboarding.notOnboardedCount:{"count":1}')).toBeTruthy());
    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(screen.getByText('agents.onboarding.notOnboardedCount:{"count":0}')).toBeTruthy());

    expect(getVibeAgentOnboarding).toHaveBeenCalledTimes(2);
    act(() => {
      handlers?.onEventBridgeStatus?.({ connected: false });
      handlers?.onEventBridgeStatus?.({ connected: true });
    });
    await act(async () => {
      await Promise.resolve();
    });
    expect(getVibeAgentOnboarding).toHaveBeenCalledTimes(2);
  });

  it.each(['agent_not_found', 'agent_access_forbidden'] as const)(
    'restores accepted A when pending B disappears (%s)',
    async (code) => {
      const agentA = brief('agent-a', 'A');
      const agentB = brief('agent-b', 'B');
      const pendingB = deferred<ReturnType<typeof fullAgent>>();
      const getVibeAgent = vi.fn()
        .mockResolvedValueOnce(fullAgent(agentA, 'A initial'))
        .mockReturnValueOnce(pendingB.promise)
        .mockResolvedValueOnce(fullAgent({ ...agentA, description: 'A after gap' }, 'A refreshed'))
        .mockResolvedValueOnce(fullAgent({ ...agentA, description: 'A after mutation' }, 'A mutation drain'));
      const updateVibeAgent = vi.fn().mockResolvedValue(fullAgent(agentA, 'ack'));
      const api = makeApi(
        vi.fn().mockResolvedValue(listResult([agentA, agentB])),
        getVibeAgent,
        undefined,
        undefined,
        updateVibeAgent,
      );
      renderPage(api, { canManageAgents: true });

      await waitFor(() => expect(shown('A')).toBeTruthy());
      fireEvent.click(screen.getByText('agent-b').closest('button')!);
      await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));
      act(() => pendingB.reject({ code, message: 'B disappeared' }));
      await waitFor(() => expect(shown('A')).toBeTruthy());

      act(() => handlers?.onConnected?.());
      await waitFor(() => expect(shown('A after gap')).toBeTruthy());
      expect(getVibeAgent).toHaveBeenNthCalledWith(3, 'agent-a', {
        cache: false,
        expectedCodes: ['agent_not_found', 'agent_access_forbidden'],
      });
      expect(getVibeAgent.mock.calls.slice(2).some(([name]) => name === 'agent-b')).toBe(false);

      fireEvent.change(shown('A after gap'), { target: { value: 'A local' } });
      fireEvent.blur(shown('A local'));
      await waitFor(() => expect(shown('A after mutation')).toBeTruthy());
      expect(getVibeAgent).toHaveBeenNthCalledWith(4, 'agent-a', {
        cache: false,
        expectedCodes: ['agent_not_found', 'agent_access_forbidden'],
      });
    },
  );

  it('migrates a stable-id rename and keeps the reconciled name clean', async () => {
    const oldAgent = brief('agent-old', 'description');
    const renamedAgent = { ...oldAgent, name: 'agent-new', display_name: 'agent-new' };
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(oldAgent, 'prompt'))
      .mockResolvedValueOnce(fullAgent(renamedAgent, 'prompt'));
    const updateVibeAgent = vi.fn().mockResolvedValue(fullAgent(renamedAgent, 'prompt'));
    const listVibeAgents = vi.fn()
      .mockResolvedValueOnce(listResult(oldAgent))
      .mockResolvedValue(listResult(renamedAgent));
    const api = makeApi(listVibeAgents, getVibeAgent, undefined, undefined, updateVibeAgent);
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('agent-old')).toBeTruthy());
    const nameInput = shown('agent-old');
    fireEvent.change(nameInput, { target: { value: 'agent-new' } });
    fireEvent.blur(shown('agent-new'));
    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledWith('agent-old', { name: 'agent-new' }));
    await waitFor(() => expect(shown('agent-new')).toBeTruthy());
    expect(getVibeAgent).toHaveBeenNthCalledWith(2, 'agent-new', {
      cache: false,
      expectedCodes: ['agent_not_found', 'agent_access_forbidden'],
    });

    fireEvent.blur(shown('agent-new'));
    expect(updateVibeAgent).toHaveBeenCalledTimes(1);

    updateVibeAgent.mockRejectedValueOnce({ message: 'rename failed' });
    fireEvent.change(shown('agent-new'), { target: { value: 'agent-lost' } });
    fireEvent.blur(shown('agent-lost'));
    await waitFor(() => expect(shown('agent-new')).toBeTruthy());
  });

  it.each(['agent_not_found', 'agent_access_forbidden'] as const)(
    'localizes rename retirement errors without manufacturing English (%s)',
    async (code) => {
      const oldAgent = brief('agent-old', 'description');
      const renamedAgent = { ...oldAgent, name: 'agent-new', display_name: 'agent-new' };
      const getVibeAgent = vi.fn()
        .mockResolvedValueOnce(fullAgent(oldAgent, 'prompt'))
        .mockRejectedValueOnce({ code });
      const updateVibeAgent = vi.fn().mockResolvedValue({ ok: true });
      const listVibeAgents = vi.fn()
        .mockResolvedValueOnce(listResult(oldAgent))
        .mockResolvedValue(listResult(renamedAgent));
      const api = makeApi(listVibeAgents, getVibeAgent, undefined, undefined, updateVibeAgent);
      renderPage(api, { canManageAgents: true });

      await waitFor(() => expect(shown('agent-old')).toBeTruthy());
      fireEvent.change(shown('agent-old'), { target: { value: 'agent-new' } });
      fireEvent.blur(shown('agent-new'));
      await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledWith('agent-old', { name: 'agent-new' }));
      await waitFor(() => expect(screen.getByText('errorBoundary.title')).toBeTruthy());
      expect(screen.queryByText('Agent is no longer available')).toBeNull();
    },
  );

  it('lets a newer new-name read satisfy a superseded rename drain', async () => {
    const oldAgent = brief('agent-old', 'description');
    const renamedAgent = { ...oldAgent, name: 'agent-new', display_name: 'agent-new' };
    const oldDrain = deferred<ReturnType<typeof fullAgent>>();
    const newRead = deferred<ReturnType<typeof fullAgent>>();
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(oldAgent, 'prompt'))
      .mockReturnValueOnce(oldDrain.promise)
      .mockReturnValueOnce(newRead.promise);
    const updateVibeAgent = vi.fn().mockResolvedValue({ ok: true });
    const api = makeApi(
      vi.fn()
        .mockResolvedValueOnce(listResult(oldAgent))
        .mockResolvedValue(listResult(renamedAgent)),
      getVibeAgent,
      undefined,
      undefined,
      updateVibeAgent,
    );
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('agent-old')).toBeTruthy());
    fireEvent.change(shown('agent-old'), { target: { value: 'agent-new' } });
    fireEvent.blur(shown('agent-new'));
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));

    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(3));
    act(() => newRead.resolve(fullAgent(renamedAgent, 'prompt')));
    await waitFor(() => expect(shown('agent-new')).toBeTruthy());
    act(() => oldDrain.resolve(fullAgent(renamedAgent, 'stale rename drain')));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    fireEvent.blur(shown('agent-new'));
    expect(updateVibeAgent).toHaveBeenCalledTimes(1);
  });

  it('cancels modal-only prompt edits without dirtying the shared field', async () => {
    const agent = brief('agent-a', 'description');
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(agent, 'server prompt'))
      .mockResolvedValueOnce(fullAgent(agent, 'new server prompt'))
      .mockResolvedValueOnce(fullAgent(agent, 'latest server prompt'));
    const updateVibeAgent = vi.fn();
    const api = makeApi(vi.fn().mockResolvedValue(listResult(agent)), getVibeAgent, undefined, undefined, updateVibeAgent);
    renderPage(api, { canManageAgents: true });

    await waitFor(() => expect(shown('description')).toBeTruthy());
    fireEvent.click(screen.getByRole('button', { name: 'agents.detail.systemPromptExpand' }));
    const modal = screen.getByRole('dialog');
    fireEvent.change(screen.getByPlaceholderText('agents.create.systemPromptPlaceholder'), {
      target: { value: 'canceled modal text' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'common.cancel' }));
    expect(updateVibeAgent).not.toHaveBeenCalled();

    act(() => handlers?.onConnected?.());
    fireEvent.click(screen.getByRole('button', { name: 'agents.detail.systemPromptExpand' }));
    await waitFor(() => expect(shown('new server prompt')).toBeTruthy());
    fireEvent.change(screen.getByPlaceholderText('agents.create.systemPromptPlaceholder'), {
      target: { value: 'x-canceled modal text' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'common.close' }));
    expect(updateVibeAgent).not.toHaveBeenCalled();

    act(() => handlers?.onConnected?.());
    fireEvent.click(screen.getByRole('button', { name: 'agents.detail.systemPromptExpand' }));
    await waitFor(() => expect(shown('latest server prompt')).toBeTruthy());
    expect(modal).not.toBeNull();
  });

  it.each([
    { label: 'rejected expected disappearance', reject: true },
    { label: 'ok-false expected disappearance', reject: false },
  ])('continues the same catch-up edge to accepted A after B $label', async ({ reject }) => {
    const agentA = brief('agent-a', 'A before gap');
    const agentB = brief('agent-b', 'B');
    const preGapB = deferred<ReturnType<typeof fullAgent>>();
    const catchupA = fullAgent({ ...agentA, description: 'A changed during gap' }, 'A changed prompt');
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(agentA, 'A initial'))
      .mockReturnValueOnce(preGapB.promise)
      .mockImplementationOnce(() =>
        reject
          ? Promise.reject({ code: 'agent_not_found', message: 'B disappeared' })
          : Promise.resolve({ ok: false, code: 'agent_not_found', message: 'B disappeared' }),
      )
      .mockResolvedValueOnce(catchupA);
    const api = makeApi(vi.fn().mockResolvedValue(listResult([agentA, agentB])), getVibeAgent);
    renderPage(api);

    await waitFor(() => expect(shown('A before gap')).toBeTruthy());
    fireEvent.click(screen.getByText('agent-b').closest('button')!);
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));

    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(shown('A changed during gap')).toBeTruthy());
    expect(getVibeAgent).toHaveBeenNthCalledWith(3, 'agent-b', {
      cache: false,
      expectedCodes: ['agent_not_found', 'agent_access_forbidden'],
    });
    expect(getVibeAgent).toHaveBeenNthCalledWith(4, 'agent-a', {
      cache: false,
      expectedCodes: ['agent_not_found', 'agent_access_forbidden'],
    });

    act(() => preGapB.resolve(fullAgent(agentB, 'stale B')));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(shown('A changed during gap')).toBeTruthy();
    expect(getVibeAgent.mock.calls.slice(3).some(([name]) => name === 'agent-b')).toBe(false);
  });

  it('does not retry a failed resumed A until the next reconnect edge', async () => {
    const agentA = brief('agent-a', 'A before gap');
    const agentB = brief('agent-b', 'B');
    const preGapB = deferred<ReturnType<typeof fullAgent>>();
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(agentA, 'A initial'))
      .mockReturnValueOnce(preGapB.promise)
      .mockRejectedValueOnce({ code: 'agent_not_found', message: 'B disappeared' })
      .mockRejectedValueOnce({ code: 'agent_backend_unavailable', message: 'A unavailable' })
      .mockResolvedValueOnce(fullAgent({ ...agentA, description: 'A after next gap' }, 'A recovered'));
    const api = makeApi(vi.fn().mockResolvedValue(listResult([agentA, agentB])), getVibeAgent);
    renderPage(api);

    await waitFor(() => expect(shown('A before gap')).toBeTruthy());
    fireEvent.click(screen.getByText('agent-b').closest('button')!);
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));
    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(4));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(getVibeAgent).toHaveBeenCalledTimes(4);

    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(shown('A after next gap')).toBeTruthy());
    expect(getVibeAgent).toHaveBeenNthCalledWith(5, 'agent-a', {
      cache: false,
      expectedCodes: ['agent_not_found', 'agent_access_forbidden'],
    });
  });

  it('retains auto-selection after a transient detail failure until the next edge', async () => {
    const agent = brief('agent-a', 'A');
    const getVibeAgent = vi.fn()
      .mockRejectedValueOnce({ message: 'temporary detail failure' })
      .mockResolvedValueOnce(fullAgent({ ...agent, description: 'A recovered' }, 'prompt'));
    const api = makeApi(
      vi.fn().mockResolvedValue(listResult(agent)),
      getVibeAgent,
    );
    renderPage(api);

    await waitFor(() => expect(screen.getByText('temporary detail failure')).toBeTruthy());
    expect(getVibeAgent).toHaveBeenCalledTimes(1);
    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(shown('A recovered')).toBeTruthy());
    expect(getVibeAgent).toHaveBeenCalledTimes(2);
    expect(getVibeAgent).toHaveBeenNthCalledWith(2, 'agent-a', {
      cache: false,
      expectedCodes: ['agent_not_found', 'agent_access_forbidden'],
    });
  });

  it('does not resume A when a newer C intent wins during the B catch-up read', async () => {
    const agentA = brief('agent-a', 'A');
    const agentB = brief('agent-b', 'B');
    const agentC = brief('agent-c', 'C');
    const preGapB = deferred<ReturnType<typeof fullAgent>>();
    const catchupB = deferred<ReturnType<typeof fullAgent>>();
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(fullAgent(agentA, 'A initial'))
      .mockReturnValueOnce(preGapB.promise)
      .mockReturnValueOnce(catchupB.promise)
      .mockResolvedValueOnce(fullAgent(agentC, 'C current'));
    const api = makeApi(vi.fn().mockResolvedValue(listResult([agentA, agentB, agentC])), getVibeAgent);
    renderPage(api);

    await waitFor(() => expect(shown('A')).toBeTruthy());
    fireEvent.click(screen.getByText('agent-b').closest('button')!);
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(2));
    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(getVibeAgent).toHaveBeenCalledTimes(3));

    fireEvent.click(screen.getByText('agent-c').closest('button')!);
    await waitFor(() => expect(shown('C')).toBeTruthy());
    act(() => catchupB.reject({ code: 'agent_not_found', message: 'B disappeared' }));
    act(() => preGapB.resolve(fullAgent(agentB, 'stale B')));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(shown('C')).toBeTruthy();
    expect(getVibeAgent.mock.calls.slice(3).some(([name]) => name === 'agent-a')).toBe(false);
  });
});

// PERMISSIONS-020. Running an Agent is a use operation; editing its definition
// is management. These render the capabilities the server projects for each
// role and follow the click through to the API call it should reach.
describe('PERMISSIONS-020 AgentsPage Run authority is independent of definition management', () => {
  const roleTree = (role: InstanceRole, capabilities: InstanceCapabilities = capabilitiesFor(role)) => (
    <InstanceAuthorizationContext.Provider
      value={{
        remote: true,
        instanceKind: 'organization',
        instanceRole: role,
        capabilities,
      }}
    >
      <MemoryRouter initialEntries={['/agents']}>
        <AgentsPage />
      </MemoryRouter>
    </InstanceAuthorizationContext.Provider>
  );

  const renderAsRole = (api: FakeApi, role: InstanceRole, capabilities?: InstanceCapabilities) => {
    apiRef.current = api;
    return render(roleTree(role, capabilities));
  };

  const agentApi = (agent = brief('agent-a', 'A')) =>
    makeApi(vi.fn().mockResolvedValue(listResult(agent)), vi.fn().mockResolvedValue(fullAgent(agent, 'prompt')));

  it('lets an editor launch a session from an Agent whose definition stays locked', async () => {
    const agent = brief('agent-a', 'A');
    const api = agentApi(agent);
    api.listProjects.mockResolvedValue({
      projects: [project('chat-ok', true), project('read-only', false)],
    });
    renderAsRole(api, 'member', USE_WITHOUT_MANAGE_CAPABILITIES);

    await waitFor(() => expect(screen.getByText('agents.detail.run')).toBeTruthy());
    // Management stays denied on the same render that offers Run.
    expect(screen.queryByText('agents.newAgent')).toBeNull();
    expect(screen.queryByText('common.delete')).toBeNull();
    expect(screen.getByText('agents.remoteReadOnly')).toBeTruthy();

    fireEvent.click(screen.getByText('agents.detail.run').closest('button')!);
    const dialog = await screen.findByRole('dialog');
    await waitFor(() => expect(within(dialog).getByRole('combobox')).toBeTruthy());

    // Only Projects whose own capabilities admit a chat are offered.
    const select = within(dialog).getByRole('combobox') as HTMLSelectElement;
    expect([...select.options].map((option) => option.value)).toEqual(['chat-ok']);

    fireEvent.click(within(dialog).getByText('agents.runDialog.open').closest('button')!);
    await waitFor(() =>
      expect(api.createSession).toHaveBeenCalledWith({
        project_id: 'chat-ok',
        agent_backend: 'codex',
        agent_name: 'agent-a',
        agent_id: 'id-agent-a',
        model: 'gpt-5',
        reasoning_effort: 'medium',
      }),
    );
    expect(api.updateVibeAgent).not.toHaveBeenCalled();
    expect(api.removeVibeAgent).not.toHaveBeenCalled();
  });

  it.each(['member', 'owner'] as const)('keeps Run reachable for %s', async (role) => {
    const api = agentApi();
    api.listProjects.mockResolvedValue({ projects: [project('chat-ok', true)] });
    renderAsRole(api, role);

    await waitFor(() => expect(screen.getByText('agents.detail.run')).toBeTruthy());
    // The management surface a role above editor keeps.
    expect(screen.getByText('agents.newAgent')).toBeTruthy();
    expect(screen.getByText('common.delete')).toBeTruthy();
  });

  it('offers no Run to a viewer, who may neither chat nor use Agents', async () => {
    const api = agentApi();
    renderAsRole(api, 'viewer');

    await waitFor(() => expect(api.getVibeAgent).toHaveBeenCalled());
    expect(screen.queryByText('agents.detail.run')).toBeNull();
    expect(screen.queryByText('agents.newAgent')).toBeNull();
    expect(api.listProjects).not.toHaveBeenCalled();
  });

  it('closes an open launcher when the Run authority is revoked mid-session', async () => {
    const api = agentApi();
    api.listProjects.mockResolvedValue({ projects: [project('chat-ok', true)] });
    apiRef.current = api;
    const view = render(roleTree('member', USE_WITHOUT_MANAGE_CAPABILITIES));

    await waitFor(() => expect(screen.getByText('agents.detail.run')).toBeTruthy());
    fireEvent.click(screen.getByText('agents.detail.run').closest('button')!);
    expect(await screen.findByRole('dialog')).toBeTruthy();

    view.rerender(roleTree('viewer'));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(api.createSession).not.toHaveBeenCalled();
  });

  it('cannot launch when no Project admits this editor', async () => {
    const api = agentApi();
    api.listProjects.mockResolvedValue({ projects: [project('read-only', false)] });
    renderAsRole(api, 'member', USE_WITHOUT_MANAGE_CAPABILITIES);

    await waitFor(() => expect(screen.getByText('agents.detail.run')).toBeTruthy());
    fireEvent.click(screen.getByText('agents.detail.run').closest('button')!);
    const dialog = await screen.findByRole('dialog');
    await waitFor(() => expect(within(dialog).getByText('agents.runDialog.noProject')).toBeTruthy());

    const open = within(dialog).getByText('agents.runDialog.open').closest('button') as HTMLButtonElement;
    expect(open.disabled).toBe(true);
    fireEvent.click(open);
    expect(api.createSession).not.toHaveBeenCalled();
  });
});

// Bots and Agents on one page (docs/plans/bots.md D1, D5; ui/design: agents/bots-redesign/*).
const bot = (handle: string, displayName: string, role: string, builtin = false): Bot => ({
  handle,
  display_name: displayName,
  avatar: null,
  role,
  agent_name: handle,
  session_id: `ses_${handle}`,
  builtin,
});

const botsState = (bots: Bot[], extra: Partial<BotsState> = {}): BotsState => ({
  enabled: true,
  canManage: true,
  bots,
  loaded: true,
  listed: true,
  mainBot: bots.find((each) => each.builtin) ?? null,
  limit: null,
  atLimit: false,
  statusBySession: {},
  botForSession: (sessionId) => bots.find((each) => each.session_id === sessionId),
  botForAgent: (name) => bots.find((each) => each.agent_name === name),
  botForHandle: (handle) => bots.find((each) => each.handle === handle),
  displayName: (each) => each.display_name || (each.builtin ? 'bots.mainDefaultName' : each.handle),
  afterWrite: vi.fn().mockResolvedValue(undefined),
  holdOrder: () => () => undefined,
  openProfile: vi.fn(),
  profileRequest: null,
  closeProfile: vi.fn(),
  ...extra,
});

describe('AgentsPage Bots and Agents', () => {
  afterEach(() => cleanup());

  const vibey = { ...brief('vibey', 'the built-in Agent'), backend: 'vibey', source: 'builtin' };
  const mainAgent = { ...brief('main', 'built-in main Bot line'), backend: 'vibey', source: 'builtin', bot: { handle: 'main', display_name: '', builtin: true } };
  const csoAgent = { ...brief('cso', 'audits dependencies'), backend: 'vibey', bot: { handle: 'cso', display_name: 'Security lead', builtin: false } };
  const helper = { ...brief('helper', 'looks things up'), backend: 'vibey' };
  const reviewer = { ...brief('reviewer', 'reviews diffs'), backend: 'claude' };
  const mainBot = bot('main', '', 'built-in main Bot line', true);
  const cso = bot('cso', 'Security lead', 'audits dependencies');

  const list = (agents: VibeAgentBrief[]) => ({ ok: true, agents, default_agent_name: 'vibey' });
  const agentsApi = (agents: VibeAgentBrief[]) =>
    makeApi(
      vi.fn().mockResolvedValue(list(agents)),
      vi.fn().mockImplementation((name: string) => {
        const found = agents.find((agent) => agent.name === name) ?? agents[0];
        const full = fullAgent(found, `${name} prompt`);
        return Promise.resolve({ ...full, default_agent_name: 'vibey', agent: { ...full.agent, metadata: found.source === 'builtin' ? { builtin_default: true } : {} } });
      }),
    );
  // A row or card in the list by the name it shows (the panel beside it aside).
  const listItem = (name: string) =>
    screen
      .queryAllByText(name, { exact: true })
      .map((node) => (node.closest('aside') ? null : node.closest('button')))
      .find(Boolean) ?? null;
  const agentRow = listItem;
  const panel = () => document.querySelector('aside') as HTMLElement;

  it('leads back to 智能, or to the card of the partner 运行中 was opened from, and has the global prompts on the templates alone', async () => {
    const back = () => document.querySelector<HTMLAnchorElement>('[data-page-back]')!;
    const opened = async (entry: string) => {
      cleanup();
      renderPage(agentsApi([vibey, csoAgent, reviewer]), { canManageAgents: true, bots: botsState([mainBot, cso]), entry });
      await waitFor(() => expect(back()).toBeTruthy());
      return [back().textContent, back().getAttribute('href'), Boolean(screen.queryByRole('button', { name: 'globalPrompts.button' }))];
    };
    expect(await opened('/agents?tab=definitions')).toEqual(['intelligence.title', '/agents', true]);
    expect(await opened('/agents?tab=running')).toEqual(['intelligence.title', '/agents', false]);
    expect(await opened('/agents?tab=running&from=cso')).toEqual(['Security lead', '/contacts/cso', false]);
    // A partner that is gone has no card to lead to.
    expect(await opened('/agents?tab=running&from=gone')).toEqual(['intelligence.title', '/agents', false]);
  });

  it('draws no partner although the roster has some, and lists a Bot\'s Agent only once it is no longer a Bot', async () => {
    const api = agentsApi([vibey, mainAgent, csoAgent, reviewer]);
    const view = renderPage(api, { canManageAgents: true, bots: botsState([mainBot, cso]) });

    await waitFor(() => expect(agentRow('reviewer')).toBeTruthy());
    expect(agentRow('vibey')).toBeTruthy();
    // Neither Bot's card nor its Agent is drawn on the templates page.
    expect(screen.queryByText('bots.sectionLabel')).toBeNull();
    expect(screen.queryByText('Security lead')).toBeNull();
    expect(agentRow('main')).toBeNull();
    expect(agentRow('cso')).toBeNull();
    expect(screen.getByText('agents.subtitle:{"count":2}')).toBeTruthy();

    // The live list has dropped the Bot before the Agent rows are read again.
    view.rerender(
      <BotsContext.Provider value={botsState([mainBot])}>
        <InstanceAuthorizationContext.Provider
          value={{ remote: false, instanceKind: null, instanceRole: 'owner', capabilities: { ...OWNER_INSTANCE_CAPABILITIES, can_manage_agents: true } }}
        >
          <MemoryRouter initialEntries={['/agents']}>
            <AgentsPage />
          </MemoryRouter>
        </InstanceAuthorizationContext.Provider>
      </BotsContext.Provider>,
    );
    await waitFor(() => expect(agentRow('cso')).toBeTruthy());
    expect(screen.queryByText('Security lead')).toBeNull();
  });

  it('has no Bots section for a reader without Bots, and never lists a Bot\'s Agent', async () => {
    renderPage(agentsApi([vibey, mainAgent, csoAgent, reviewer]), { canManageAgents: true });

    await waitFor(() => expect(agentRow('reviewer')).toBeTruthy());
    expect(screen.queryByText('bots.sectionLabel')).toBeNull();
    expect(agentRow('main')).toBeNull();
    expect(agentRow('cso')).toBeNull();
    expect(screen.getByText('agents.subtitle:{"count":2}')).toBeTruthy();
  });

  it('opens a Bot as itself: its conversation and removal, and none of the Agent controls', async () => {
    const api = agentsApi([vibey, mainAgent, csoAgent]);
    const bots = botsState([mainBot, cso]);
    renderPage(api, {
      canManageAgents: true,
      bots,
      element: <PartnerAgentDetail agentName="cso" onClose={vi.fn()} />,
    });

    await waitFor(() => expect(within(panel()).getByText('bots.agents.openConversation')).toBeTruthy());
    expect(within(panel()).getByText('audits dependencies')).toBeTruthy();
    expect(within(panel()).getByText('bots.handle:{"handle":"cso"}')).toBeTruthy();
    for (const absent of ['agents.detail.run', 'agents.detail.setDefault', 'bots.agents.setAsBot', 'common.delete']) {
      expect(within(panel()).queryByText(absent)).toBeNull();
    }
    expect(within(panel()).queryByRole('switch')).toBeNull();
    // Its Agent's name is not shown as a name to edit.
    expect(within(panel()).queryByDisplayValue('cso')).toBeNull();

    // Removing asks first and says what stays; only the confirmation removes it.
    fireEvent.click(within(panel()).getByText('bots.menu.remove').closest('button')!);
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('bots.removeConfirm.title:{"name":"Security lead"}')).toBeTruthy();
    expect(within(dialog).getByText('bots.removeConfirm.body')).toBeTruthy();
    expect(api.removeBot).not.toHaveBeenCalled();
    const confirm = within(dialog).getByRole<HTMLButtonElement>('button', { name: 'bots.menu.remove' });
    await waitFor(() => expect(confirm.disabled).toBe(false));
    fireEvent.click(confirm);
    await waitFor(() => expect(api.removeBot).toHaveBeenCalledWith('cso'));
    expect(bots.afterWrite).toHaveBeenCalled();
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  });

  it('gives the main Bot no footer: it is never removed, and its handle is never typed', async () => {
    renderPage(agentsApi([vibey, mainAgent]), {
      canManageAgents: true,
      bots: botsState([mainBot]),
      element: <PartnerAgentDetail agentName="main" onClose={vi.fn()} />,
    });

    await waitFor(() => expect(within(panel()).getByText('bots.agents.openConversation')).toBeTruthy());
    // The built-in description is English; the main Bot reads in the reader's language.
    expect(within(panel()).getByText('bots.mainRole')).toBeTruthy();
    expect(within(panel()).queryByText('bots.menu.remove')).toBeNull();
    expect(within(panel()).queryByText('bots.handle:{"handle":"main"}')).toBeNull();
  });

  it('draws only the Agent actions that apply: the default has none to offer, an eligible Vibey Agent can become a Bot', async () => {
    const bots = botsState([mainBot]);
    renderPage(agentsApi([vibey, mainAgent, helper]), { canManageAgents: true, bots });

    // The default, built-in Vibey: a tag, and no switch, default, Bot, or delete action.
    await waitFor(() => expect(within(panel()).getByText('common.default')).toBeTruthy());
    expect(within(panel()).queryByRole('switch')).toBeNull();
    for (const absent of ['agents.detail.setDefault', 'bots.agents.setAsBot', 'common.delete']) {
      expect(within(panel()).queryByText(absent)).toBeNull();
    }
    expect(within(panel()).getByText('agents.detail.run')).toBeTruthy();

    fireEvent.click(agentRow('helper')!);
    await waitFor(() => expect(within(panel()).getByDisplayValue('helper')).toBeTruthy());
    expect(within(panel()).getByRole('switch', { name: 'agents.detail.enabled' })).toBeTruthy();
    expect(within(panel()).getByText('agents.detail.setDefault')).toBeTruthy();
    expect(within(panel()).getByText('common.delete')).toBeTruthy();
    fireEvent.click(within(panel()).getByText('bots.agents.setAsBot').closest('button')!);
    expect(bots.openProfile).toHaveBeenCalledWith({ kind: 'create', tab: 'agent', agentName: 'helper' });
  });

  // docs/plans/bots.md D12; ui/design: agents/bots-redesign/phone-agent-at-limit. Once every place is
  // taken, Set as Bot stays in place on the template panel, disabled, with the reason and the count.
  it('keeps Set as Bot in place once every place is taken, disabled and saying why', async () => {
    const bots = botsState([mainBot, cso], { limit: { count: 8, max: 8 }, atLimit: true });
    renderPage(agentsApi([vibey, mainAgent, csoAgent, helper]), { canManageAgents: true, bots });
    await waitFor(() => expect(agentRow('helper')).toBeTruthy());

    // The main Bot is in the list but not in the count, so the reason names it, beside the count.
    const reason = 'bots.limit.reached:{"max":8,"main":"bots.mainDefaultName"}';
    const places = 'bots.limit.places:{"taken":8,"max":8}';

    fireEvent.click(agentRow('helper')!);
    await waitFor(() => expect(within(panel()).getByDisplayValue('helper')).toBeTruthy());
    const setAsBot = within(panel()).getByText('bots.agents.setAsBot').closest('button')!;
    expect(setAsBot.disabled).toBe(true);
    const note = within(panel()).getByText(reason);
    expect(within(note).getByText(places)).toBeTruthy();
    expect(setAsBot.getAttribute('aria-describedby')).toBe(note.id);
    fireEvent.click(setAsBot);
    expect(bots.openProfile).not.toHaveBeenCalled();
  });

  it('hides counts and empty state on initial failure, keeps rows on transient refresh error, and clears them on 403 refusal', async () => {
    const api = agentsApi([vibey, helper]);
    api.listVibeAgents
      .mockRejectedValueOnce(Object.assign(new Error('raw backend stack'), { status: 500 }))
      .mockResolvedValueOnce({ ok: true, agents: [vibey, helper], default_agent_name: 'vibey' })
      .mockRejectedValueOnce(Object.assign(new Error('transient timeout'), { status: 503 }))
      .mockRejectedValueOnce(Object.assign(new Error('forbidden'), { status: 403 }));
    api.getRunningAgents
      .mockRejectedValueOnce(Object.assign(new Error('unreachable'), { status: 500 }))
      .mockResolvedValueOnce({ ok: true, counts: { total: 3 } })
      .mockRejectedValueOnce(Object.assign(new Error('forbidden'), { status: 403 }));

    renderPage(api, { canManageAgents: true, bots: botsState([]) });

    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toContain('waits.loadErrorInitial');
    expect(alert.textContent).not.toContain('raw backend stack');
    expect(screen.queryByText('agents.empty')).toBeNull();
    expect(screen.queryByText(/agents\.subtitle/)).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'common.retry' }));
    await waitFor(() => expect(agentRow('helper')).toBeTruthy());
    expect(screen.getByText('agents.subtitle:{"count":2}')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'common.refresh' }));
    await waitFor(() => expect(screen.getByRole('alert').textContent).toContain('waits.loadError'));
    expect(agentRow('helper')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'common.refresh' }));
    await waitFor(() => expect(screen.getByRole('alert').textContent).toContain('waits.loadErrorInitial'));
    expect(agentRow('helper')).toBeNull();
    expect(screen.queryByText(/agents\.subtitle/)).toBeNull();
  });
});
