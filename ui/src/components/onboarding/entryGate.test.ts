import { describe, expect, it, vi } from 'vitest';
import type { BackendConnectionState, VibeAgentBrief } from '../../context/ApiContext';
import { CONTRACT_VERSION, type AgentSupply, type RuntimeDependency } from '../settings/models/types';
import {
  admitEntry,
  chooseEntryDefault,
  configuredCliPath,
  entryCandidates,
  readEntryEvidence,
  type EntryEvidence,
  type EntryGateDeps,
} from './entryGate';
import type { AgentBackendId } from '@/lib/agentBackends';
import { SETUP_LINEUP } from './collaborationTimeline';

const RUNTIME_OK: RuntimeDependency = {
  contract_version: CONTRACT_VERSION,
  manifest: { name: 'cliproxyapi', resolution: 'resolved', version: '1.0.0', source_sha: 'sha', assets: [] },
  status: { verified: true, health: 'ok' },
};

const CLAUDE: VibeAgentBrief = {
  id: 'cl-1', name: 'claude-agent', backend: 'claude', display_name: 'claude-agent',
  description: null, model: null, reasoning_effort: null, enabled: true, archived: false,
  archived_at: null, source: 'file', updated_at: '',
};

const claudeSupply = (overrides: Partial<AgentSupply> = {}): AgentSupply => ({
  backend: 'claude', cli_present: true, mode: 'hub', menu_kind: 'fixed',
  named_agents: [{ name: 'claude-agent', effective_model_id: 'openai/gpt-5.6-sol', supply_status: 'ok' }],
  ...overrides,
});

const NO_CLI = { claude: false, codex: false, opencode: false, antigravity: false };

const VIBEY: VibeAgentBrief = { ...CLAUDE, id: 'vb-1', name: 'vibey', backend: 'vibey', display_name: 'vibey' };
const vibeySupply = (overrides: Partial<AgentSupply> = {}): AgentSupply => ({
  backend: 'vibey', cli_present: false, mode: 'hub', menu_kind: 'fixed',
  named_agents: [{ name: 'vibey', effective_model_id: 'gpt-5.6-sol', supply_status: 'ok' }],
  ...overrides,
});

const connection = (
  backend: AgentBackendId,
  overrides: Partial<BackendConnectionState> = {},
): BackendConnectionState => ({
  ok: true, backend, enabled: true, installed: true, auth: 'none', ready: false,
  entry_eligible: false, application: 'stopped', ...overrides,
});

const applied = (backend: AgentBackendId, overrides: Partial<BackendConnectionState> = {}) =>
  connection(backend, { ready: true, entry_eligible: true, application: 'applied', ...overrides });

const evidence = (overrides: Partial<EntryEvidence> = {}): EntryEvidence => ({
  agentsRead: true,
  agents: [CLAUDE],
  defaultAgentName: null,
  targets: [],
  connections: [connection('claude', { ready: true, entry_eligible: true, application: 'applied' })],
  suppliesRead: true,
  supplies: [claudeSupply()],
  runtime: RUNTIME_OK,
  cliHealthy: { claude: true, codex: false, opencode: false, antigravity: false },
  ...overrides,
});

const ipcDown = () => Promise.reject(new Error('engine_down: controller socket absent'));

const deps = (overrides: Partial<EntryGateDeps> = {}): EntryGateDeps => ({
  agentReads: { refresh: vi.fn(async () => ({ kind: 'current' as const, value: [claudeSupply()] })), read: vi.fn(), readValue: vi.fn(), invalidate: vi.fn() },
  getRuntimeStatus: vi.fn(async () => RUNTIME_OK),
  getBackendConnection: vi.fn(async (backend) => connection(backend, { application: 'applied', ready: true, entry_eligible: true })),
  listAgents: vi.fn(async () => ({ ok: true, agents: [CLAUDE], default_agent_name: null })),
  getVibeAgent: vi.fn(async () => ({ ok: false, agent: null as never, default_agent_name: null })),
  detectCli: vi.fn(async (binary: string) => ({ found: true, status: 'ok' as const, path: binary })),
  ...overrides,
});

describe('CLI health admission', () => {
  it('does not admit a present but broken CLI even when other owners report ready', async () => {
    const gate = deps({ detectCli: vi.fn(async () => ({ found: true, path: '/fixture/claude', status: 'broken' as const })) });
    const read = await readEntryEvidence(gate, { config: { agents: { claude: { cli_path: '/fixture/claude' } } } });
    expect(read!.cliHealthy.claude).toBe(false);
    expect(entryCandidates(read!)).toEqual([]);
    expect(admitEntry(read!).kind).toBe('refused');
    expect(gate.detectCli).toHaveBeenCalledWith('/fixture/claude', 'claude');
  });
});

describe('B2 stopped recovery independent of IPC', () => {
  it('retains a confirmed stopped controller recovery when IPC supply is unavailable', async () => {
    const gate = deps({
      agentReads: { refresh: vi.fn(ipcDown), read: vi.fn(), readValue: vi.fn(), invalidate: vi.fn() },
      getRuntimeStatus: vi.fn(ipcDown),
      getBackendConnection: vi.fn(async (backend) => connection(backend, {
        enabled: true, installed: true, ready: false, entry_eligible: true, application: 'stopped',
      })),
      listAgents: vi.fn(async () => ({ ok: true, agents: [], default_agent_name: null })),
    });
    const read = await readEntryEvidence(gate);
    expect(read).not.toBeNull();
    expect(read!.suppliesRead).toBe(false);
    expect(read!.runtime).toBeNull();
    expect(read!.connections).toHaveLength(SETUP_LINEUP.length);
    expect(admitEntry(read!)).toMatchObject({ kind: 'refused', startable: true });
    expect(entryCandidates(read!)).toEqual([]);
  });

  it('is startable without entry_eligible or any listed assistant', async () => {
    const gate = deps({
      agentReads: { refresh: vi.fn(ipcDown), read: vi.fn(), readValue: vi.fn(), invalidate: vi.fn() },
      getRuntimeStatus: vi.fn(ipcDown),
      getBackendConnection: vi.fn(async (backend) => connection(backend, {
        ready: false, entry_eligible: false, application: 'stopped',
      })),
      listAgents: vi.fn(async () => ({ ok: true, agents: [], default_agent_name: null })),
    });
    const read = await readEntryEvidence(gate);
    expect(admitEntry(read!)).toMatchObject({ kind: 'refused', startable: true });
  });

  it.each(['unknown', 'failed', 'draining'] as const)('does not treat %s as start permission', async (application) => {
    const gate = deps({
      agentReads: { refresh: vi.fn(ipcDown), read: vi.fn(), readValue: vi.fn(), invalidate: vi.fn() },
      getRuntimeStatus: vi.fn(ipcDown),
      getBackendConnection: vi.fn(async (backend) => connection(backend, {
        ready: false, entry_eligible: true, application,
      })),
    });
    const read = await readEntryEvidence(gate);
    expect(admitEntry(read!)).toMatchObject({ kind: 'refused', startable: false });
  });

  it('does not admit unread supply even when connections look applied', () => {
    expect(admitEntry(evidence({ suppliesRead: false, supplies: [] }))).toMatchObject({
      kind: 'refused', startable: false,
    });
    expect(admitEntry(evidence({ runtime: null }))).toMatchObject({ kind: 'refused', startable: false });
  });

  it('holds when the shared refresh is stale', async () => {
    const gate = deps({
      agentReads: { refresh: vi.fn(async () => ({ kind: 'stale' as const })), read: vi.fn(), readValue: vi.fn(), invalidate: vi.fn() },
    });
    expect(await readEntryEvidence(gate)).toBeNull();
  });
});

describe('C4 configured-path CLI evidence', () => {
  it('reads a persisted cli_path and falls back to the backend name', () => {
    expect(configuredCliPath({ agents: { claude: { cli_path: '/opt/custom/claude' } } }, 'claude')).toBe('/opt/custom/claude');
    expect(configuredCliPath({ agents: { claude: { cli_path: '  /x  ' } } }, 'claude')).toBe('/x');
    expect(configuredCliPath({ agents: { claude: { enabled: true } } }, 'claude')).toBe('claude');
    expect(configuredCliPath(undefined, 'codex')).toBe('codex');
    expect(configuredCliPath(undefined, 'antigravity')).toBe('agy');
  });

  it('detects the configured path from the already-fresh prerequisite', async () => {
    const detectCli = vi.fn(async (binary: string) => ({ found: binary === '/opt/custom/claude', status: binary === '/opt/custom/claude' ? 'ok' as const : 'missing' as const, path: binary }));
    const gate = deps({ detectCli });
    const read = await readEntryEvidence(gate, {
      config: { agents: { claude: { enabled: true, cli_path: '/opt/custom/claude' }, codex: { enabled: true } } },
    });
    expect(detectCli).toHaveBeenCalledWith('/opt/custom/claude', 'claude');
    expect(detectCli).toHaveBeenCalledWith('codex', 'codex');
    expect(detectCli).toHaveBeenCalledWith('opencode', 'opencode');
    expect(detectCli).toHaveBeenCalledWith('agy', 'antigravity');
    expect(read!.cliHealthy).toEqual({ claude: true, codex: false, opencode: false, antigravity: false });
  });

  it('does not admit when detectCli is not found even if installed and cli_present', () => {
    const read = evidence({
      connections: [connection('claude', { installed: true, ready: true, entry_eligible: true, application: 'applied' })],
      cliHealthy: { claude: false, codex: false, opencode: false, antigravity: false },
    });
    expect(entryCandidates(read)).toEqual([]);
    expect(admitEntry(read)).toMatchObject({ kind: 'refused', startable: false });
  });

  it('does not admit when detectCli throws', async () => {
    const gate = deps({
      detectCli: vi.fn(async () => { throw new Error('detector unread'); }),
    });
    const read = await readEntryEvidence(gate);
    expect(read!.cliHealthy).toEqual({ claude: false, codex: false, opencode: false, antigravity: false });
    expect(admitEntry(read!)).toMatchObject({ kind: 'refused', startable: false });
  });

  it('does not treat connection.installed as the detector', () => {
    const read = evidence({
      connections: [connection('claude', { installed: false, ready: true, entry_eligible: true, application: 'applied' })],
      cliHealthy: { claude: true, codex: false, opencode: false, antigravity: false },
    });
    expect(entryCandidates(read)).toEqual([{ agent: CLAUDE, backend: 'claude', modelId: 'openai/gpt-5.6-sol' }]);
  });

  it('cannot release entry on a stale refresh even with a found CLI', async () => {
    const gate = deps({
      agentReads: { refresh: vi.fn(async () => ({ kind: 'stale' as const })), read: vi.fn(), readValue: vi.fn(), invalidate: vi.fn() },
      detectCli: vi.fn(async () => ({ found: true, status: 'ok' as const, path: '/opt/custom/claude' })),
    });
    expect(await readEntryEvidence(gate, { config: { agents: { claude: { cli_path: '/opt/custom/claude' } } } })).toBeNull();
  });
});

describe('D3 a built-in assistant completes setup on its own', () => {
  const vibeyOnly = (overrides: Partial<EntryEvidence> = {}) => evidence({
    agents: [CLAUDE, VIBEY],
    connections: [applied('vibey')],
    supplies: [vibeySupply()],
    cliHealthy: NO_CLI,
    ...overrides,
  });

  it('admits the built-in Agent with no CLI on disk', () => {
    expect(entryCandidates(vibeyOnly())).toEqual([{ agent: VIBEY, backend: 'vibey', modelId: 'gpt-5.6-sol' }]);
    expect(admitEntry(vibeyOnly())).toMatchObject({ kind: 'admitted' });
  });

  it('still needs its applied connection and a runnable route', () => {
    expect(entryCandidates(vibeyOnly({ connections: [connection('vibey', { ready: false, entry_eligible: true, application: 'applied' })] }))).toEqual([]);
    expect(entryCandidates(vibeyOnly({ supplies: [vibeySupply({ named_agents: [{ name: 'vibey', effective_model_id: null, supply_status: null }] })] }))).toEqual([]);
    expect(entryCandidates(vibeyOnly({ supplies: [vibeySupply({ named_agents: [{ name: 'vibey', effective_model_id: 'gpt-5.6-sol', supply_status: 'interrupted' }] })] }))).toEqual([]);
  });

  it('reads the built-in connection with the others and detects only CLIs', async () => {
    const getBackendConnection = vi.fn(async (backend: AgentBackendId) => applied(backend));
    const detectCli = vi.fn(async (binary: string) => ({ found: true, status: 'ok' as const, path: binary }));
    await readEntryEvidence(deps({ getBackendConnection, detectCli }));
    expect(getBackendConnection.mock.calls.map(([backend]) => backend).sort()).toEqual([...SETUP_LINEUP].sort());
    expect(detectCli.mock.calls.map(([binary]) => binary)).not.toContain('vibey');
  });

  it('ranks the built-in assistant last, so a runnable CLI assistant stays the default', () => {
    const both = evidence({
      agents: [CLAUDE, VIBEY],
      connections: [applied('claude'), applied('vibey')],
      supplies: [claudeSupply(), vibeySupply()],
      targets: [VIBEY, CLAUDE],
    });
    expect(entryCandidates(both).map((candidate) => candidate.backend)).toEqual(['claude', 'vibey']);
    expect(chooseEntryDefault(entryCandidates(both), both)?.agent.name).toBe('claude-agent');
    const alone = vibeyOnly({ targets: [VIBEY], defaultAgentName: 'claude-agent' });
    expect(chooseEntryDefault(entryCandidates(alone), alone)?.agent.name).toBe('vibey');
  });

  it('prefers a runnable custom CLI Agent over the built-in one, whose own Agent is a target', () => {
    // Claude Code's own Agent cannot run; a custom Agent on it can, and so can Vibey's own.
    const custom = evidence({
      agents: [CLAUDE, VIBEY],
      connections: [applied('claude'), applied('vibey')],
      supplies: [claudeSupply(), vibeySupply()],
      targets: [VIBEY, { ...CLAUDE, name: 'claude' }],
    });
    expect(chooseEntryDefault(entryCandidates(custom), custom)?.agent.name).toBe('claude-agent');
  });

  // Setup makes its pick the default, which a Bot's Agent never is (docs/plans/bots.md D1);
  // by name, the main Bot's `main` would otherwise come before `vibey`.
  it('never enters on a Bot\'s Agent, the main Bot\'s included', () => {
    const MAIN: VibeAgentBrief = {
      ...VIBEY, id: 'mn-1', name: 'main', display_name: 'main', bot: { handle: 'main', display_name: '', builtin: true },
    };
    const routed = vibeySupply({
      named_agents: ['main', 'vibey'].map((name) => ({ name, effective_model_id: 'gpt-5.6-sol', supply_status: 'ok' as const })),
    });
    const both = vibeyOnly({ agents: [CLAUDE, MAIN, VIBEY], supplies: [routed] });
    expect(entryCandidates(both).map((candidate) => candidate.agent.name)).toEqual(['vibey']);
    expect(chooseEntryDefault(entryCandidates(both), both)?.agent.name).toBe('vibey');
    expect(admitEntry(vibeyOnly({ agents: [CLAUDE, MAIN], supplies: [routed] }))).toMatchObject({ kind: 'refused' });
  });

  it('keeps a saved built-in default that can run', () => {
    const saved = evidence({
      agents: [CLAUDE, VIBEY],
      connections: [applied('claude'), applied('vibey')],
      supplies: [claudeSupply(), vibeySupply()],
      defaultAgentName: 'vibey',
    });
    expect(chooseEntryDefault(entryCandidates(saved), saved)).toBeNull();
  });
});

describe('Direct-only Antigravity admission', () => {
  const ANTIGRAVITY: VibeAgentBrief = { ...CLAUDE, id: 'ag-1', name: 'antigravity', backend: 'antigravity', display_name: 'Antigravity', model: 'gemini-4-neon', source: 'builtin' };
  const agApplied = (overrides: Partial<BackendConnectionState> = {}) => applied('antigravity', { auth: 'subscription', supply_mode: 'direct', ...overrides });
  const hubApplied = (backend: AgentBackendId) => applied(backend, { auth: 'subscription', supply_mode: 'hub' });
  const antigravityOnly = (overrides: Partial<EntryEvidence> = {}): EntryEvidence => evidence({
    agents: [ANTIGRAVITY], connections: [agApplied()], suppliesRead: false, supplies: [],
    runtime: null, cliHealthy: { ...NO_CLI, antigravity: true }, ...overrides,
  });
  const HUB_DOWN_RUNTIME: RuntimeDependency = { ...RUNTIME_OK, status: { verified: true, health: 'down' } };

  it.each([
    ['Hub absent and supplies unread', {}],
    ['Hub stopped and supplies empty', { runtime: HUB_DOWN_RUNTIME, suppliesRead: true, supplies: [] }],
  ] as const)('admits healthy Direct-only Antigravity alone when %s', (_label, patch) => {
    const read = antigravityOnly(patch);
    const expected = [{ agent: ANTIGRAVITY, backend: 'antigravity', modelId: 'gemini-4-neon' }];
    expect(entryCandidates(read)).toEqual(expected);
    expect(admitEntry(read)).toEqual({ kind: 'admitted', candidates: expected });
  });

  it('admits Antigravity via readEntryEvidence when Hub IPC throws engine_down', async () => {
    const read = await readEntryEvidence(deps({
      agentReads: { refresh: vi.fn(ipcDown), read: vi.fn(), readValue: vi.fn(), invalidate: vi.fn() },
      getRuntimeStatus: vi.fn(ipcDown),
      getBackendConnection: vi.fn(async (backend) => backend === 'antigravity' ? agApplied() : connection(backend, { enabled: false, application: 'applied' })),
      listAgents: vi.fn(async () => ({ ok: true, agents: [{ ...ANTIGRAVITY, model: '  gemini-4-neon  ' }], default_agent_name: null })),
      detectCli: vi.fn(async (binary: string, backend) => ({ found: backend === 'antigravity', status: backend === 'antigravity' ? 'ok' as const : 'missing' as const, path: binary })),
    }));
    expect(read).toMatchObject({ suppliesRead: false, runtime: null });
    expect(admitEntry(read!)).toMatchObject({ kind: 'admitted', candidates: [{ backend: 'antigravity', modelId: 'gemini-4-neon' }] });
  });

  it.each<[string, Partial<EntryEvidence>]>([
    ['connection.ready is false', { connections: [agApplied({ ready: false })] }],
    ['connection.enabled is false', { connections: [agApplied({ enabled: false })] }],
    ...(['draining', 'failed', 'unknown'] as const).map((application): [string, Partial<EntryEvidence>] => [`connection.application is ${application}`, { connections: [agApplied({ application })] }]),
    ['cliHealthy.antigravity is false', { cliHealthy: NO_CLI }],
    ...([null, '   '] as const).map((model): [string, Partial<EntryEvidence>] => [`agent.model is ${JSON.stringify(model)}`, { agents: [{ ...ANTIGRAVITY, model }] }]),
    ['agent is disabled', { agents: [{ ...ANTIGRAVITY, enabled: false }] }],
    ['agent is archived', { agents: [{ ...ANTIGRAVITY, archived: true }] }],
    ['agent is a Bot agent', { agents: [{ ...ANTIGRAVITY, bot: { handle: 'ag-bot', display_name: '', builtin: false } }] }],
    ['agentsRead is false', { agentsRead: false }],
  ])('refuses Direct-only Antigravity when %s', (_label, patch) => {
    const read = antigravityOnly(patch);
    expect(entryCandidates(read)).toEqual([]);
    expect(admitEntry(read).kind).toBe('refused');
  });

  it('prefers healthy Direct-only Antigravity over built-in vibey when both are runnable and keeps saved default', () => {
    const both = evidence({
      agents: [ANTIGRAVITY, VIBEY], connections: [agApplied(), hubApplied('vibey')],
      supplies: [vibeySupply()], targets: [VIBEY, ANTIGRAVITY], cliHealthy: { ...NO_CLI, antigravity: true },
    });
    expect(entryCandidates(both).map((c) => c.backend)).toEqual(['antigravity', 'vibey']);
    expect(chooseEntryDefault(entryCandidates(both), both)?.agent.name).toBe('antigravity');
    expect(chooseEntryDefault(entryCandidates({ ...both, defaultAgentName: 'antigravity' }), { ...both, defaultAgentName: 'antigravity' })).toBeNull();
  });

  it.each([
    ['Hub IPC down and supplies unread', { suppliesRead: false, runtime: null }],
    ['Hub engine down', { suppliesRead: true, runtime: HUB_DOWN_RUNTIME }],
  ] as const)('still requires hubReady and Hub supply for Hub-backed backends when %s', (_label, hubState) => {
    const read = antigravityOnly({
      agents: [CLAUDE, ANTIGRAVITY, VIBEY], connections: [hubApplied('claude'), agApplied(), hubApplied('vibey')],
      supplies: [claudeSupply(), vibeySupply()], cliHealthy: { ...NO_CLI, claude: true, antigravity: true }, ...hubState,
    });
    expect(entryCandidates(read).map((c) => c.backend)).toEqual(['antigravity']);
  });

  it.each<readonly [string, RuntimeDependency]>([
    ['actively downloading', {
      ...RUNTIME_OK,
      status: {
        installed_version: null,
        verified: false,
        listening: null,
        health: 'not_installed',
        download_progress: { downloaded_bytes: 23_000_000, total_bytes: 54_000_000 },
      },
    }],
    ['download stopped offline', {
      ...RUNTIME_OK,
      status: {
        installed_version: null,
        verified: false,
        listening: null,
        health: 'down',
        error_reason: 'model_hub_engine_archive_download_failed',
        download_progress: null,
      },
    }],
    ['retrying after a prior disk_full once progress resumes', {
      ...RUNTIME_OK,
      status: {
        installed_version: null,
        verified: false,
        listening: null,
        health: 'down',
        error_reason: 'model_hub_engine_archive_download_failed',
        download_failure_cause: 'disk_full',
        download_progress: { downloaded_bytes: 23_000_000, total_bytes: 54_000_000 },
      },
    }],
  ])('admits a staged Hub route when the first engine is %s on a supported host', (_label, pendingRuntime) => {
    const read = evidence({
      agents: [VIBEY],
      connections: [hubApplied('vibey')],
      supplies: [vibeySupply()],
      runtime: pendingRuntime,
      targets: [VIBEY],
    });
    expect(entryCandidates(read).map((c) => c.backend)).toEqual(['vibey']);
  });

  it.each<readonly [string, RuntimeDependency]>([
    ['platform unsupported', {
      ...RUNTIME_OK,
      manifest: { name: 'cliproxyapi', resolution: 'unsupported', version: '1', source_sha: 'a'.repeat(40), assets: [] },
      status: { installed_version: null, verified: false, listening: null, health: 'not_installed' },
    }],
    ['engine disabled', {
      ...RUNTIME_OK,
      enabled: false,
      status: { installed_version: null, verified: false, listening: null, health: 'not_installed' },
    }],
    ['engine withdrawn', {
      ...RUNTIME_OK,
      engine_lifecycle: { state: 'blocked', reason: 'engine_withdrawn' },
      status: { installed_version: null, verified: false, listening: null, health: 'not_installed' },
    }],
    ['download failed because disk is full', {
      ...RUNTIME_OK,
      status: {
        installed_version: null,
        verified: false,
        listening: null,
        health: 'down',
        error_reason: 'model_hub_engine_archive_download_failed',
        download_failure_cause: 'disk_full',
        download_progress: null,
      },
    }],
    ['non-download install failure (damaged/checksum)', {
      ...RUNTIME_OK,
      status: {
        installed_version: null,
        verified: false,
        listening: null,
        health: 'not_installed',
        error_key: 'settings.models.install.fail.detail',
        error_reason: 'model_hub_engine_archive_checksum_mismatch',
      },
    }],
  ])('still refuses Hub entry when %s', (_label, blockedRuntime) => {
    const read = evidence({
      agents: [VIBEY],
      connections: [hubApplied('vibey')],
      supplies: [vibeySupply()],
      runtime: blockedRuntime,
      targets: [VIBEY],
    });
    expect(entryCandidates(read)).toEqual([]);
  });
});
