// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider } from 'react-i18next';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { Wizard } from '../Wizard';
import { CONTRACT_VERSION, type AgentBackend, type AgentSupply, type NamedAgentSupply, type RuntimeDependency, type Source } from '../settings/models/types';
import en from '../../i18n/en.json';
import contract from '../../desktop/claimContract.json';
import { selectLanguage } from '../../lib/useLanguageSelection';
import { devicesApi } from '../devices/api';
import { readClaimMarker } from '../devices/claimFlow';
import { SetupRemoteAccess } from './SetupRemoteAccess';

const mock = vi.hoisted(() => ({ presentDesktop: vi.fn(), control: vi.fn(), toast: vi.fn(), permission: vi.fn(), manageAccess: true, remote: false, apiFetch: vi.fn(), api: {
  remoteAccessStatus: vi.fn(),
  saveSettings: vi.fn(), discordAuthTest: vi.fn(), discordGuilds: vi.fn(), slackManifest: vi.fn(), slackAuthTest: vi.fn(), getConfig: vi.fn(), detectCli: vi.fn(), getBackendRuntime: vi.fn(), getBackendConnection: vi.fn(),
  readModelHubAgentCatalogForModelPicker: vi.fn(), listVibeAgents: vi.fn(), getVibeAgent: vi.fn(), updateVibeAgent: vi.fn(), setDefaultVibeAgent: vi.fn(), mutateConfig: vi.fn(),
},
  // The endpoints the second screen reads, and — through the one Agent-supply authority
  // the shell shares with it — the endpoints the entry gate judges. Only the endpoints:
  // the collection authority, the lifecycle helper and the take-over dialog underneath
  // them are the real ones, which is what makes the journey below the journey rather
  // than a direct mount of the third screen.
  models: { listSources: vi.fn(), listAgents: vi.fn(), refreshAgentPresence: vi.fn(), scanMigration: vi.fn(), getRuntimeStatus: vi.fn(), createApiKeySource: vi.fn(), getAgentChain: vi.fn(), getAgentChains: vi.fn(), previewAgentChain: vi.fn(), putAgentChain: vi.fn() },
}));
vi.mock('../../desktop/bridge', async (original) => ({ ...await original<typeof import('../../desktop/bridge')>(), presentDesktopClient: mock.presentDesktop }));
vi.mock('../../context/ApiContext', async (importOriginal) => ({ ...await importOriginal<typeof import('../../context/ApiContext')>(), useApi: () => mock.api }));
vi.mock('@/lib/apiFetch', async (importOriginal) => ({ ...await importOriginal<typeof import('@/lib/apiFetch')>(), apiFetch: mock.apiFetch }));
vi.mock('../settings/models/modelsApi', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../settings/models/modelsApi')>();
  return { ...actual, modelsApi: { ...actual.modelsApi, ...mock.models } };
});
vi.mock('../../context/InstanceAuthorizationContext', () => ({ useInstanceAuthorization: () => ({ remote: mock.remote, capabilities: { can_manage_agents: true, can_manage_access_members: mock.manageAccess } }) }));
vi.mock('../../context/StatusContext', () => ({ useStatus: () => ({ control: mock.control }) }));
vi.mock('../../context/ToastContext', () => ({ useToast: () => ({ showToast: mock.toast }) }));
vi.mock('../settings/models/useModelHubCapability', () => ({ useModelHubCapability: () => false }));
vi.mock('../settings/shared/useOpencodePermission', () => ({ useOpencodePermission: () => ({ permissionAllowed: false, statusLoaded: true, setupPermission: mock.permission }) }));
const i18n = createInstance();
await i18n.init({ lng: 'en', fallbackLng: 'en', resources: { en: { translation: en } } });
function Destination() { const location = useLocation(); return <div data-testid="destination">{JSON.stringify(location.state)}</div>; }
function mount() { return render(<MemoryRouter initialEntries={['/setup']}><I18nextProvider i18n={i18n}><Routes><Route path="/setup" element={<Wizard />} /><Route path="/" element={<Destination />} /></Routes></I18nextProvider></MemoryRouter>); }
// `api.getConfig()` answers from a 30-second cache, and the shell's prerequisite reads
// deliberately do not. Both are driven from here so a case can make them disagree and
// prove which one the flow actually acted on.
// Finishing setup also saves the language it was read in (English here).
const FINISH_EN = [
  { kind: 'set', path: ['setup_completed'], value: true },
  { kind: 'set', path: ['language'], value: 'en' },
];
const jsonResponse = (body: unknown, init: { ok?: boolean; status?: number } = {}) => ({ ok: init.ok ?? true, status: init.status ?? 200, json: async () => body }) as unknown as Response;
const baseConfig = (overrides: Record<string, unknown> = {}) => ({
  version: 'v2', setup_completed: false, runtime: {}, capabilities: { model_hub: { enabled: true } }, model_hub: { enabled: true },
  agents: { claude: { enabled: true }, codex: { enabled: true }, opencode: { enabled: true } }, platforms: { primary: 'slack', enabled: [] }, ...overrides,
});
// The second screen's own prerequisites: one usable Hub source and a running runtime is
// what makes its primary say "continue" rather than "add a source" or "connect".
const HUB_SOURCE: Source = {
  id: 'src_openai', vendor: 'openai', display_name: 'OpenAI', kind: 'api_key', protocol: 'openai_chat',
  supply_channel: 'hub', billing: 'metered', state: { status: 'active' }, last_discovered_at: null,
  models: [
    { id: 'gpt-5', origin: 'discovered', reasoning_efforts: [], reasoning_efforts_source: null },
    { id: 'gpt-4.1', origin: 'discovered', reasoning_efforts: [], reasoning_efforts_source: null },
  ],
};
const RUNTIME_OK: RuntimeDependency = {
  contract_version: CONTRACT_VERSION,
  manifest: { name: 'cliproxyapi', resolution: 'resolved', version: '1.0.0', source_sha: 'sha', assets: [] },
  status: { verified: true, health: 'ok' },
};
let fresh: () => Promise<Response>;
let served: Record<string, unknown>;
/** The listing `setDefaultVibeAgent` mutates, so a later uncached read can confirm it. */
let listing: { ok: true; default_agent_name: string | null; agents: unknown[] };
/** Serve one config to both the cached projection and the uncached prerequisite GET. */
function serveConfig(config: Record<string, unknown>) { served = config; mock.api.getConfig.mockResolvedValue(config); fresh = async () => jsonResponse(config); }
/** Change only the uncached GET, so the cached projection keeps answering the old one. */
function serveFreshOnly(next: () => Promise<Response>) { fresh = next; }
/** A config write that actually lands, because the readback is what ends setup now:
 *  completion is believed only when a later uncached read says so, so a fixture whose
 *  writes never reached storage would refuse every completion for the wrong reason.
 *  A case that replaces `mutateConfig` to model its own server delegates back here. */
function persistConfig(mutations: { path: string[]; value: unknown }[]) {
  const next = { ...served };
  for (const mutation of mutations) if (mutation.path.length === 1) next[mutation.path[0]] = mutation.value;
  serveConfig(next);
}
/** One Agent the Hub can route, in the shape the supply projection reports it. */
const route = (name: string, overrides: Partial<NamedAgentSupply> = {}): NamedAgentSupply =>
  ({ name, effective_model_id: 'openai/gpt-5.6-sol', supply_status: 'ok', ...overrides });
const hubSupply = (backend: AgentBackend, named: NamedAgentSupply[], overrides: Partial<AgentSupply> = {}): AgentSupply =>
  ({
    backend, cli_present: true, mode: 'hub', menu_kind: 'fixed', named_agents: named,
    sources: {
      order: [HUB_SOURCE.id],
      eligibility: [{ source_id: HUB_SOURCE.id, eligible: true }],
    },
    ...overrides,
  });
/** The Agent listing and the Hub's routing table, kept agreeing the way a server that
 *  routes the Agents it knows keeps them. The gate exists for the cases where they do
 *  NOT agree, and those set one of the two projections again afterwards. */
function serveAgents(defaultName: string | null, agents: Array<{ name: string; backend: AgentBackend | 'antigravity' } & Record<string, unknown>>) {
  listing = {
    ok: true,
    default_agent_name: defaultName,
    agents: agents.map((agent) => ({
      id: `${agent.backend}-${agent.name}`, display_name: agent.name, description: null,
      model: null, reasoning_effort: null, archived_at: null, updated_at: '',
      enabled: true, archived: false, source: 'builtin', ...agent,
    })),
  };
  mock.api.listVibeAgents.mockImplementation(async () => listing);
  mock.api.getVibeAgent.mockImplementation(async (name: string, params?: { cache?: boolean }) => {
    expect(params?.cache).toBe(false);
    const agent = listing.agents.find((row) => (row as { name: string }).name === name) as
      | ({ name: string; backend: string; source?: string; metadata?: Record<string, unknown> } & Record<string, unknown>)
      | undefined;
    if (!agent) return { ok: false, agent: null, default_agent_name: listing.default_agent_name };
    const metadata = agent.metadata ?? (agent.source === 'user' ? {} : { builtin_default: true });
    return {
      ok: true,
      default_agent_name: listing.default_agent_name,
      agent: { ...agent, system_prompt: null, created_at: '', metadata },
    };
  });
  const byBackend = new Map<AgentBackend, NamedAgentSupply[]>();
  for (const agent of agents) {
    if (agent.backend !== 'antigravity') byBackend.set(agent.backend, [...byBackend.get(agent.backend) ?? [], route(agent.name)]);
  }
  mock.models.listAgents.mockResolvedValue([...byBackend].map(([backend, named]) => hubSupply(backend, named)));
}
/** The baseline candidate: an ordinary shipped Claude Agent on a routed backend. */
const CLAUDE_AGENT = { id: 'cl-1', name: 'claude-agent', backend: 'claude' as const, enabled: true, archived: false, source: 'builtin' };
/** Only Vibey can admit entry, so stale supply blocks cannot hide behind a ready CLI. */
function serveBuiltinOnly() {
  serveAgents('vibey', [{ name: 'vibey', backend: 'vibey', model: 'gpt-5.6-sol' }]);
  mock.api.detectCli.mockResolvedValue({ found: false, status: 'missing', path: null });
  mock.api.getBackendConnection.mockImplementation(async (backend: AgentBackend) => ({
    ok: true, backend, enabled: true, installed: backend === 'vibey', auth: 'api_key',
    application: 'applied', ready: backend === 'vibey', entry_eligible: backend === 'vibey', supply_mode: 'hub',
  }));
  mock.models.getAgentChains.mockResolvedValue([{
    backend: 'vibey', model_id: 'gpt-5.6-sol',
    chain: [{ source_id: HUB_SOURCE.id, model_id: 'gpt-5.6-sol' }],
  }]);
}
let running: boolean;
beforeEach(() => {
  vi.resetAllMocks(); running = true; mock.manageAccess = true; mock.remote = false;
  mock.api.saveSettings.mockResolvedValue({ guild_allowlist: [] });
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
  Element.prototype.scrollIntoView = vi.fn();
  vi.spyOn(window, 'scrollTo').mockImplementation(() => {});
  mock.api.readModelHubAgentCatalogForModelPicker.mockResolvedValue(null);
  mock.apiFetch.mockImplementation(async (input: RequestInfo | URL) => {
    if (String(input) !== '/api/config') throw new Error(`unexpected apiFetch ${String(input)}`);
    return fresh();
  });
  serveConfig(baseConfig());
  mock.api.detectCli.mockResolvedValue({ found: true, status: 'ok' as const, path: '/测试/bin/assistant' });
  mock.api.getBackendRuntime.mockImplementation(async (_backend, path) => ({ installed: true, status: 'ok', cli_path: path, resolved_path: path, has_update: false }));
  mock.api.getBackendConnection.mockImplementation((backend) => Promise.resolve({ ok: true, backend, enabled: true, installed: true, auth: backend === 'claude' ? 'api_key' : 'none', application: running ? 'applied' : 'stopped', ready: backend === 'claude' && running, entry_eligible: backend === 'claude', permission_required: backend === 'opencode' }));
  serveAgents('missing-codex', [CLAUDE_AGENT]);
  mock.api.setDefaultVibeAgent.mockImplementation(async (name: string) => {
    listing = { ...listing, default_agent_name: name };
    return { ok: true };
  });
  mock.api.mutateConfig.mockImplementation(async (mutations) => { persistConfig(mutations); return {}; });
  // `/api/control` answers `{ok, action, status}`; the bootstrap only accepts a start it
  // can see acknowledged, so the fixture has to answer in the server's shape.
  mock.control.mockImplementation(async () => { running = true; return { ok: true, action: 'start' }; });
  mock.models.listSources.mockResolvedValue([HUB_SOURCE]);
  mock.models.refreshAgentPresence.mockResolvedValue([]);
  mock.models.scanMigration.mockResolvedValue({ items: [] });
  mock.models.getRuntimeStatus.mockResolvedValue(RUNTIME_OK);
});
afterEach(async () => { cleanup(); vi.unstubAllGlobals(); await i18n.changeLanguage('en'); });
/** The registered journey, not a direct mount of the last screen: the second screen is
 *  in the sequence, so every completion case below reaches the third one through it. */
async function arriveAtProviders() {
  mount();
  fireEvent.click(await screen.findByRole('button', { name: 'Get started' }));
  await waitFor(() => expect(primaryAction().textContent).toContain(en.onboarding.providers.actionContinue));
  await waitFor(() => expect(primaryAction().hasAttribute('disabled')).toBe(false));
}
/** `stopped` is about the state the completion has to find, not the state the journey
 *  needed: arriving at the second screen legitimately starts the Hub, so a case that
 *  owns the completion's own start has to take the runtime back down after the handoff
 *  and forget the bootstrap's calls. Otherwise it would be asserting on both. */
async function setup(options: { stopped?: boolean } = {}) {
  await arriveAtProviders();
  fireEvent.click(primaryAction());
  const enter = await screen.findByRole('button', { name: 'Enter workspace' });
  await waitFor(() => expect(enter.hasAttribute('disabled')).toBe(false));
  if (options.stopped) { running = false; mock.control.mockClear(); }
  return enter;
}
describe('explicit any-one-ready completion', () => {
  it('keeps setup until explicit Enter, scopes OpenCode permission, chooses an available Agent, writes only completion', async () => {
    const enter = await setup();
    expect(mock.api.mutateConfig).not.toHaveBeenCalled();
    expect(screen.queryByTestId('destination')).toBeNull();
    fireEvent.click(enter); fireEvent.click(enter);
    expect(await screen.findByTestId('destination')).toBeTruthy();
    expect(screen.getByTestId('destination').textContent).toBe('null');
    expect(mock.api.mutateConfig).toHaveBeenCalledExactlyOnceWith(FINISH_EN);
    expect(mock.api.setDefaultVibeAgent).toHaveBeenCalledExactlyOnceWith('claude-agent');
    expect(mock.permission).not.toHaveBeenCalled(); expect(mock.control).not.toHaveBeenCalled();
  });
  it('allows stopped entry and confirms start before committing setup', async () => {
    const enter = await setup({ stopped: true }); fireEvent.click(enter);
    await screen.findByTestId('destination');
    expect(mock.control).toHaveBeenCalledExactlyOnceWith('start');
    expect(mock.control.mock.invocationCallOrder[0]).toBeLessThan(mock.api.mutateConfig.mock.invocationCallOrder[0]);
  });
  it('preserves an existing usable default', async () => {
    serveAgents('mine', [{ name: 'mine', backend: 'claude' }]);
    fireEvent.click(await setup()); await screen.findByTestId('destination');
    expect(mock.api.setDefaultVibeAgent).not.toHaveBeenCalled();
  });
  it.each(['start', 'config write'])('keeps failed completion recoverable (%s)', async (failure) => {
    if (failure !== 'start') mock.api.mutateConfig.mockRejectedValue(new Error('Config write unavailable'));
    const enter = await setup({ stopped: failure === 'start' });
    if (failure === 'start') mock.control.mockRejectedValue(new Error('Start unavailable'));
    fireEvent.click(enter);
    await screen.findByRole('alert');
    expect(screen.queryByTestId('destination')).toBeNull();
    if (failure === 'start') expect(mock.api.mutateConfig).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: 'Retry' })).toBeTruthy();
    mock.control.mockImplementation(async () => { running = true; return { ok: true, action: 'start' }; });
    mock.api.mutateConfig.mockImplementation(async (mutations) => { persistConfig(mutations); return {}; });
    await waitFor(() => expect(enter.hasAttribute('disabled')).toBe(false));
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Enter workspace' })));
    await screen.findByTestId('destination');
  });
  it('rechecks effective readiness at explicit entry instead of trusting a stale badge', async () => {
    const enter = await setup();
    mock.api.getBackendConnection.mockResolvedValue({ ok: true, ready: false, entry_eligible: false, application: 'failed' });
    fireEvent.click(enter); await screen.findByRole('alert');
    expect(mock.api.mutateConfig).not.toHaveBeenCalled(); expect(mock.control).not.toHaveBeenCalled();
  });
});

// AUTH-SETUP-121: the journey is Model Hub's, so the gate a completion has to pass is
// a route the Hub can actually serve for ONE named Agent. The retracted Direct detour
// used to live here; a completion-time credential form could only ever have repaired a
// backend this journey does not adopt, so its cases are replaced by the join itself.
describe('the correlated entry gate', () => {
  /** Every assistant installed, enabled, applied and in custody — so that what a case
   *  changes afterwards is the only thing keeping the gate shut. */
  const allConnected = (overrides: (backend: AgentBackend) => Record<string, unknown> = () => ({})) =>
    mock.api.getBackendConnection.mockImplementation((backend: AgentBackend) => Promise.resolve({
      ok: true, backend, enabled: true, installed: true, auth: 'api_key',
      application: 'applied', ready: true, entry_eligible: true, ...overrides(backend),
    }));
  const refusal = async (copy: string) => {
    expect((await screen.findByRole('alert')).textContent).toContain(copy);
    expectNoForwardWrite();
  };

  it('refuses three half-answers that belong to different assistants', async () => {
    // A detected Claude the Hub cannot route, plus a routed Codex whose configured
    // binary detectCli does not find. Every condition is satisfied somewhere and none
    // of them meet. `connection.installed` is not the detector.
    allConnected();
    serveAgents(null, [CLAUDE_AGENT, { name: 'codex-agent', backend: 'codex', enabled: true, archived: false, source: 'builtin' }]);
    mock.models.listAgents.mockResolvedValue([hubSupply('claude', []), hubSupply('codex', [route('codex-agent')])]);
    const enter = await setup();
    mock.api.detectCli.mockImplementation(async (binary: string) => ({ found: binary !== 'codex', status: binary !== 'codex' ? 'ok' as const : 'missing' as const, path: binary }));
    fireEvent.click(enter);
    await refusal(en.onboarding.connection.modelUnavailable);
  });

  it('admits a backend whose connection.installed is false once detectCli and presence agree', async () => {
    allConnected(() => ({ installed: false }));
    fireEvent.click(await setup());
    await screen.findByTestId('destination');
  });

  it('will not let one Agent\'s route speak for another with the same backend', async () => {
    allConnected();
    mock.models.listAgents.mockResolvedValue([hubSupply('claude', [route('someone-else')])]);
    fireEvent.click(await setup());
    await refusal(en.onboarding.connection.modelUnavailable);
  });

  // What the server says about THIS name, in the four shapes that are not a run.
  it.each([
    ['a route whose sources are still coming up', route('claude-agent', { supply_status: 'waiting' })],
    ['a route whose sources broke', route('claude-agent', { supply_status: 'interrupted' })],
    ['a backend that never routed this name', route('claude-agent', { route_reason: 'route_unconfigured' })],
    ['a name with no model behind it', route('claude-agent', { effective_model_id: null, supply_status: null })],
  ])('refuses %s', async (_label, named) => {
    allConnected();
    mock.models.listAgents.mockResolvedValue([hubSupply('claude', [named])]);
    fireEvent.click(await setup());
    await refusal(en.onboarding.connection.modelUnavailable);
  });

  it('admits a degraded route, which is a route that still runs', async () => {
    allConnected();
    mock.models.listAgents.mockResolvedValue([hubSupply('claude', [route('claude-agent', { supply_status: 'degraded' })])]);
    fireEvent.click(await setup()); await screen.findByTestId('destination');
  });

  it('refuses while the Hub that would serve the route is down', async () => {
    // Hub MODE is not Hub readiness: the routes are configured and nothing can run.
    // Judged at completion, not at the providers arrival that needs the engine up.
    const enter = await setup();
    mock.models.getRuntimeStatus.mockResolvedValue({ ...RUNTIME_OK, status: { verified: true, health: 'down' } });
    fireEvent.click(enter);
    await refusal(en.onboarding.connection.modelUnavailable);
  });

  it('refuses a backend whose CLI the refreshed presence read cannot see', async () => {
    const enter = await setup();
    mock.models.listAgents.mockResolvedValue([hubSupply('claude', [route('claude-agent')], { cli_present: false })]);
    fireEvent.click(enter);
    await waitFor(() => expect(mock.models.refreshAgentPresence).toHaveBeenCalled());
    await refusal(en.onboarding.connection.modelUnavailable);
  });

  it('detects the persisted CLI path before entry, not the backend name', async () => {
    serveConfig(baseConfig({
      agents: {
        claude: { enabled: true, cli_path: '/opt/custom/claude-bin' },
        codex: { enabled: true },
        opencode: { enabled: true },
      },
    }));
    const enter = await setup();
    mock.api.detectCli.mockClear();
    fireEvent.click(enter);
    await screen.findByTestId('destination');
    expect(mock.api.detectCli).toHaveBeenCalledWith('/opt/custom/claude-bin', 'claude');
    expect(mock.api.detectCli.mock.invocationCallOrder[0]).toBeLessThan(mock.api.mutateConfig.mock.invocationCallOrder[0]);
  });

  it('cannot enter when detectCli does not find the configured binary, even with installed and cli_present', async () => {
    serveConfig(baseConfig({
      agents: {
        claude: { enabled: true, cli_path: '/opt/custom/claude-bin' },
        codex: { enabled: true },
        opencode: { enabled: true },
      },
    }));
    const enter = await setup();
    mock.api.detectCli.mockImplementation(async (binary: string) => ({
      found: binary !== '/opt/custom/claude-bin',
      status: binary !== '/opt/custom/claude-bin' ? 'ok' as const : 'missing' as const,
      path: binary,
    }));
    fireEvent.click(enter);
    await refusal(en.onboarding.connection.modelUnavailable);
  });

  it('cannot enter when the shared presence refresh fails', async () => {
    const enter = await setup();
    mock.models.refreshAgentPresence.mockRejectedValue(new Error('presence unread'));
    fireEvent.click(enter);
    await refusal(en.onboarding.connection.modelUnavailable);
  });
  it('stops when a fresh read does not confirm the default the server accepted', async () => {
    // The next screen runs on whatever the server thinks the default is, so the write's
    // own `ok` is not what setup believes.
    mock.api.setDefaultVibeAgent.mockImplementation(async () => ({ ok: true }));
    fireEvent.click(await setup());
    expect((await screen.findByRole('alert')).textContent).toContain(en.onboarding.connection.entryFailed);
    expect(mock.api.setDefaultVibeAgent).toHaveBeenCalledExactlyOnceWith('claude-agent');
    expect(mock.api.mutateConfig).not.toHaveBeenCalled();
    expect(screen.queryByTestId('destination')).toBeNull();
  });

  // A confirmed `stopped` is the one application state an explicit start may answer.
  // These are the states that are not a confirmation, so nothing is started for them.
  it.each(['draining', 'failed', 'unknown'] as const)('refuses an application that is %s without asking for a start', async (application) => {
    const enter = await setup();
    allConnected(() => ({ application }));
    fireEvent.click(enter);
    await refusal(en.onboarding.connection.modelUnavailable);
  });

  it('prefers the assistant\'s own Agent once the saved default cannot run', async () => {
    // `aa-custom` sorts first and is a perfectly usable candidate, so picking `claude`
    // is the preference stated rather than whatever the list happened to hand over.
    allConnected();
    serveAgents('gone', [
      { name: 'aa-custom', backend: 'claude', source: 'user' },
      { name: 'claude', backend: 'claude', source: 'file', metadata: { builtin_default: true } },
    ]);
    fireEvent.click(await setup()); await screen.findByTestId('destination');
    expect(mock.api.setDefaultVibeAgent).toHaveBeenCalledExactlyOnceWith('claude');
    expect(mock.api.getVibeAgent.mock.calls.every(([, params]) => params?.cache === false)).toBe(true);
  });

  it('does not treat a same-named Agent as the assistant when its metadata cannot be read', async () => {
    // `claude` sorts after `aa-custom`. Inferring builtin from source would pick it;
    // a failed full read must not, so the first runnable candidate is the one entered.
    allConnected();
    serveAgents('gone', [
      { name: 'aa-custom', backend: 'claude', source: 'user' },
      { name: 'claude', backend: 'claude', source: 'builtin' },
    ]);
    mock.api.getVibeAgent.mockImplementation(async (name: string, params?: { cache?: boolean }) => {
      expect(params?.cache).toBe(false);
      if (name === 'claude') return { ok: false, agent: null, default_agent_name: 'gone' };
      const agent = listing.agents.find((row) => (row as { name: string }).name === name);
      if (!agent) return { ok: false, agent: null, default_agent_name: 'gone' };
      return { ok: true, default_agent_name: 'gone', agent: { ...agent, system_prompt: null, created_at: '', metadata: {} } };
    });
    fireEvent.click(await setup()); await screen.findByTestId('destination');
    expect(mock.api.setDefaultVibeAgent).toHaveBeenCalledExactlyOnceWith('aa-custom');
  });

  it('keeps a usable custom default that no card represents', async () => {
    allConnected();
    serveAgents('mine', [
      { name: 'mine', backend: 'claude', source: 'user' },
      { name: 'claude', backend: 'claude', source: 'file', metadata: { builtin_default: true } },
    ]);
    fireEvent.click(await setup()); await screen.findByTestId('destination');
    expect(mock.api.setDefaultVibeAgent).not.toHaveBeenCalled();
  });

  it('starts a confirmed-stopped controller even when Hub IPC is down, then completes on a fresh read', async () => {
    const enter = await setup({ stopped: true });
    mock.models.refreshAgentPresence.mockImplementation(async () => {
      if (!running) throw new Error('engine_down: controller socket absent');
      return [];
    });
    mock.models.listAgents.mockImplementation(async () => {
      if (!running) throw new Error('engine_down: controller socket absent');
      return [hubSupply('claude', [route('claude-agent')])];
    });
    mock.models.getRuntimeStatus.mockImplementation(async () => {
      if (!running) throw new Error('engine_down: controller socket absent');
      return RUNTIME_OK;
    });
    fireEvent.click(enter);
    fireEvent.click(enter);
    await screen.findByTestId('destination');
    expect(mock.control).toHaveBeenCalledExactlyOnceWith('start');
    expect(mock.control.mock.invocationCallOrder[0]).toBeLessThan(mock.api.mutateConfig.mock.invocationCallOrder[0]);
  });

  it('starts a stopped controller with no assistant or entry_eligible prerequisite', async () => {
    const enter = await setup({ stopped: true });
    mock.api.listVibeAgents.mockResolvedValue({ ok: true, agents: [], default_agent_name: null });
    mock.api.getBackendConnection.mockImplementation((backend) => Promise.resolve({
      ok: true, backend, enabled: true, installed: true,
      ready: running, entry_eligible: false, application: running ? 'applied' : 'stopped',
    }));
    mock.models.refreshAgentPresence.mockImplementation(async () => {
      if (!running) throw new Error('engine_down: controller socket absent');
      return [];
    });
    mock.models.listAgents.mockImplementation(async () => {
      if (!running) throw new Error('engine_down: controller socket absent');
      return [hubSupply('claude', [route('claude-agent')])];
    });
    mock.models.getRuntimeStatus.mockImplementation(async () => {
      if (!running) throw new Error('engine_down: controller socket absent');
      return RUNTIME_OK;
    });
    mock.control.mockImplementation(async () => {
      running = true;
      serveAgents('missing-codex', [CLAUDE_AGENT]);
      mock.api.getBackendConnection.mockImplementation((backend) => Promise.resolve({
        ok: true, backend, enabled: true, installed: true,
        ready: backend === 'claude', entry_eligible: backend === 'claude', application: 'applied',
      }));
      return { ok: true, action: 'start' };
    });
    fireEvent.click(enter);
    await screen.findByTestId('destination');
    expect(mock.control).toHaveBeenCalledExactlyOnceWith('start');
  });

  it('does not complete a recovery that is still unready, and does not start twice', async () => {
    const enter = await setup({ stopped: true });
    mock.models.refreshAgentPresence.mockImplementation(async () => {
      if (!running) throw new Error('engine_down: controller socket absent');
      return [];
    });
    mock.models.listAgents.mockImplementation(async () => {
      if (!running) throw new Error('engine_down: controller socket absent');
      return [hubSupply('claude', [route('claude-agent')])];
    });
    mock.models.getRuntimeStatus.mockImplementation(async () => {
      if (!running) throw new Error('engine_down: controller socket absent');
      return { ...RUNTIME_OK, status: { verified: true, health: 'down' } };
    });
    fireEvent.click(enter);
    expect((await screen.findByRole('alert')).textContent).toContain(en.onboarding.connection.modelUnavailable);
    expect(mock.control).toHaveBeenCalledExactlyOnceWith('start');
    expect(mock.api.mutateConfig).not.toHaveBeenCalled();
    expect(screen.queryByTestId('destination')).toBeNull();
  });

  it('never starts an unknown application even when Hub IPC is down', async () => {
    const enter = await setup();
    mock.api.getBackendConnection.mockImplementation((backend) => Promise.resolve({
      ok: true, backend, enabled: true, installed: true, ready: false,
      entry_eligible: true, application: 'unknown',
    }));
    mock.models.refreshAgentPresence.mockRejectedValue(new Error('engine_down: controller socket absent'));
    mock.models.listAgents.mockRejectedValue(new Error('engine_down: controller socket absent'));
    mock.models.getRuntimeStatus.mockRejectedValue(new Error('engine_down: controller socket absent'));
    fireEvent.click(enter);
    // The follow-up inventory read also reports its own route failure on the
    // cards. The completion refusal remains the separate entry error.
    await waitFor(() => expect(document.querySelector('.connection-error[role="alert"]')?.textContent)
      .toContain(en.onboarding.connection.applyPending));
    expect(mock.control).not.toHaveBeenCalled();
    expect(mock.api.mutateConfig).not.toHaveBeenCalled();
    expect(screen.queryByTestId('destination')).toBeNull();
  });

  it('writes completion last and enters only on a fresh read that says so', async () => {
    const enter = await setup();
    fireEvent.click(enter); await screen.findByTestId('destination');
    expect(mock.api.setDefaultVibeAgent.mock.invocationCallOrder[0]).toBeLessThan(mock.api.mutateConfig.mock.invocationCallOrder[0]);
    // The last read of the journey is uncached: a cached answer from before the write
    // cannot settle anything about it.
    const last = mock.apiFetch.mock.calls.at(-1)!;
    expect(String(last[0])).toBe('/api/config');
    expect((last[1] as RequestInit | undefined)?.cache).toBe('no-store');
  });

  it('refuses to enter on an accepted write the config does not show', async () => {
    mock.api.mutateConfig.mockResolvedValue({ setup_completed: true });
    fireEvent.click(await setup());
    expect((await screen.findByRole('alert')).textContent).toContain(en.onboarding.flow.completionUnconfirmed);
    expect(screen.queryByTestId('destination')).toBeNull();
    expect(mock.api.mutateConfig).toHaveBeenCalledOnce();
  });

  it('reconciles a completion write whose answer was lost by reading, not by writing again', async () => {
    // The reply never came back; the write did land. Resubmitting would be a guess,
    // and the config is the only thing that can say which happened.
    mock.api.mutateConfig.mockImplementation(async (mutations) => { persistConfig(mutations); throw new Error('socket closed'); });
    fireEvent.click(await setup()); await screen.findByTestId('destination');
    expect(mock.api.mutateConfig).toHaveBeenCalledOnce();
  });

  it('admits healthy Direct-only Antigravity as the sole configured assistant without a Hub supply or running Hub engine', async () => {
    serveConfig(baseConfig({
      agents: { claude: { enabled: false }, codex: { enabled: false }, opencode: { enabled: false }, antigravity: { enabled: true, cli_path: 'agy' } },
    }));
    serveAgents(null, [{ name: 'antigravity', backend: 'antigravity', display_name: 'Antigravity', model: 'gemini-4-neon' }]);
    mock.api.detectCli.mockImplementation(async (binary: string, backend: string) => ({
      found: backend === 'antigravity', status: backend === 'antigravity' ? 'ok' as const : 'missing' as const, path: binary,
    }));
    mock.api.getBackendConnection.mockImplementation(async (backend: string) => backend === 'antigravity'
      ? { ok: true, backend, enabled: true, installed: true, auth: 'subscription', application: 'applied', ready: true, entry_eligible: true, supply_mode: 'direct' }
      : { ok: true, backend, enabled: false, installed: false, auth: 'none', application: 'applied', ready: false, entry_eligible: false, supply_mode: 'hub' });

    const enter = await setup();
    // Even if Hub runtime and supply IPC fail at completion time, Direct-only Antigravity still enters.
    mock.models.getRuntimeStatus.mockRejectedValue(new Error('engine_down'));
    mock.models.refreshAgentPresence.mockRejectedValue(new Error('engine_down'));
    fireEvent.click(enter);
    expect(await screen.findByTestId('destination')).toBeTruthy();
    expect(mock.api.setDefaultVibeAgent).toHaveBeenCalledExactlyOnceWith('antigravity');
    expect(mock.api.mutateConfig).toHaveBeenCalledExactlyOnceWith(FINISH_EN);
  });
});

/** A saved platform whose required credential is gone: the shape that used to stop
 *  completion. Shared with the navigation cases below. */
function incompleteSlack() {
  const config = baseConfig({ platforms: { primary: 'slack', enabled: ['slack'] }, platform_catalog: [{ id: 'slack', config_key: 'slack', credential_fields: ['bot_token', 'app_token'] }], slack: { bot_token: '', app_token: '', has_bot_token: false, has_app_token: true, proxy_url: '' }, agent: { default_cwd: '/original' } }) as ReturnType<typeof baseConfig> & { slack: Record<string, unknown>; platform_catalog: Record<string, unknown>[] };
  serveConfig(config);
  mock.api.slackManifest.mockResolvedValue({ ok: true, manifest: '{}' });
  return config;
}

// AUTH-SETUP-120: a saved platform is no longer a gate. The Wizard finishes on the
// config it was given and writes nothing on the platform's behalf.
describe('saved messaging no longer gates the workspace', () => {
  it('completes with an enabled platform whose saved credential is gone', async () => {
    incompleteSlack();
    fireEvent.click(await setup({ stopped: true }));
    expect(await screen.findByTestId('destination')).toBeTruthy();
    expect(mock.api.mutateConfig.mock.lastCall![0]).toEqual(FINISH_EN);
    expect(mock.api.slackManifest).not.toHaveBeenCalled(); expect(mock.api.slackAuthTest).not.toHaveBeenCalled();
    expect(mock.control).toHaveBeenCalledExactlyOnceWith('start');
  });
  it('honors redacted credential markers and the WeChat runnable exception', async () => {
    const config = incompleteSlack();
    serveConfig({ ...config, platforms: { primary: 'slack', enabled: ['slack', 'wechat'] }, slack: { has_bot_token: true, has_app_token: true }, wechat: {}, platform_catalog: [...config.platform_catalog, { id: 'wechat', credential_fields: ['bot_token'] }] });
    fireEvent.click(await setup()); await screen.findByTestId('destination');
    expect(mock.api.slackManifest).not.toHaveBeenCalled(); expect(mock.api.slackAuthTest).not.toHaveBeenCalled();
  });
});

// e-Da: the block holds two different kinds of string. `flowError` is the sentence a
// person reads, which is always a bundle key; the disclosure below it is whatever the
// server or the transport said. Reading them apart is what makes "the raw detail is not
// the alert" an assertion rather than a coincidence of concatenation.
const flowError = () => document.querySelector('.onboarding-flow-error p')?.textContent ?? null;
const flowErrorDetail = () => {
  const disclosure = document.querySelector('.onboarding-flow-error details');
  if (!disclosure) return null;
  return (disclosure.textContent ?? '').slice((disclosure.querySelector('summary')?.textContent ?? '').length);
};
const primaryAction = () => document.querySelector('.onboarding-primary-action') as HTMLButtonElement;
const backAction = () => document.querySelector('.onboarding-back-action') as HTMLButtonElement;
/** Nothing that ends setup, and nothing that leaves the screen. */
function expectNoForwardWrite() {
  expect(mock.api.mutateConfig).not.toHaveBeenCalled();
  expect(mock.api.setDefaultVibeAgent).not.toHaveBeenCalled();
  expect(mock.control).not.toHaveBeenCalled();
  expect(screen.queryByTestId('destination')).toBeNull();
}

// XpVZ/XpVc: the prerequisite is persisted state somebody else can change while this
// flow is open, so every case here starts from a config the initial load accepted.
//
// AUTH-SETUP-122, browser half: these cases own the admission rule — what the shell does
// with an answer it could not validate — against controlled responses. The producer half
// (real authentication refusal, the full envelope shape, CSRF-gated persistence, readback)
// is the scenario test the catalog entry names. The two do not compose into the assembled
// browser-to-API journey: that is AUTH-SETUP-123, recorded as partial and owned by
// integrated acceptance, because no harness without a real browser can claim it.
describe('fresh prerequisite boundary', () => {
  it.each([
    ['the saved intent', { model_hub: { enabled: false } }],
    ['the capability', { capabilities: { model_hub: { enabled: false } } }],
  ])('refuses completion when a fresh read says %s is off, while the cached projection still says on', async (_label, off) => {
    const enter = await setup();
    serveFreshOnly(async () => jsonResponse(baseConfig(off)));
    fireEvent.click(enter);
    await waitFor(() => expect(flowError()).toBe(en.onboarding.flow.gatewayRequired));
    // The bypass is the point: `api.getConfig()` would still have answered "enabled".
    expect(await mock.api.getConfig()).toMatchObject({ capabilities: { model_hub: { enabled: true } }, model_hub: { enabled: true } });
    expectNoForwardWrite();
    expect(backAction().hasAttribute('disabled')).toBe(false);
    expect(primaryAction().textContent).toContain(en.common.retry);
  });
  // The fourth column is what the producer said, and every producer that says anything
  // here says it in English whatever language the setup is being read in — so it belongs
  // under the disclosure, never in the sentence. `null` is the honest case where the
  // server offered nothing quotable: then there is no disclosure to open at all.
  it.each([
    ['a body that never says what it had to', async () => jsonResponse({ ...baseConfig(), runtime: undefined }), en.onboarding.connection.readFailed, null],
    ['a body that is not JSON at all', async () => ({ ok: true, status: 200, json: async () => { throw new SyntaxError('Unexpected token <'); } }) as unknown as Response, en.onboarding.connection.readFailed, null],
    ['an HTTP failure that explains itself', async () => jsonResponse({ error: 'config unavailable' }, { ok: false, status: 503 }), en.onboarding.connection.readFailedStatus.replace('{{status}}', '503'), 'config unavailable'],
    ['an HTTP failure that does not', async () => jsonResponse({}, { ok: false, status: 500 }), en.onboarding.connection.readFailedStatus.replace('{{status}}', '500'), null],
    ['a transport that never answered', async () => { throw new Error('network down'); }, en.onboarding.connection.readFailed, 'Error: network down'],
  ])('leaves the prerequisite unknown and offers Retry for %s', async (_label, respond, explanation, detail) => {
    const enter = await setup();
    serveFreshOnly(respond);
    fireEvent.click(enter);
    await waitFor(() => expect(flowError()).toBe(explanation));
    // Unknown is not "off": the gateway copy would be a claim nobody could confirm.
    expect(flowError()).not.toBe(en.onboarding.flow.gatewayRequired);
    // What the producer said is kept, and kept out of the sentence.
    expect(flowErrorDetail()).toBe(detail);
    if (detail) expect(flowError()).not.toContain(detail);
    expectNoForwardWrite();
    expect(backAction().hasAttribute('disabled')).toBe(false);
    expect(primaryAction().textContent).toContain(en.common.retry);
  });
  it('a Retry that reads a healthy config restores ordinary action without completing setup', async () => {
    const enter = await setup();
    serveFreshOnly(async () => { throw new Error('network down'); });
    fireEvent.click(enter);
    await waitFor(() => expect(flowError()).toBe(en.onboarding.connection.readFailed));
    expect(flowErrorDetail()).toBe('Error: network down');
    serveConfig(baseConfig());
    fireEvent.click(screen.getByRole('button', { name: en.common.retry }));
    await waitFor(() => expect(flowError()).toBeNull());
    // Recovering the read is not consent to finish.
    expectNoForwardWrite();
    const enterAgain = await screen.findByRole('button', { name: 'Enter workspace' });
    await waitFor(() => expect(enterAgain.hasAttribute('disabled')).toBe(false));
    fireEvent.click(enterAgain);
    expect(await screen.findByTestId('destination')).toBeTruthy();
    expect(mock.api.mutateConfig).toHaveBeenCalledExactlyOnceWith(FINISH_EN);
    expect(enter).toBe(enterAgain);
  });
  it('an older enabled read settling last cannot revive a newer disabled answer or finish setup', async () => {
    const enter = await setup();
    let releaseEntry!: (value: Response) => void;
    const readsBefore = mock.apiFetch.mock.calls.length;
    serveFreshOnly(() => new Promise<Response>((resolve) => { releaseEntry = resolve; }));
    fireEvent.click(enter);
    await waitFor(() => expect(mock.apiFetch.mock.calls.length).toBe(readsBefore + 1));
    // A language change re-runs the shell's load, which is how a second config read
    // legitimately starts while the completion boundary's first one is still open.
    serveFreshOnly(async () => jsonResponse(baseConfig({ model_hub: { enabled: false } })));
    await act(async () => { await i18n.changeLanguage('zh'); });
    await waitFor(() => expect(flowError()).toBe(en.onboarding.flow.gatewayRequired));
    await act(async () => { releaseEntry(jsonResponse(baseConfig())); });
    expect(flowError()).toBe(en.onboarding.flow.gatewayRequired);
    expectNoForwardWrite();
  });
  it('rereads the prerequisite after the awaited readiness work and before the final writes', async () => {
    const enter = await setup({ stopped: true });
    // The gateway goes off while the Agent listing is in flight. A start is a write
    // against persisted intent, so the listing wait is not permission to start: the
    // next read of the prerequisite has to refuse first.
    mock.api.listVibeAgents.mockImplementation(async () => {
      serveFreshOnly(async () => jsonResponse(baseConfig({ model_hub: { enabled: false } })));
      return { ok: true, default_agent_name: 'missing-codex', agents: [{ name: 'claude-agent', backend: 'claude', enabled: true }] };
    });
    fireEvent.click(enter);
    await waitFor(() => expect(flowError()).toBe(en.onboarding.flow.gatewayRequired));
    expect(mock.control).not.toHaveBeenCalled();
    expect(mock.api.setDefaultVibeAgent).not.toHaveBeenCalled();
    expect(mock.api.mutateConfig).not.toHaveBeenCalled();
    expect(screen.queryByTestId('destination')).toBeNull();
  });

  it('rechecks persisted gateway intent after readiness waits before recovery starts', async () => {
    const enter = await setup({ stopped: true });
    const original = mock.api.getBackendConnection.getMockImplementation()!;
    let withdraw = false;
    mock.api.getBackendConnection.mockImplementation(async (backend) => {
      const value = await original(backend);
      if (!withdraw) {
        withdraw = true;
        serveFreshOnly(async () => jsonResponse(baseConfig({ model_hub: { enabled: false } })));
      }
      return value;
    });
    fireEvent.click(enter);
    await waitFor(() => expect(flowError()).toBe(en.onboarding.flow.gatewayRequired));
    expect(mock.control).not.toHaveBeenCalled();
    expect(mock.api.setDefaultVibeAgent).not.toHaveBeenCalled();
    expect(mock.api.mutateConfig).not.toHaveBeenCalled();
  });
  // The admission the boundary grants is good until the next answer, not for the rest
  // of the operation. Both cases below read an enabled prerequisite, then let a real
  // second read — the language change that re-runs the shell's own load — arrive while
  // the completion is parked on an await it had already been authorised to make.
  const overtaken = [
    ['the gateway went off', async () => jsonResponse(baseConfig({ model_hub: { enabled: false } })), en.onboarding.flow.gatewayRequired],
    ['the prerequisite became unreadable', async () => { throw new Error('network down'); }, en.onboarding.connection.readFailed],
  ] as const;
  it.each(overtaken)('stops before the start it was authorised to make once %s', async (_label, respond, explanation) => {
    const enter = await setup({ stopped: true });
    const answer = mock.api.getBackendConnection.getMockImplementation()!;
    let release!: () => void;
    const held = new Promise<void>((resolve) => { release = resolve; });
    let reads = 0;
    mock.api.getBackendConnection.mockImplementation(async (backend) => { reads++; await held; return answer(backend); });
    fireEvent.click(enter);
    // The readiness reads the completion makes before it may ask for a start.
    await waitFor(() => expect(reads).toBeGreaterThanOrEqual(3));
    serveFreshOnly(respond);
    await act(async () => { await i18n.changeLanguage('zh'); });
    await waitFor(() => expect(flowError()).toBe(explanation));
    await act(async () => { release(); });
    await waitFor(() => expect(primaryAction().textContent).toContain(en.common.retry));
    expectNoForwardWrite();
    // And the stop is a stop, not a dead end: a Retry that reads a healthy config
    // hands the journey back, and the next explicit completion goes through.
    serveConfig(baseConfig());
    fireEvent.click(screen.getByRole('button', { name: en.common.retry }));
    await waitFor(() => expect(flowError()).toBeNull());
    const again = await screen.findByRole('button', { name: 'Enter workspace' });
    await waitFor(() => expect(again.hasAttribute('disabled')).toBe(false));
    fireEvent.click(again);
    expect(await screen.findByTestId('destination')).toBeTruthy();
    expect(mock.control).toHaveBeenCalledExactlyOnceWith('start');
  });
  it.each(overtaken)('stops before finishing setup when %s during the default write', async (_label, respond, explanation) => {
    const enter = await setup();
    let release!: (result: { ok: boolean }) => void;
    mock.api.setDefaultVibeAgent.mockImplementation(() => new Promise((resolve) => { release = resolve; }));
    fireEvent.click(enter);
    await waitFor(() => expect(mock.api.setDefaultVibeAgent).toHaveBeenCalledOnce());
    serveFreshOnly(respond);
    await act(async () => { await i18n.changeLanguage('zh'); });
    await waitFor(() => expect(flowError()).toBe(explanation));
    // The default was already written and stays written; what does not follow from it
    // is the completion it was a step towards.
    await act(async () => { release({ ok: true }); });
    expect(mock.api.mutateConfig).not.toHaveBeenCalled();
    expect(screen.queryByTestId('destination')).toBeNull();
    expect(primaryAction().textContent).toContain(en.common.retry);
  });
  it('an obsolete completion cannot renew its own admission by reading again', async () => {
    const enter = await setup();
    let release!: (agents: unknown) => void;
    mock.api.listVibeAgents.mockImplementation(() => new Promise((resolve) => { release = resolve; }));
    fireEvent.click(enter);
    await waitFor(() => expect(mock.api.listVibeAgents).toHaveBeenCalledOnce());
    const readsBefore = mock.apiFetch.mock.calls.length;
    // The shell's own load takes the region while the listing is parked. The healthy
    // answer it leaves behind is exactly what a re-read would find, so a completion
    // that resumed here would sail through its final check and finish setup.
    await act(async () => { await i18n.changeLanguage('zh'); });
    await waitFor(() => expect(mock.apiFetch.mock.calls.length).toBeGreaterThan(readsBefore));
    const settled = mock.apiFetch.mock.calls.length;
    await act(async () => { release({ ok: true, default_agent_name: 'missing-codex', agents: [{ name: 'claude-agent', backend: 'claude', enabled: true }] }); });
    expect(mock.apiFetch).toHaveBeenCalledTimes(settled);
    expect(mock.api.setDefaultVibeAgent).not.toHaveBeenCalled();
    expect(mock.api.mutateConfig).not.toHaveBeenCalled();
    expect(screen.queryByTestId('destination')).toBeNull();
  });
  it('a completion whose setup surface is gone stops instead of writing into nothing', async () => {
    const enter = await setup();
    let release!: (result: { ok: boolean }) => void;
    mock.api.setDefaultVibeAgent.mockImplementation(() => new Promise((resolve) => { release = resolve; }));
    fireEvent.click(enter);
    await waitFor(() => expect(mock.api.setDefaultVibeAgent).toHaveBeenCalledOnce());
    // The other way the admission ends: the person left the setup route, so there is
    // no shell holding the answer this operation was acting under and no journey for
    // it to finish. What was already written stays written; nothing more follows.
    cleanup();
    await act(async () => { release({ ok: true }); });
    expect(mock.api.mutateConfig).not.toHaveBeenCalled();
  });
});

// XpVU: a screen that is waiting on its own answer holds the shared pair while it
// waits — without pretending separate work is running.
describe('journey navigation ownership', () => {
  it('an ordinary not-yet-ready primary still lets the journey go back', async () => {
    await arriveAtProviders();
    // Only now: the second screen's own admission needs a connection answer, so hanging
    // it from the start would hold the journey before it ever reached the third screen.
    mock.api.getBackendConnection.mockImplementation(() => new Promise(() => {}));
    fireEvent.click(primaryAction());
    await screen.findByRole('button', { name: 'Enter workspace' });
    expect(primaryAction().hasAttribute('disabled')).toBe(true);
    expect(backAction().hasAttribute('disabled')).toBe(false);
    fireEvent.click(backAction());
    await waitFor(() => expect(document.querySelector('[data-setup-screen]')?.getAttribute('data-setup-screen')).toBe('providers'));
  });
});

// C2/D11: the journey is three screens, and the middle one is where the controller is
// made answerable. These cases own that edge — when it happens, how often, and what a
// failure leaves on screen — from the assembled Wizard rather than from the sequence
// module, which cannot say anything about when a React tree calls it.
describe('the registered journey', () => {
  const screenId = () => document.querySelector('[data-setup-screen]')?.getAttribute('data-setup-screen');
  const seeds = () => mock.apiFetch.mock.calls.filter(([, init]) => (init as RequestInit | undefined)?.method === 'POST');
  const gateway = () => document.querySelector('.setup-gateway')!;

  it('AUTH-SETUP-126: a completion refusal refreshes sources without leaving assistants', async () => {
    const enter = await setup();
    // Another client removes the source after the assistant screen's read. The
    // fresh completion gate sees that its route cannot run, while this screen
    // still holds the earlier connected source until it asks again.
    mock.models.listAgents.mockResolvedValue([]);
    let confirmSources!: (sources: Source[]) => void;
    mock.models.listSources.mockReturnValue(new Promise<Source[]>((resolve) => { confirmSources = resolve; }));
    const priorReads = mock.models.listSources.mock.calls.length;
    fireEvent.click(enter);
    const error = await screen.findByRole('alert');
    expect(error.textContent).toContain(en.onboarding.connection.modelUnavailable);
    await waitFor(() => expect(mock.models.listSources.mock.calls.length).toBeGreaterThan(priorReads));
    expect(screenId()).toBe('assistants');
    expect(primaryAction().hasAttribute('disabled')).toBe(true);
    expect(within(error).getByRole('button', { name: 'Retry' }).hasAttribute('disabled')).toBe(true);
    expectNoForwardWrite();

    await act(async () => confirmSources([]));
    const recover = await screen.findByRole('button', { name: 'Add a provider' });
    expect(primaryAction().hasAttribute('disabled')).toBe(true);
    expect(within(error).getByRole('button', { name: 'Retry' }).hasAttribute('disabled')).toBe(true);
    fireEvent.click(recover);
    await waitFor(() => expect(screenId()).toBe('providers'));
    await waitFor(() => expect(primaryAction().textContent).toContain(en.onboarding.providers.actionAdd));
    fireEvent.click(primaryAction());
    expect(await screen.findByRole('dialog')).toBeTruthy();
    expectNoForwardWrite();
  });

  it('AUTH-SETUP-126: source recovery cannot reuse the previous visit while inventory readback is pending', async () => {
    await arriveAtProviders();
    mock.models.listSources.mockResolvedValue([]);
    mock.api.getBackendConnection.mockImplementation(async (backend) => ({
      ok: true, backend, enabled: true, installed: true, auth: 'api_key',
      application: 'applied', ready: true, entry_eligible: true, supply_mode: 'direct',
    }));
    fireEvent.click(primaryAction());
    const recover = await screen.findByRole('button', { name: 'Add a provider' });
    expect(primaryAction().hasAttribute('disabled')).toBe(true);
    fireEvent.click(primaryAction());
    expect(screenId()).toBe('assistants');
    expect(mock.api.mutateConfig).not.toHaveBeenCalled();

    let confirmSources!: (sources: Source[]) => void;
    mock.models.listSources.mockReturnValue(new Promise<Source[]>((resolve) => { confirmSources = resolve; }));
    const runtimeReads = mock.models.getRuntimeStatus.mock.calls.length;
    fireEvent.click(recover);
    await waitFor(() => expect(screenId()).toBe('providers'));
    await waitFor(() => expect(mock.models.getRuntimeStatus.mock.calls.length).toBeGreaterThan(runtimeReads));
    expect(primaryAction().hasAttribute('disabled')).toBe(true);
    fireEvent.click(primaryAction());
    expect(screenId()).toBe('providers');

    await act(async () => confirmSources([]));
    await waitFor(() => expect(primaryAction().textContent).toContain(en.onboarding.providers.actionAdd));
    expect(primaryAction().hasAttribute('disabled')).toBe(false);
    fireEvent.click(primaryAction());
    expect(await screen.findByRole('dialog')).toBeTruthy();
    expect(screenId()).toBe('providers');
  });

  it('AUTH-SETUP-126: requires source readback before the shell can continue to assistants', async () => {
    serveConfig(baseConfig({ agent_supply_blocks: { vibey: 'no_source' } }));
    serveBuiltinOnly();
    mock.models.listSources.mockResolvedValue([]);
    mount();
    fireEvent.click(await screen.findByRole('button', { name: 'Get started' }));
    await waitFor(() => expect(primaryAction().textContent).toContain(en.onboarding.providers.actionAdd));
    await waitFor(() => expect(primaryAction().hasAttribute('disabled')).toBe(false));
    expect(screen.queryByRole('button', { name: 'Continue to assistants' })).toBeNull();
    fireEvent.click(primaryAction());
    const dialog = await screen.findByRole('dialog');
    expect(screenId()).toBe('providers');
    expect(mock.api.mutateConfig).not.toHaveBeenCalled();

    fireEvent.click(within(dialog).getByRole('button', { name: 'API Key' }));
    fireEvent.change(within(dialog).getByLabelText('Base URL'), { target: { value: 'https://fixture.example/v1' } });
    fireEvent.change(within(dialog).getByLabelText('API key'), { target: { value: 'sk-fixture' } });
    let confirmSources!: (sources: Source[]) => void;
    const readback = new Promise<Source[]>((resolve) => { confirmSources = resolve; });
    mock.models.createApiKeySource.mockImplementation(async () => {
      mock.models.listSources.mockReturnValue(readback);
      return { source: HUB_SOURCE, added_to: [], adopted_by: [] };
    });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Add' }));
    await waitFor(() => expect(mock.models.createApiKeySource).toHaveBeenCalledOnce());
    expect(screenId()).toBe('providers');
    await waitFor(() => expect(primaryAction().hasAttribute('disabled')).toBe(true));
    fireEvent.click(primaryAction());
    expect(screenId()).toBe('providers');

    await act(async () => {
      mock.models.listSources.mockResolvedValue([HUB_SOURCE]);
      confirmSources([HUB_SOURCE]);
    });
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await waitFor(() => expect(primaryAction().textContent).toContain(en.onboarding.providers.actionContinue));
    expect(primaryAction().hasAttribute('disabled')).toBe(false);
    expect(screenId()).toBe('providers');
    // The write changed the server, but the Wizard and cached API still hold no_source.
    // Hold the fresh response to prove entry waits for it, then clears only that block.
    let confirmConfig!: (response: Response) => void;
    const configRead = vi.fn(() => new Promise<Response>((resolve) => { confirmConfig = resolve; }));
    serveFreshOnly(configRead);
    fireEvent.click(primaryAction());
    await waitFor(() => expect(screenId()).toBe('assistants'));
    await waitFor(() => expect(configRead).toHaveBeenCalledOnce());
    expect(primaryAction().hasAttribute('disabled')).toBe(true);
    expect(mock.apiFetch.mock.calls.at(-1)).toEqual(['/api/config', { cache: 'no-store' }]);
    await act(async () => {
      serveFreshOnly(async () => jsonResponse(baseConfig({ agent_supply_blocks: {} })));
      confirmConfig(jsonResponse(baseConfig({ agent_supply_blocks: {} })));
    });
    const vibey = within(document.querySelector('.onboarding-assistant[data-backend="vibey"]') as HTMLElement);
    await waitFor(() => expect(vibey.queryByText(en.onboarding.setup.noteNoSource.replace('{{name}}', 'Vibey'))).toBeNull());
    expect(await vibey.findByText('gpt-5.6-sol')).toBeTruthy();
    expect(vibey.getByText(en.onboarding.setup.noteEnabled)).toBeTruthy();
    await waitFor(() => expect(primaryAction().hasAttribute('disabled')).toBe(false));
    fireEvent.click(primaryAction());
    expect(await screen.findByTestId('destination')).toBeTruthy();
  });

  it.each([
    ['no_source', 'noteNoSource', {}],
    ['gateway_off', 'noteGatewayOff', { model_hub: { enabled: false } }],
    ['hub_disabled', 'noteHubDisabled', { capabilities: { model_hub: { enabled: false } } }],
  ] as const)('AUTH-SETUP-126: arrival preserves the current server block %s', async (block, note, prerequisite) => {
    serveBuiltinOnly();
    await arriveAtProviders();
    mock.models.listSources.mockResolvedValue([]);
    const configRead = vi.fn(async () => jsonResponse(baseConfig({
      ...prerequisite, agent_supply_blocks: { vibey: block },
    })));
    serveFreshOnly(configRead);
    fireEvent.click(primaryAction());
    await waitFor(() => expect(configRead).toHaveBeenCalledOnce());
    const vibey = within(document.querySelector('.onboarding-assistant[data-backend="vibey"]') as HTMLElement);
    expect(await vibey.findByText(en.onboarding.setup[note].replace('{{name}}', 'Vibey'))).toBeTruthy();
    if (block === 'no_source') expect(primaryAction().hasAttribute('disabled')).toBe(true);
    else expect(primaryAction().textContent).toContain(en.common.retry);
    expectNoForwardWrite();
  });

  it('establishes the controller on arrival at the second screen, never on mount', async () => {
    mount();
    const start = await screen.findByRole('button', { name: 'Get started' });
    // Nothing is seeded or started for somebody who has not asked to go anywhere yet.
    expect(seeds()).toHaveLength(0);
    expect(mock.models.getRuntimeStatus).not.toHaveBeenCalled();

    fireEvent.click(start);
    await waitFor(() => expect(screenId()).toBe('providers'));
    await waitFor(() => expect(mock.models.getRuntimeStatus).toHaveBeenCalledOnce());
    expect(seeds()).toHaveLength(1);
    expect(seeds()[0][1]).toMatchObject({ method: 'POST', body: '{}' });
    // The readback is the next call and is uncached: the seed cleared no projection,
    // so a cached read here would describe the world before the write.
    const seedIndex = mock.apiFetch.mock.calls.indexOf(seeds()[0]);
    expect((mock.apiFetch.mock.calls[seedIndex + 1]?.[1] as RequestInit | undefined)?.cache).toBe('no-store');
    expect(mock.api.getBackendConnection).toHaveBeenCalledWith('claude');
    await waitFor(() => expect(primaryAction().textContent).toContain(en.onboarding.providers.actionContinue));
    await waitFor(() => expect(primaryAction().hasAttribute('disabled')).toBe(false));
  });

  it('keeps the second screen on the way back without re-establishing anything', async () => {
    await arriveAtProviders();
    fireEvent.click(primaryAction());
    const enter = await screen.findByRole('button', { name: 'Enter workspace' });
    await waitFor(() => expect(enter.hasAttribute('disabled')).toBe(false));

    const sourcesBeforeReturn = mock.models.listSources.mock.calls.length;
    const runtimeBeforeReturn = mock.models.getRuntimeStatus.mock.calls.length;
    fireEvent.click(backAction());
    await waitFor(() => expect(screenId()).toBe('providers'));
    // Establishing once is not observing once: coming back must show the machine as
    // it is now. What does not repeat is the write that made the controller answerable.
    await waitFor(() => expect(primaryAction().textContent).toContain(en.onboarding.providers.actionContinue));
    expect(seeds()).toHaveLength(1);
    expect(mock.models.getRuntimeStatus.mock.calls.length).toBeGreaterThan(runtimeBeforeReturn);
    expect(mock.models.listSources.mock.calls.length).toBeGreaterThan(sourcesBeforeReturn);
    expect(mock.control).not.toHaveBeenCalled();
    await waitFor(() => expect(primaryAction().hasAttribute('disabled')).toBe(false));

    fireEvent.click(primaryAction());
    await waitFor(() => expect(screenId()).toBe('assistants'));
    expect(seeds()).toHaveLength(1);
    const again = await screen.findByRole('button', { name: 'Enter workspace' });
    await waitFor(() => expect(again.hasAttribute('disabled')).toBe(false));
    fireEvent.click(again);
    expect(await screen.findByTestId('destination')).toBeTruthy();
  });

  it('makes current source supply usable once its own controller bootstrap succeeds', async () => {
    // Isolated against a real Wizard: the first supply read can fail while the
    // controller is still stopped, and after D11 brings IPC up the screen has to
    // take one current read — not stay on Retry for a world that no longer exists.
    running = false;
    const observedRunning: boolean[] = [];
    mock.models.listSources.mockImplementation(async () => {
      observedRunning.push(running);
      if (!running) throw new Error('controller unavailable');
      return [HUB_SOURCE];
    });
    mount();
    fireEvent.click(await screen.findByRole('button', { name: 'Get started' }));
    await waitFor(() => expect(mock.models.getRuntimeStatus).toHaveBeenCalled());
    expect(running).toBe(true);
    await waitFor(() => expect(primaryAction().textContent).toContain(en.onboarding.providers.actionContinue));
    expect(observedRunning).toContain(true);
    expect(primaryAction().hasAttribute('disabled')).toBe(false);
  });

  it('holds the journey on a failed establishment, and its own Retry gives it back', async () => {
    mock.models.getRuntimeStatus.mockRejectedValueOnce(new Error('runtime unreadable'));
    let releaseSources!: (sources: Source[]) => void;
    mock.models.listSources.mockReturnValue(new Promise<Source[]>((resolve) => { releaseSources = resolve; }));
    mount();
    fireEvent.click(await screen.findByRole('button', { name: 'Get started' }));
    await waitFor(() => expect(gateway().getAttribute('data-state')).toBe('failed'));
    // The shell's read failed, not an attempt this screen made — so the card names no
    // step, and the one Retry on screen is the card's rather than the footer's.
    expect(gateway().hasAttribute('data-failed-step')).toBe(false);
    expect(flowError()).toBeNull();
    // Runtime failure does not settle the independent inventory read. Keep that
    // boundary controlled so the assertion cannot race its source response in CI.
    expect(primaryAction().textContent).toContain(en.onboarding.providers.actionChecking);
    expect(primaryAction().hasAttribute('disabled')).toBe(true);
    await act(async () => releaseSources([HUB_SOURCE]));
    await waitFor(() => expect(primaryAction().textContent).toContain(en.onboarding.providers.actionContinue));
    expect(primaryAction().hasAttribute('disabled')).toBe(true);
    const retry = gateway().querySelector('.setup-gateway-retry') as HTMLButtonElement;
    expect(retry.textContent).toContain(en.common.retry);
    expect(screenId()).toBe('providers');
    expectNoForwardWrite();

    // An explicit retry is the one thing that may seed again: the first attempt's write
    // was acknowledged, and only a person asking re-runs the sequence that made it.
    fireEvent.click(retry);
    await waitFor(() => expect(gateway().getAttribute('data-state')).toBe('running'));
    expect(seeds()).toHaveLength(2);
    await waitFor(() => expect(primaryAction().hasAttribute('disabled')).toBe(false));
    fireEvent.click(primaryAction());
    const enter = await screen.findByRole('button', { name: 'Enter workspace' });
    await waitFor(() => expect(enter.hasAttribute('disabled')).toBe(false));
    fireEvent.click(enter);
    expect(await screen.findByTestId('destination')).toBeTruthy();
  });
});

describe('AUTH-SETUP-161 set up later', () => {
  /** A machine with nothing to add yet: no source, the Hub up. */
  async function arriveWithNothing() {
    mock.models.listSources.mockResolvedValue([]);
    mount();
    fireEvent.click(await screen.findByRole('button', { name: 'Get started' }));
    await waitFor(() => expect(primaryAction().textContent).toContain(en.onboarding.providers.actionAdd));
    return screen.findByRole('button', { name: en.onboarding.providers.later });
  }

  it('AUTH-SETUP-161 finishes setup without a provider and lands home, choosing nothing about supply', async () => {
    const later = await arriveWithNothing();
    const gateReads = mock.api.listVibeAgents.mock.calls.length;
    fireEvent.click(later);

    expect(await screen.findByTestId('destination')).toBeTruthy();
    expect(mock.api.mutateConfig).toHaveBeenCalledExactlyOnceWith(FINISH_EN);
    // No entry gate, no default Agent: with no provider there is nothing to judge or pick,
    // and the home's Getting started is what leads back to a model.
    expect(mock.api.setDefaultVibeAgent).not.toHaveBeenCalled();
    expect(mock.api.listVibeAgents.mock.calls.length).toBe(gateReads);
    expect(mock.control).not.toHaveBeenCalled();
  });

  it('saves the language the setup was read in as the instance language', async () => {
    // A Chinese reader (detected as zh-CN), or anyone who picked 中文 on the setup screens.
    i18n.addResourceBundle('zh', 'translation', en);
    await act(async () => { await i18n.changeLanguage('zh-CN'); });
    try {
      const later = await arriveWithNothing();
      fireEvent.click(later);

      expect(await screen.findByTestId('destination')).toBeTruthy();
      expect(mock.api.mutateConfig).toHaveBeenCalledExactlyOnceWith([
        { kind: 'set', path: ['setup_completed'], value: true },
        { kind: 'set', path: ['language'], value: 'zh' },
      ]);
    } finally {
      await act(async () => { await i18n.changeLanguage('en'); });
      i18n.removeResourceBundle('zh', 'translation');
    }
  });

  it('saves a language picked as setup finishes, not the one the screen was drawn in', async () => {
    i18n.addResourceBundle('zh', 'translation', en);
    try {
      const later = await arriveWithNothing();
      // The pick and the click land before the screen re-renders: the handler still
      // holds the English render's `i18n`.
      await act(async () => {
        void selectLanguage(i18n, 'zh');
        fireEvent.click(later);
      });

      expect(await screen.findByTestId('destination')).toBeTruthy();
      const finish = mock.api.mutateConfig.mock.calls
        .map(([mutations]) => mutations)
        .find((mutations) => mutations.some((m: { path: string[] }) => m.path[0] === 'setup_completed'));
      expect(finish).toEqual([
        { kind: 'set', path: ['setup_completed'], value: true },
        { kind: 'set', path: ['language'], value: 'zh' },
      ]);
    } finally {
      await act(async () => { await i18n.changeLanguage('en'); });
      i18n.removeResourceBundle('zh', 'translation');
    }
  });

  it('AUTH-SETUP-161 stays in setup and says so when the finish cannot be confirmed', async () => {
    const later = await arriveWithNothing();
    // The write answers, but the config read afterwards does not say setup is finished.
    mock.api.mutateConfig.mockResolvedValue({});
    fireEvent.click(later);

    expect((await screen.findByRole('alert')).textContent).toContain(en.onboarding.flow.completionUnconfirmed);
    expect(screen.queryByTestId('destination')).toBeNull();
  });

  it('AUTH-SETUP-161 is not offered once a provider is there to continue with', async () => {
    await arriveAtProviders();
    expect(screen.queryByRole('button', { name: en.onboarding.providers.later })).toBeNull();
  });
});

// Existing completion tests end at the router. This protects the new handoff boundary:
// both exits must confirm the persisted write before presenting native account UI.
describe('AUTH-SETUP-170 Desktop completion handoff', () => {
  const seeds = () => mock.apiFetch.mock.calls.filter(([, init]) => (init as RequestInit | undefined)?.method === 'POST');
  function desktop(kind: 'local' | 'remote' = 'local') {
    vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_VERSION__', 1);
    vi.stubGlobal('__AVIBE_DESKTOP_CLIENT_STATE__', {
      version: 1, revision: 1, generation: 1, account: { status: 'signed_out', identity: null },
      connection: { status: kind === 'local' ? 'local' : 'remote_connected', committed: { kind, name: 'Fixture', instance_id: null }, pending: null },
      local: { name: 'Fixture', remote_access: 'off' }, desktop: { version: 'fixture', update: { phase: 'idle' } }, remote_auxiliary: 'local',
    });
  }
  it.each(['normal', 'later'] as const)('hands off %s only after confirmed completion and never seeds twice', async (exit) => {
    desktop();
    let button: HTMLElement;
    if (exit === 'normal') button = await setup();
    else {
      mock.models.listSources.mockResolvedValue([]); mount();
      fireEvent.click(await screen.findByRole('button', { name: 'Get started' }));
      button = await screen.findByRole('button', { name: en.onboarding.providers.later });
    }
    // The provider button can render before the initial async seed request.
    // Snapshot only after that request, so it cannot look like a completion reseed.
    await waitFor(() => expect(seeds()).toHaveLength(1));
    const seedCount = seeds().length;
    let confirmRead!: (response: Response) => void;
    mock.api.mutateConfig.mockImplementation(async (mutations) => {
      persistConfig(mutations);
      serveFreshOnly(() => new Promise<Response>((resolve) => { confirmRead = resolve; }));
      return {};
    });
    fireEvent.click(button); fireEvent.click(button);
    await waitFor(() => expect(confirmRead).toBeDefined());
    expect(mock.presentDesktop).not.toHaveBeenCalled();
    await act(async () => confirmRead(jsonResponse({ ...served, setup_completed: true })));
    expect(await screen.findByTestId('destination')).toBeTruthy();
    expect(mock.presentDesktop).toHaveBeenCalledExactlyOnceWith('setup-complete');
    expect(mock.api.mutateConfig).toHaveBeenCalledExactlyOnceWith(FINISH_EN);
    expect(seeds()).toHaveLength(seedCount);
  });
  it('AUTH-SETUP-975 from the first page of Setup the Desktop asks its shell to turn on remote access, and goes on to Devices once bound', async () => {
    desktop();
    mock.api.remoteAccessStatus.mockResolvedValue({ ok: true, enabled: false, paired: false, running: false });
    const status = vi.spyOn(devicesApi, 'status').mockResolvedValue({ ok: true, enabled: false, paired: false, running: false } as never);
    const claim = vi.spyOn(devicesApi, 'startClaim');
    const Where = () => <output data-testid="where">{useLocation().pathname}</output>;
    // The shell's side: it looks where the request comes from, by the pages both sides agreed on,
    // and its answer never comes within the press itself.
    const shell = { otherWindowInFront: true, opened: 0 };
    const assign = vi.fn(() => {
      if (shell.otherWindowInFront || !Object.values(contract.pages).includes(screen.getByTestId('where').textContent ?? '')) setTimeout(() => act(() => { window.dispatchEvent(new Event(contract.refusedEvent)); }));
      else shell.opened += 1;
    });
    vi.stubGlobal('location', { ...window.location, assign });
    mock.models.listSources.mockResolvedValue([]);
    render(<MemoryRouter initialEntries={['/setup']}><I18nextProvider i18n={i18n}><Where /><Routes>
      <Route path="/setup" element={<Wizard />} /><Route path="/setup/remote-access" element={<SetupRemoteAccess />} />
      <Route path="/settings/remote-access" element={<div data-testid="devices" />} />
      <Route path="/" element={<Destination />} /></Routes></I18nextProvider></MemoryRouter>);
    fireEvent.click(await screen.findByRole('button', { name: 'Get started' }));
    fireEvent.click(await screen.findByRole('button', { name: en.onboarding.providers.later }));
    const turnOn = await screen.findByRole('button', { name: en.devices.reach.turnOn }) as HTMLButtonElement;
    expect(mock.presentDesktop).not.toHaveBeenCalled();

    fireEvent.click(turnOn);
    expect((await screen.findByRole('alert')).textContent).toBe(en.devices.reach.dialogNotOpened);
    expect(turnOn.disabled).toBe(false);

    shell.otherWindowInFront = false;
    fireEvent.click(turnOn);
    // The shell's claim dialog, not avibe.bot: only the locale goes with it; asked once.
    expect(assign).toHaveBeenLastCalledWith('avibe://desktop/claim?locale=en');
    expect(shell.opened).toBe(1);
    expect(screen.queryByRole('alert')).toBeNull();
    expect(turnOn.disabled).toBe(true);
    fireEvent.click(turnOn);
    expect(assign).toHaveBeenCalledTimes(2);
    expect(claim).not.toHaveBeenCalled();

    // The dialog bound this computer and gives the page back.
    status.mockResolvedValue({ ok: true, enabled: true, paired: true, running: true } as never);
    const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden');
    act(() => { document.dispatchEvent(new Event('visibilitychange')); });
    visibility.mockReturnValue('visible');
    vi.spyOn(document, 'hasFocus').mockReturnValue(true);
    act(() => { document.dispatchEvent(new Event('visibilitychange')); });
    expect(await screen.findByTestId('devices')).toBeTruthy();
    expect(mock.api.mutateConfig).toHaveBeenCalledExactlyOnceWith(FINISH_EN);
  });
  it('keeps a remote Runtime completion local to that Runtime', async () => {
    desktop('remote'); fireEvent.click(await setup());
    expect(await screen.findByTestId('destination')).toBeTruthy();
    expect(mock.presentDesktop).not.toHaveBeenCalled();
  });
});

// The optional step after Setup: setup is complete before it is offered, it is offered only where
// turning remote access on can work from here, and neither leaving it nor using it re-enters
// initialization. The claim itself, on the server side, is AUTH-SETUP-914.
describe('AUTH-SETUP-916 the optional remote-access step after Setup', () => {
  function mountJourney() {
    return render(
      <MemoryRouter initialEntries={['/setup']}>
        <I18nextProvider i18n={i18n}>
          <Routes>
            <Route path="/setup" element={<Wizard />} />
            <Route path="/setup/remote-access" element={<SetupRemoteAccess />} />
            <Route path="/settings/remote-access" element={<div data-testid="devices" />} />
            <Route path="/" element={<Destination />} />
          </Routes>
        </I18nextProvider>
      </MemoryRouter>,
    );
  }
  /** Finish Setup the short way (no provider yet); what follows it is the same for every way. */
  async function finishSetup() {
    mock.models.listSources.mockResolvedValue([]);
    mountJourney();
    fireEvent.click(await screen.findByRole('button', { name: 'Get started' }));
    await waitFor(() => expect(primaryAction().textContent).toContain(en.onboarding.providers.actionAdd));
    fireEvent.click(await screen.findByRole('button', { name: en.onboarding.providers.later }));
  }
  const unbound = { ok: true, enabled: false, paired: false, running: false };

  it('AUTH-SETUP-916 offers remote access only after setup is complete, and skipping lands home without re-entering setup', async () => {
    mock.api.remoteAccessStatus.mockResolvedValue(unbound);
    vi.spyOn(devicesApi, 'status').mockResolvedValue(unbound as never);
    const claim = vi.spyOn(devicesApi, 'startClaim');
    await finishSetup();

    const turnOn = await screen.findByRole('button', { name: en.devices.reach.turnOn });
    // Completion was written, once, before the step was shown.
    expect(mock.api.mutateConfig).toHaveBeenCalledExactlyOnceWith(FINISH_EN);
    expect(turnOn).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: en.devices.setup.skip }));

    expect(await screen.findByTestId('destination')).toBeTruthy();
    expect(mock.api.mutateConfig).toHaveBeenCalledTimes(1);
    expect(claim).not.toHaveBeenCalled();
    expect(screen.queryByRole('button', { name: 'Get started' })).toBeNull();
  });

  it('AUTH-SETUP-916 turns remote access on with the claim the instance issued, and comes back to Devices', async () => {
    mock.api.remoteAccessStatus.mockResolvedValue(unbound);
    vi.spyOn(devicesApi, 'status').mockResolvedValue(unbound as never);
    vi.spyOn(devicesApi, 'claim').mockResolvedValue({ state: 'pending' });
    const claim = vi.spyOn(devicesApi, 'startClaim').mockResolvedValue({
      claimId: 'claim-setup', action: 'https://avibe.bot/api/v1/claims/redirect-entry', method: 'POST',
      fields: { user_code: 'CODE-FROM-INSTANCE', redirect_state: 'STATE-FROM-INSTANCE' }, referrerPolicy: 'strict-origin',
    });
    let sent: Record<string, string> | null = null;
    vi.spyOn(HTMLFormElement.prototype, 'submit').mockImplementation(function submit(this: HTMLFormElement) {
      sent = Object.fromEntries(Array.from(this.querySelectorAll('input')).map((input) => [input.name, input.value]));
    });
    await finishSetup();

    fireEvent.click(await screen.findByRole('button', { name: en.devices.reach.turnOn }));
    await waitFor(() => expect(sent).toEqual({ user_code: 'CODE-FROM-INSTANCE', redirect_state: 'STATE-FROM-INSTANCE' }));
    expect(claim).toHaveBeenCalledExactlyOnceWith('en');
    expect(readClaimMarker()).toMatchObject({ kind: 'claim', id: 'claim-setup' });
    // The open request is followed on the Devices page, where the return from avibe.bot lands too.
    expect(await screen.findByTestId('devices')).toBeTruthy();
    expect(mock.api.mutateConfig).toHaveBeenCalledTimes(1);
    window.sessionStorage.clear();
  });

  it.each([
    ['a bound instance', { paired: true }, false],
    ['a remote session', { paired: false }, true],
  ])('AUTH-SETUP-916 goes straight home on %s', async (_name, status, remote) => {
    mock.remote = remote;
    mock.api.remoteAccessStatus.mockResolvedValue({ ok: true, ...status });
    await finishSetup();
    expect(await screen.findByTestId('destination')).toBeTruthy();
    expect(screen.queryByRole('button', { name: en.devices.reach.turnOn })).toBeNull();
  });

  it('AUTH-SETUP-916 goes straight home when the status cannot be read', async () => {
    // A lost answer is waited for, unless the caller says that it is a failure (lib/unansweredReads).
    mock.api.remoteAccessStatus.mockImplementation((opts?: { unanswered?: 'fail' }) => (
      opts?.unanswered === 'fail' ? Promise.reject(new Error('offline')) : new Promise(() => {})
    ));
    await finishSetup();
    expect(await screen.findByTestId('destination')).toBeTruthy();
    expect(mock.api.mutateConfig).toHaveBeenCalledExactlyOnceWith(FINISH_EN);
  });
});
