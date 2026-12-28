/* @vitest-environment jsdom */

import { useState } from 'react';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter } from 'react-router-dom';

import { BotsContext, type BotsState } from '../../context/BotsContext';
import { InstanceAuthorizationContext } from '../../context/InstanceAuthorizationContext';
import type { SessionSpeed, VibeAgentBrief, VibeAgentFull, WorkbenchEventHandlers } from '../../context/ApiContext';
import type { Bot } from '../../lib/bots';
import { rememberFastModels } from '../../lib/modelLabelMemory';
import { RouteSurfaceActiveContext } from '../../lib/routeSurfaceActivity';
import { OWNER_INSTANCE_CAPABILITIES, type InstanceCapabilities, type InstanceRole } from '../../lib/sessionInfo';
import { capabilitiesFor } from '../../lib/testing/instanceRoleCapabilities';
import { AgentsPage, PartnerAgentDetail } from './AgentsPage';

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
};

const apiRef = vi.hoisted(() => ({ current: null as FakeApi | null }));
const showToast = vi.hoisted(() => vi.fn());
let handlers: WorkbenchEventHandlers | null = null;

vi.stubGlobal('ResizeObserver', class {
  observe() {}
  unobserve() {}
  disconnect() {}
});
Element.prototype.scrollIntoView = vi.fn();

vi.mock('../../context/ApiContext', async () => {
  const actual = await vi.importActual<typeof import('../../context/ApiContext')>('../../context/ApiContext');
  return { ...actual, useApi: () => apiRef.current };
});

vi.mock('../../context/ToastContext', () => ({ useToast: () => ({ showToast }) }));
vi.mock('./CapabilityTabs', () => ({ CapabilityTabs: () => null }));
vi.mock('../settings/models/modelsApi', () => ({
  modelsApi: { listAgents: vi.fn().mockResolvedValue([]) },
}));

type FakeModelCatalog = {
  models: string[];
  reasoningOptions?: Record<string, { value: string; label: string }[]>;
  fastModels?: string[];
  fastUnconfirmed?: string[];
  hubUnread?: true;
};

const defaultCatalog: FakeModelCatalog = {
  models: ['claude-opus-5-5', 'gpt-6-astra', 'claude-sonnet-5-6'],
  reasoningOptions: {
    'claude-opus-5-5': [
      { value: 'low', label: 'low' },
      { value: 'medium', label: 'medium' },
      { value: 'high', label: 'high' },
    ],
    'gpt-6-astra': [
      { value: 'low', label: 'low' },
      { value: 'medium', label: 'medium' },
      { value: 'high', label: 'high' },
    ],
    'claude-sonnet-5-6': [
      { value: 'low', label: 'low' },
      { value: 'high', label: 'high' },
    ],
  },
  fastModels: ['claude-opus-5-5'],
  fastUnconfirmed: ['claude-sonnet-5-6'],
};

let activeCatalog: FakeModelCatalog = defaultCatalog;
let deferCatalog = false;
let catalogDelivered = 0;
const pendingCatalogResolvers: Array<() => void> = [];

vi.mock('../../lib/backendModels', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../lib/backendModels')>()),
  loadBackendModelsWithRefresh: (_api: unknown, _backend: string, onLoaded: (payload: FakeModelCatalog) => void) => {
    const payload = activeCatalog;
    let cancelled = false;
    const deliver = () => {
      if (cancelled) return;
      catalogDelivered += 1;
      onLoaded(payload);
    };
    if (deferCatalog) pendingCatalogResolvers.push(deliver);
    else deliver();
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

const botRow = (
  name: string,
  overrides: Partial<VibeAgentBrief> = {},
): VibeAgentBrief => ({
  id: `id-${name}`,
  name,
  display_name: name,
  description: 'Partner role',
  backend: 'vibey',
  model: 'claude-opus-5-5',
  reasoning_effort: 'medium',
  speed: null,
  enabled: true,
  archived: false,
  archived_at: null,
  source: name === 'main' ? 'builtin' : 'custom',
  updated_at: '2026-12-24T00:00:00Z',
  bot: { handle: name, display_name: name === 'main' ? '' : 'Security lead', builtin: name === 'main' },
  ...overrides,
});

const full = (agent: VibeAgentBrief): { ok: true; agent: VibeAgentFull; default_agent_name: string } => ({
  ok: true,
  agent: { ...agent, system_prompt: '', metadata: {}, created_at: '2026-12-24T00:00:00Z' },
  default_agent_name: 'vibey',
});

const makeBot = (handle: string, builtin = false): Bot => ({
  handle,
  display_name: builtin ? '' : 'Security lead',
  avatar: null,
  role: 'Partner role',
  agent_name: handle,
  session_id: `ses_${handle}`,
  builtin,
  hide_details: false,
});

const makeBotsState = (bots: Bot[], canManage = true): BotsState => ({
  enabled: true,
  canManage,
  bots,
  loaded: true,
  listed: true,
  limit: null,
  atLimit: false,
  mainBotUnavailable: null,
  mainBot: bots.find((b) => b.builtin) ?? null,
  statusBySession: {},
  profileRequest: null,
  openProfile: vi.fn(),
  closeProfile: vi.fn(),
  refresh: vi.fn(),
  afterWrite: vi.fn(),
  botForHandle: (h) => bots.find((b) => b.handle === h),
  botForAgent: (name) => bots.find((b) => b.agent_name === name),
  botForSession: (sid) => bots.find((b) => b.session_id === sid),
  displayName: (b) => b.display_name || 'Vibey',
  holdOrder: () => () => {},
});

const makeApi = (
  agentsRef: { current: VibeAgentBrief[] },
  overrides: Partial<FakeApi> = {},
): FakeApi => ({
  listVibeAgents: vi.fn().mockImplementation(async () => ({
    ok: true,
    agents: agentsRef.current,
    default_agent_name: 'vibey',
  })),
  getVibeAgent: vi.fn().mockImplementation(async (name: string) => {
    const found = agentsRef.current.find((a) => a.name === name) ?? agentsRef.current[0];
    return full(found);
  }),
  getVibeAgentOnboarding: vi.fn().mockResolvedValue({ ok: true, available: false }),
  onboardVibeAgents: vi.fn().mockResolvedValue({ ok: true }),
  updateVibeAgent: vi.fn().mockImplementation(async (name: string, patch: Partial<VibeAgentBrief>) => {
    agentsRef.current = agentsRef.current.map((a) => (a.name === name ? { ...a, ...patch } : a));
    const updated = agentsRef.current.find((a) => a.name === name)!;
    return full(updated);
  }),
  removeVibeAgent: vi.fn().mockResolvedValue({ ok: true }),
  getRunningAgents: vi.fn().mockResolvedValue({ ok: true, agents: [], counts: { total: 0 } }),
  listProjects: vi.fn().mockResolvedValue({ ok: true, projects: [] }),
  createSession: vi.fn().mockResolvedValue({ ok: true }),
  connectWorkbenchEvents: vi.fn().mockImplementation((next: WorkbenchEventHandlers) => {
    handlers = next;
    return () => {
      if (handlers === next) handlers = null;
    };
  }),
  readModelHubAgentCatalogForModelPicker: vi.fn().mockResolvedValue(null),
  removeBot: vi.fn().mockResolvedValue(undefined),
  ...overrides,
});

const renderAgents = (
  api: FakeApi,
  {
    bots,
    role = 'owner',
    capabilities = OWNER_INSTANCE_CAPABILITIES,
    initialEntry = '/agents?agent=cso',
    page = <PartnerAgentDetail agentName="cso" onClose={vi.fn()} />,
  }: {
    page?: React.ReactNode;
    bots: BotsState;
    role?: InstanceRole;
    capabilities?: InstanceCapabilities;
    initialEntry?: string;
  },
) => {
  apiRef.current = api;
  return render(
    <RouteSurfaceActiveContext.Provider value={true}>
      <BotsContext.Provider value={bots}>
        <InstanceAuthorizationContext.Provider value={{ remote: false, instanceKind: null, instanceRole: role, capabilities }}>
          <MemoryRouter initialEntries={[initialEntry]}>
            {page}
          </MemoryRouter>
        </InstanceAuthorizationContext.Provider>
      </BotsContext.Provider>
    </RouteSurfaceActiveContext.Provider>,
  );
};

const panel = () => document.querySelector('aside') as HTMLElement;

// AgentDetailPanel loads its backend model catalog in a passive useEffect; wait
// for that effect and its commit before interacting with catalog-backed controls.
const waitForCatalogReady = () => waitFor(() => {
  expect(catalogDelivered).toBeGreaterThan(0);
  const effortField = panel().querySelector('[data-effort-field]');
  if (effortField) {
    const buttons = within(effortField as HTMLElement).queryAllByRole('button') as HTMLButtonElement[];
    expect(buttons.every((button) => !button.disabled)).toBe(true);
  }
});

const chooseModelInPanel = async (modelId: string) => {
  fireEvent.click(within(panel()).getByRole('combobox'));
  fireEvent.change(screen.getByPlaceholderText('Search...'), { target: { value: modelId } });
  const option = await screen.findByText(modelId);
  fireEvent.click(option);
};

beforeEach(() => {
  handlers = null;
  activeCatalog = defaultCatalog;
  deferCatalog = false;
  catalogDelivered = 0;
  pendingCatalogResolvers.length = 0;
  rememberFastModels('vibey', { offered: ['claude-opus-5-5'], unconfirmed: ['claude-sonnet-5-6'] });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('ONE MODEL PER PARTNER on PartnerAgentDetail', () => {
  it('shows the Speed row with chat.picker.speed only for partners, disabled until catalog answers, never for ordinary Agents', async () => {
    deferCatalog = true;
    const plain: VibeAgentBrief = {
      ...botRow('vibey', { bot: null, speed: undefined }),
      description: 'Ordinary Agent',
    };
    const cso = botRow('cso');
    const agentsRef = { current: [plain, cso] };
    const api = makeApi(agentsRef);
    const partnerView = renderAgents(api, { bots: makeBotsState([makeBot('cso')]), initialEntry: '/agents?agent=cso' });

    await waitFor(() => expect(within(panel()).getByText('chat.picker.speed')).toBeTruthy());
    // Wait for AgentDetailPanel's passive useEffect to actually start the catalog read
    // before checking the pending state and delivering its answer.
    await waitFor(() => expect(pendingCatalogResolvers.length).toBeGreaterThan(0));
    const speedField = panel().querySelector('[data-speed-field]') as HTMLElement;
    expect(within(speedField).getAllByText('chat.picker.fastDescription').length).toBeGreaterThanOrEqual(1);
    const speedBtn = within(speedField).getByRole('button', { name: 'chat.picker.fast' }) as HTMLButtonElement;
    // Before catalog answers (!effortsAnswered), Fast stays disabled.
    expect(speedBtn.disabled).toBe(true);

    // A read that begins from here on is answered at once, not held for good.
    deferCatalog = false;
    const resolvers = pendingCatalogResolvers.splice(0);
    expect(resolvers.length).toBeGreaterThan(0);
    act(() => {
      for (const deliver of resolvers) deliver();
    });
    await waitFor(() => expect(speedBtn.disabled).toBe(false));
    expect(speedBtn.getAttribute('aria-pressed')).toBe('false');
    partnerView.unmount();

    // Ordinary Agent on Agent templates: no Speed row.
    renderAgents(api, {
      bots: makeBotsState([makeBot('cso')]),
      initialEntry: '/agents?tab=definitions&agent=vibey',
      page: <AgentsPage />,
    });
    await waitFor(() => expect(panel()).toBeTruthy());
    await waitFor(() => expect(within(panel()).getByDisplayValue('Ordinary Agent')).toBeTruthy());
    expect(within(panel()).queryByText('chat.picker.speed')).toBeNull();
    expect(within(panel()).queryByRole('button', { name: 'chat.picker.fast' })).toBeNull();
  });

  it('chat -> settings: updates model, effort-only, and speed-only on an open partner via bots.changed', async () => {
    const cso = botRow('cso', { model: 'claude-opus-5-5', reasoning_effort: 'medium', speed: null });
    const agentsRef = { current: [cso] };
    const api = makeApi(agentsRef);
    renderAgents(api, { bots: makeBotsState([makeBot('cso')]), initialEntry: '/agents?agent=cso' });

    await waitFor(() => expect(within(panel()).getByRole('combobox').textContent).toContain('claude-opus-5-5'));
    expect(within(panel()).getByRole('button', { name: 'chat.picker.fast' }).getAttribute('aria-pressed')).toBe('false');

    // Speed-only change from chat
    agentsRef.current = [{ ...agentsRef.current[0], speed: 'fast' }];
    act(() => handlers?.onBotsChanged?.({ handle: 'cso' }));
    await waitFor(() =>
      expect(within(panel()).getByRole('button', { name: 'chat.picker.fast' }).getAttribute('aria-pressed')).toBe('true'),
    );

    // Effort-only change from chat
    agentsRef.current = [{ ...agentsRef.current[0], reasoning_effort: 'high' }];
    act(() => handlers?.onBotsChanged?.({ handle: 'cso' }));
    await waitFor(() =>
      expect(within(panel()).getByRole('button', { name: 'chat.picker.effortOptions.high' }).className).toContain('bg-mint-soft'),
    );

    // Model change from chat (model without fast tier disables Fast and shows fastUnavailable)
    agentsRef.current = [{ ...agentsRef.current[0], model: 'gpt-6-astra' }];
    act(() => handlers?.onBotsChanged?.({ handle: 'cso' }));
    await waitFor(() => expect(within(panel()).getByRole('combobox').textContent).toContain('gpt-6-astra'));
    expect((within(panel()).getByRole('button', { name: 'chat.picker.fast' }) as HTMLButtonElement).disabled).toBe(true);
    expect(within(panel()).getAllByText('chat.picker.fastUnavailable').length).toBeGreaterThanOrEqual(1);
  });

  it('settings -> server: changing speed sends PATCH, takes the PATCH answer without failing on a broken follow-up read, and never snaps back', async () => {
    const cso = botRow('cso', { model: 'claude-opus-5-5', reasoning_effort: 'medium', speed: null });
    const agentsRef = { current: [cso] };
    const getVibeAgent = vi.fn()
      .mockResolvedValueOnce(full(cso))
      .mockRejectedValue(new Error('follow-up read failed'));
    const api = makeApi(agentsRef, { getVibeAgent });
    renderAgents(api, { bots: makeBotsState([makeBot('cso')]), initialEntry: '/agents?agent=cso' });

    const fastBtn = await waitFor(() => {
      const btn = within(panel()).getByRole('button', { name: 'chat.picker.fast' }) as HTMLButtonElement;
      expect(btn.disabled).toBe(false);
      return btn;
    });

    const observedPressed: Array<string | null> = [];
    const observer = new MutationObserver(() => {
      observedPressed.push(fastBtn.getAttribute('aria-pressed'));
    });
    observer.observe(fastBtn, { attributes: true, attributeFilter: ['aria-pressed'] });

    fireEvent.click(fastBtn);
    await waitFor(() => expect(api.updateVibeAgent).toHaveBeenCalledWith('cso', { speed: 'fast' }));
    await new Promise((resolve) => setTimeout(resolve, 0));
    observer.disconnect();

    expect(fastBtn.getAttribute('aria-pressed')).toBe('true');
    expect(observedPressed).not.toContain('false');
    expect(screen.queryByText('follow-up read failed')).toBeNull();
  });

  it('serializes partner settings PATCHes so when the first PATCH is held back, the second choice goes out after it and wins', async () => {
    const cso = botRow('cso', { model: 'claude-opus-5-5', reasoning_effort: 'medium', speed: null });
    const agentsRef = { current: [cso] };
    let resolveFirst!: (value: { ok: true; agent: VibeAgentFull; default_agent_name: string }) => void;
    const updateVibeAgent = vi.fn()
      .mockImplementationOnce((_name: string, patch: Partial<VibeAgentBrief>) => new Promise((resolve) => {
        resolveFirst = (val) => {
          agentsRef.current = [{ ...agentsRef.current[0], ...patch }];
          resolve(val);
        };
      }))
      .mockImplementationOnce(async (_name: string, patch: Partial<VibeAgentBrief>) => {
        agentsRef.current = [{ ...agentsRef.current[0], ...patch }];
        return full(agentsRef.current[0]);
      });
    const api = makeApi(agentsRef, { updateVibeAgent });
    renderAgents(api, { bots: makeBotsState([makeBot('cso')]), initialEntry: '/agents?agent=cso' });

    await waitFor(() => expect(within(panel()).getByRole('combobox').textContent).toContain('claude-opus-5-5'));
    await waitForCatalogReady();

    // Pick first model (PATCH held back), then pick second model while first is still in flight.
    await chooseModelInPanel('gpt-6-astra');
    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledTimes(1));
    await chooseModelInPanel('claude-sonnet-5-6');
    // Second PATCH must wait until first settles.
    expect(updateVibeAgent).toHaveBeenCalledTimes(1);

    await act(async () => {
      resolveFirst(full({ ...cso, model: 'gpt-6-astra' }));
    });
    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledTimes(2));
    expect(updateVibeAgent).toHaveBeenNthCalledWith(1, 'cso', { model: 'gpt-6-astra' });
    expect(updateVibeAgent).toHaveBeenNthCalledWith(2, 'cso', { model: 'claude-sonnet-5-6', reasoning_effort: 'low' });
    await waitFor(() => expect(within(panel()).getByRole('combobox').textContent).toContain('claude-sonnet-5-6'));
  });

  it('drops an effort chosen after a refused partner model PATCH instead of sending it', async () => {
    const cso = botRow('cso', { model: 'claude-opus-5-5', reasoning_effort: 'medium', speed: null });
    const agentsRef = { current: [cso] };
    let rejectFirst!: (reason: unknown) => void;
    const updateVibeAgent = vi.fn().mockImplementationOnce(() => new Promise((_resolve, reject) => {
      rejectFirst = reject;
    }));
    const api = makeApi(agentsRef, { updateVibeAgent });
    renderAgents(api, { bots: makeBotsState([makeBot('cso')]), initialEntry: '/agents?agent=cso' });

    await waitFor(() => expect(within(panel()).getByRole('combobox').textContent).toContain('claude-opus-5-5'));
    await waitForCatalogReady();

    await chooseModelInPanel('gpt-6-astra');
    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledTimes(1));
    // Choose effort while model PATCH is in flight.
    fireEvent.click(within(panel()).getByRole('button', { name: 'chat.picker.effortOptions.high' }));
    expect(updateVibeAgent).toHaveBeenCalledTimes(1);

    await act(async () => {
      rejectFirst({ message: 'model refused' });
    });
    await waitFor(() => expect(screen.getByText('model refused')).toBeTruthy());
    // Effort PATCH must never be sent after the model was refused, and both revert cleanly.
    expect(updateVibeAgent).toHaveBeenCalledTimes(1);
    await waitFor(() => {
      expect(within(panel()).getByRole('combobox').textContent).toContain('claude-opus-5-5');
      expect(within(panel()).getByRole('button', { name: 'chat.picker.effortOptions.medium' }).className).toContain('bg-mint-soft');
    });
  });

  it('still sends a queued partner edit after leaving PartnerAgentDetail while the first PATCH is in flight', async () => {
    const cso = botRow('cso', { model: 'claude-opus-5-5', reasoning_effort: 'medium', speed: null });
    const agentsRef = { current: [cso] };
    let resolveFirst!: (value: { ok: true; agent: VibeAgentFull; default_agent_name: string }) => void;
    const updateVibeAgent = vi.fn()
      .mockImplementationOnce((_name: string, patch: Partial<VibeAgentBrief>) => new Promise((resolve) => {
        resolveFirst = (val) => {
          agentsRef.current = [{ ...agentsRef.current[0], ...patch }];
          resolve(val);
        };
      }))
      .mockImplementationOnce(async (_name: string, patch: Partial<VibeAgentBrief>) => {
        agentsRef.current = [{ ...agentsRef.current[0], ...patch }];
        return full(agentsRef.current[0]);
      });
    const api = makeApi(agentsRef, { updateVibeAgent });
    const view = renderAgents(api, { bots: makeBotsState([makeBot('cso')]), initialEntry: '/agents?agent=cso' });

    await waitFor(() => expect(within(panel()).getByRole('combobox').textContent).toContain('claude-opus-5-5'));
    await waitForCatalogReady();
    await chooseModelInPanel('gpt-6-astra');
    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledTimes(1));
    fireEvent.click(within(panel()).getByRole('button', { name: 'chat.picker.effortOptions.high' }));
    expect(updateVibeAgent).toHaveBeenCalledTimes(1);

    // Navigate away (unmount PartnerAgentDetail) while the first PATCH is still in flight,
    // then return (mount a fresh PartnerAgentDetail) before it settles: the queued edit still
    // goes out and reconciles the newly mounted panel.
    view.unmount();
    const returned = renderAgents(api, { bots: makeBotsState([makeBot('cso')]), initialEntry: '/agents?agent=cso' });
    await waitFor(() => expect(within(panel()).getByRole('combobox').textContent).toContain('claude-opus-5-5'));
    act(() => handlers?.onBotsChanged?.({ handle: 'cso' }));

    await act(async () => {
      resolveFirst(full({ ...cso, model: 'gpt-6-astra' }));
    });
    await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledTimes(2));
    expect(updateVibeAgent).toHaveBeenNthCalledWith(2, 'cso', { reasoning_effort: 'high' });
    await waitFor(() => {
      expect(within(panel()).getByRole('combobox').textContent).toContain('gpt-6-astra');
      expect(within(panel()).getByRole('button', { name: 'chat.picker.effortOptions.high' }).className).toContain('bg-mint-soft');
    });
    returned.unmount();
  });

  it('does not overwrite an in-flight speed PATCH when an external bots.changed arrives mid-flight, then converges both', async () => {
    const cso = botRow('cso', { model: 'claude-opus-5-5', reasoning_effort: 'medium', speed: null });
    const agentsRef = { current: [cso] };
    let resolvePatch!: (value: { ok: true; agent: VibeAgentFull; default_agent_name: string }) => void;
    const api = makeApi(agentsRef, {
      updateVibeAgent: vi.fn().mockImplementation(
        (_name: string, patch: Partial<VibeAgentBrief>) =>
          new Promise((resolve) => {
            resolvePatch = (val) => {
              agentsRef.current = [{ ...agentsRef.current[0], ...patch }];
              resolve(val);
            };
          }),
      ),
    });
    renderAgents(api, { bots: makeBotsState([makeBot('cso')]), initialEntry: '/agents?agent=cso' });

    const fastBtn = await waitFor(() => {
      const btn = within(panel()).getByRole('button', { name: 'chat.picker.fast' }) as HTMLButtonElement;
      expect(btn.disabled).toBe(false);
      return btn;
    });
    fireEvent.click(fastBtn);
    expect(fastBtn.getAttribute('aria-pressed')).toBe('true');

    // Chat changes effort while our speed PATCH is still in flight; speed must stay 'true'.
    agentsRef.current = [{ ...agentsRef.current[0], reasoning_effort: 'low' }];
    act(() => handlers?.onBotsChanged?.({ handle: 'cso' }));
    await Promise.resolve();
    expect(fastBtn.getAttribute('aria-pressed')).toBe('true');

    // Once our PATCH settles, both our speed and the chat's effort converge (reconcileAfter reads the fresh row).
    await act(async () => {
      resolvePatch(full({ ...cso, speed: 'fast' }));
    });
    await waitFor(() => {
      expect(fastBtn.getAttribute('aria-pressed')).toBe('true');
      expect(within(panel()).getByRole('button', { name: 'chat.picker.effortOptions.low' }).className).toContain('bg-mint-soft');
    });
  });

  it('when Model Hub has not answered (null / hubUnread), omits fastUnavailable and lets an active Fast still turn off', async () => {
    activeCatalog = { models: ['custom-model'], reasoningOptions: {}, hubUnread: true };
    const cso = botRow('cso', { backend: 'hub-unknown-backend', model: 'custom-model', reasoning_effort: null, speed: 'fast' });
    const agentsRef = { current: [cso] };
    const api = makeApi(agentsRef);
    renderAgents(api, { bots: makeBotsState([makeBot('cso')]), initialEntry: '/agents?agent=cso' });

    const fastBtn = await waitFor(() => {
      const btn = within(panel()).getByRole('button', { name: 'chat.picker.fast' }) as HTMLButtonElement;
      expect(btn.disabled).toBe(false);
      return btn;
    });
    expect(fastBtn.getAttribute('aria-pressed')).toBe('true');
    expect(within(panel()).queryByText('chat.picker.fastUnavailable')).toBeNull();

    fireEvent.click(fastBtn);
    await waitFor(() => expect(api.updateVibeAgent).toHaveBeenCalledWith('cso', { speed: null }));
  });

  it('shows unconfirmed Fast as switchable with chat.picker.fastUnconfirmedNote', async () => {
    const cso = botRow('cso', { model: 'claude-sonnet-5-6', reasoning_effort: 'high', speed: 'fast' });
    const agentsRef = { current: [cso] };
    const api = makeApi(agentsRef);
    renderAgents(api, { bots: makeBotsState([makeBot('cso')]), initialEntry: '/agents?agent=cso' });

    await waitFor(() => expect(within(panel()).getByText('chat.picker.fastUnconfirmedNote')).toBeTruthy());
    const fastBtn = within(panel()).getByRole('button', { name: 'chat.picker.fast' }) as HTMLButtonElement;
    // The note can stand on what is remembered of the model; the button waits for the read of its efforts.
    await waitFor(() => expect(fastBtn.disabled).toBe(false));
    expect(fastBtn.getAttribute('aria-pressed')).toBe('true');

    fireEvent.click(fastBtn);
    await waitFor(() => expect(api.updateVibeAgent).toHaveBeenCalledWith('cso', { speed: null }));
  });

  it('who may not manage Agents sees a partner model/effort/speed locked and sends no PATCH', async () => {
    const cso = botRow('cso', { model: 'claude-opus-5-5', reasoning_effort: 'high', speed: 'fast' as SessionSpeed });
    const agentsRef = { current: [cso] };
    const api = makeApi(agentsRef);
    renderAgents(api, {
      bots: makeBotsState([makeBot('cso')], false),
      role: 'viewer',
      capabilities: capabilitiesFor('viewer'),
      initialEntry: '/agents?agent=cso',
    });

    await waitFor(() => expect(within(panel()).getByText('claude-opus-5-5')).toBeTruthy());
    expect(within(panel()).queryByRole('combobox')).toBeNull();
    const lowBtn = within(panel()).getByRole('button', { name: 'chat.picker.effortOptions.low' }) as HTMLButtonElement;
    expect(lowBtn.disabled).toBe(true);
    const fastBtn = within(panel()).getByRole('button', { name: 'chat.picker.fast' }) as HTMLButtonElement;
    expect(fastBtn.getAttribute('aria-pressed')).toBe('true');
    expect(fastBtn.disabled).toBe(true);
    expect(within(panel()).queryByRole('button', { name: 'bots.menu.remove' })).toBeNull();

    fireEvent.click(lowBtn);
    fireEvent.click(fastBtn);
    expect(api.updateVibeAgent).not.toHaveBeenCalled();
  });
});

describe("a partner's settings beside 智能", () => {
  const open = async (overrides: Partial<FakeApi> = {}, onClose = vi.fn()) => {
    const agentsRef = { current: [botRow('cso', { model: 'claude-opus-5-5', reasoning_effort: 'medium' })] };
    const api = makeApi(agentsRef, overrides);
    renderAgents(api, { bots: makeBotsState([makeBot('cso')]), page: <PartnerAgentDetail agentName="cso" onClose={onClose} /> });
    await waitFor(() => expect(within(panel()).getByRole('combobox').textContent).toContain('claude-opus-5-5'));
    await waitForCatalogReady();
    return { api, agentsRef, onClose };
  };

  it('follows a model chosen in the chat', async () => {
    const { agentsRef } = await open();
    agentsRef.current = [{ ...agentsRef.current[0], model: 'gpt-6-astra' }];
    act(() => handlers?.onBotsChanged?.({ handle: 'cso' }));
    await waitFor(() => expect(within(panel()).getByRole('combobox').textContent).toContain('gpt-6-astra'));
  });

  it('keeps what it shows when reading it again fails, and says so until a read succeeds', async () => {
    const { api } = await open();
    api.getVibeAgent.mockRejectedValueOnce(new Error('offline'));
    act(() => handlers?.onBotsChanged?.({ handle: 'cso' }));
    expect((await within(panel()).findByRole('alert')).textContent).toContain('offline');
    expect(within(panel()).getByRole('combobox').textContent).toContain('claude-opus-5-5');
    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(within(panel()).queryByRole('alert')).toBeNull());
  });

  it('writes a chosen model, and an answer that set out before it does not bring the old one back', async () => {
    const { api, agentsRef } = await open();
    let late: (value: unknown) => void = () => {};
    const before = full(agentsRef.current[0]);
    api.getVibeAgent.mockReturnValueOnce(new Promise((resolve) => { late = resolve; }));
    act(() => handlers?.onBotsChanged?.({ handle: 'cso' }));
    await chooseModelInPanel('gpt-6-astra');
    await waitFor(() => expect(api.updateVibeAgent).toHaveBeenCalledWith('cso', expect.objectContaining({ model: 'gpt-6-astra' })));
    await act(async () => late(before));
    await waitFor(() => expect(within(panel()).getByRole('combobox').textContent).toContain('gpt-6-astra'));
  });

  it('says why a model was refused, and shows the one that holds', async () => {
    const { api } = await open({ updateVibeAgent: vi.fn().mockRejectedValue(new Error('not offered')) });
    await chooseModelInPanel('gpt-6-astra');
    await waitFor(() => expect(api.updateVibeAgent).toHaveBeenCalled());
    expect((await within(panel()).findByRole('alert')).textContent).toContain('not offered');
    await waitFor(() => expect(within(panel()).getByRole('combobox').textContent).toContain('claude-opus-5-5'));
  });

  it('leaves what was refused for one partner out of the next one', async () => {
    let refuse: (reason: unknown) => void = () => {};
    const agentsRef = { current: [botRow('cso'), botRow('pm', { model: 'claude-sonnet-5-6' })] };
    const api = makeApi(agentsRef, { updateVibeAgent: vi.fn(() => new Promise((_, reject) => { refuse = reject; })) });
    const bots = makeBotsState([makeBot('cso'), makeBot('pm')]);
    function Two() {
      const [name, setName] = useState('cso');
      return <><button type="button" onClick={() => setName('pm')}>next partner</button><PartnerAgentDetail key={name} agentName={name} onClose={vi.fn()} /></>;
    }
    renderAgents(api, { bots, page: <Two /> });
    await waitFor(() => expect(within(panel()).getByRole('combobox').textContent).toContain('claude-opus-5-5'));
    await waitForCatalogReady();
    await chooseModelInPanel('gpt-6-astra');
    await waitFor(() => expect(api.updateVibeAgent).toHaveBeenCalled());
    fireEvent.click(screen.getByText('next partner'));
    await waitFor(() => expect(within(panel()).getByRole('combobox').textContent).toContain('claude-sonnet-5-6'));
    await act(async () => refuse(new Error('not offered')));
    expect(within(panel()).queryByRole('alert')).toBeNull();
  });

  it('keeps a model chosen while its instructions were being saved', async () => {
    let saved: (value: unknown) => void = () => {};
    const { api, agentsRef } = await open();
    const before = full(agentsRef.current[0]);
    const write = api.updateVibeAgent.getMockImplementation()!;
    api.updateVibeAgent.mockImplementation((name: string, patch: Record<string, unknown>) => (
      'system_prompt' in patch ? new Promise((resolve) => { saved = resolve; }) : write(name, patch)
    ));
    fireEvent.click(within(panel()).getByText('agents.detail.systemPrompt'));
    const prompt = panel().querySelector('textarea')!;
    fireEvent.change(prompt, { target: { value: 'Be brief.' } });
    fireEvent.blur(prompt);
    await waitFor(() => expect(api.updateVibeAgent).toHaveBeenCalledWith('cso', expect.objectContaining({ system_prompt: 'Be brief.' })));
    await chooseModelInPanel('gpt-6-astra');
    await waitFor(() => expect(within(panel()).getByRole('combobox').textContent).toContain('gpt-6-astra'));
    // The answer to the instructions was written before the model changed.
    await act(async () => saved({ ...before, agent: { ...before.agent, system_prompt: 'Be brief.' } }));
    expect(within(panel()).getByRole('combobox').textContent).toContain('gpt-6-astra');
  });

  it('does not read in the middle of a choice', async () => {
    let done: () => void = () => {};
    const { api, agentsRef } = await open();
    api.updateVibeAgent.mockImplementation(() => new Promise((resolve) => {
      done = () => { agentsRef.current = [{ ...agentsRef.current[0], model: 'gpt-6-astra' }]; resolve(full(agentsRef.current[0])); };
    }));
    await chooseModelInPanel('gpt-6-astra');
    await waitFor(() => expect(api.updateVibeAgent).toHaveBeenCalled());
    api.getVibeAgent.mockClear();
    act(() => handlers?.onBotsChanged?.({ handle: 'cso' }));
    expect(api.getVibeAgent).not.toHaveBeenCalled();
    await act(async () => done());
    await waitFor(() => expect(api.getVibeAgent).toHaveBeenCalled());
  });

  it('is never opened by itself among the Agents it is not listed with', async () => {
    const agentsRef = { current: [botRow('cso'), botRow('vibey', { bot: null, description: 'Ordinary Agent' })] };
    const api = makeApi(agentsRef);
    api.listVibeAgents.mockImplementation(async () => ({ ok: true, agents: agentsRef.current, default_agent_name: null }));
    renderAgents(api, { bots: makeBotsState([makeBot('cso')]), initialEntry: '/agents?tab=definitions', page: <AgentsPage /> });
    await waitFor(() => expect(api.getVibeAgent).toHaveBeenCalled());
    expect(api.getVibeAgent.mock.calls.map(([name]) => name)).not.toContain('cso');
  });
});
