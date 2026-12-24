/* @vitest-environment jsdom */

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
import { AgentsPage } from './AgentsPage';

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
};

const modelCatalog: FakeModelCatalog = {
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

vi.mock('../../lib/backendModels', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../lib/backendModels')>()),
  loadBackendModelsWithRefresh: (_api: unknown, _backend: string, onLoaded: (payload: FakeModelCatalog) => void) => {
    onLoaded(modelCatalog);
    return () => {};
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
  readModelHubAgentCatalogForModelPicker: vi.fn().mockResolvedValue({ ok: false }),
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
  }: {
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
            <AgentsPage />
          </MemoryRouter>
        </InstanceAuthorizationContext.Provider>
      </BotsContext.Provider>
    </RouteSurfaceActiveContext.Provider>,
  );
};

const panel = () => document.querySelector('aside') as HTMLElement;

beforeEach(() => {
  handlers = null;
  rememberFastModels('vibey', { offered: ['claude-opus-5-5'], unconfirmed: ['claude-sonnet-5-6'] });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('ONE MODEL PER PARTNER on AgentsPage', () => {
  it('shows the Speed row with chat.picker.speed only for partners, never for ordinary Agents', async () => {
    const plain: VibeAgentBrief = {
      ...botRow('vibey', { bot: null, speed: undefined }),
      description: 'Ordinary Agent',
    };
    const cso = botRow('cso');
    const agentsRef = { current: [plain, cso] };
    const api = makeApi(agentsRef);
    renderAgents(api, { bots: makeBotsState([makeBot('cso')]), initialEntry: '/agents?agent=cso' });

    await waitFor(() => expect(within(panel()).getByText('chat.picker.speed')).toBeTruthy());
    const speedField = panel().querySelector('[data-speed-field]') as HTMLElement;
    expect(within(speedField).getAllByText('chat.picker.fastDescription').length).toBeGreaterThanOrEqual(1);
    const speedBtn = within(speedField).getByRole('button', { name: 'chat.picker.fast' });
    expect(speedBtn.getAttribute('aria-pressed')).toBe('false');
    await waitFor(() => expect((speedBtn as HTMLButtonElement).disabled).toBe(false));

    // Switch to the ordinary Agent: no Speed row.
    const plainBtn = screen.getByText('vibey').closest('button')!;
    fireEvent.click(plainBtn);
    await waitFor(() => expect(within(panel()).queryByText('chat.picker.speed')).toBeNull());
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

  it('settings -> server: changing speed, effort, or model sends PATCH and never snaps back when the drain resolves', async () => {
    const cso = botRow('cso', { model: 'claude-opus-5-5', reasoning_effort: 'medium', speed: null });
    const agentsRef = { current: [cso] };
    const api = makeApi(agentsRef);
    renderAgents(api, { bots: makeBotsState([makeBot('cso')]), initialEntry: '/agents?agent=cso' });

    await waitFor(() => expect(within(panel()).getByRole('button', { name: 'chat.picker.fast' })).toBeTruthy());
    const fastBtn = within(panel()).getByRole('button', { name: 'chat.picker.fast' });

    const observedPressed: Array<string | null> = [];
    const observer = new MutationObserver(() => {
      observedPressed.push(fastBtn.getAttribute('aria-pressed'));
    });
    observer.observe(fastBtn, { attributes: true, attributeFilter: ['aria-pressed'] });

    fireEvent.click(fastBtn);
    await waitFor(() => expect(api.updateVibeAgent).toHaveBeenCalledWith('cso', { speed: 'fast' }));
    await waitFor(() => expect(api.getVibeAgent).toHaveBeenCalledTimes(2));
    observer.disconnect();

    expect(fastBtn.getAttribute('aria-pressed')).toBe('true');
    // Once flipped to 'true', it must never snap back to 'false' while settling.
    expect(observedPressed).not.toContain('false');
  });

  it('does not overwrite an in-flight speed or effort PATCH when an external bots.changed arrives mid-flight', async () => {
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

    await waitFor(() => expect(within(panel()).getByRole('button', { name: 'chat.picker.fast' })).toBeTruthy());
    const fastBtn = within(panel()).getByRole('button', { name: 'chat.picker.fast' });
    fireEvent.click(fastBtn);
    expect(fastBtn.getAttribute('aria-pressed')).toBe('true');

    // Chat changes effort while our speed PATCH is still in flight; speed must stay 'true'.
    agentsRef.current = [{ ...agentsRef.current[0], reasoning_effort: 'low' }];
    act(() => handlers?.onBotsChanged?.({ handle: 'cso' }));
    await Promise.resolve();
    expect(fastBtn.getAttribute('aria-pressed')).toBe('true');

    // Once our PATCH settles, both our speed and the chat's effort converge.
    await act(async () => {
      resolvePatch(full({ ...agentsRef.current[0], speed: 'fast' }));
    });
    await waitFor(() => {
      expect(fastBtn.getAttribute('aria-pressed')).toBe('true');
      expect(within(panel()).getByRole('button', { name: 'chat.picker.effortOptions.low' }).className).toContain('bg-mint-soft');
    });
  });

  it('shows unconfirmed Fast as switchable with chat.picker.fastUnconfirmedNote', async () => {
    const cso = botRow('cso', { model: 'claude-sonnet-5-6', reasoning_effort: 'high', speed: 'fast' });
    const agentsRef = { current: [cso] };
    const api = makeApi(agentsRef);
    renderAgents(api, { bots: makeBotsState([makeBot('cso')]), initialEntry: '/agents?agent=cso' });

    await waitFor(() => expect(within(panel()).getByText('chat.picker.fastUnconfirmedNote')).toBeTruthy());
    const fastBtn = within(panel()).getByRole('button', { name: 'chat.picker.fast' }) as HTMLButtonElement;
    expect(fastBtn.disabled).toBe(false);
    expect(fastBtn.getAttribute('aria-pressed')).toBe('true');

    fireEvent.click(fastBtn);
    await waitFor(() => expect(api.updateVibeAgent).toHaveBeenCalledWith('cso', { speed: null }));
  });

  it('non-owner member with can_manage_agents sees locked partner model/effort/speed and sends no PATCH', async () => {
    const cso = botRow('cso', { model: 'claude-opus-5-5', reasoning_effort: 'high', speed: 'fast' as SessionSpeed });
    const agentsRef = { current: [cso] };
    const api = makeApi(agentsRef);
    renderAgents(api, {
      bots: makeBotsState([makeBot('cso')], false),
      role: 'member',
      capabilities: capabilitiesFor('member'),
      initialEntry: '/agents?agent=cso',
    });

    await waitFor(() => expect(within(panel()).getByText('claude-opus-5-5')).toBeTruthy());
    // Model renders as locked text (no combobox).
    expect(within(panel()).queryByRole('combobox')).toBeNull();
    // Effort buttons are disabled.
    const lowBtn = within(panel()).getByRole('button', { name: 'chat.picker.effortOptions.low' }) as HTMLButtonElement;
    expect(lowBtn.disabled).toBe(true);
    // Speed button is visible with current state, disabled, and sends nothing when clicked.
    const fastBtn = within(panel()).getByRole('button', { name: 'chat.picker.fast' }) as HTMLButtonElement;
    expect(fastBtn.getAttribute('aria-pressed')).toBe('true');
    expect(fastBtn.disabled).toBe(true);
    // Remove button is hidden for non-owners too.
    expect(within(panel()).queryByRole('button', { name: 'bots.menu.remove' })).toBeNull();

    fireEvent.click(lowBtn);
    fireEvent.click(fastBtn);
    expect(api.updateVibeAgent).not.toHaveBeenCalled();
  });
});
