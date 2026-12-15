// @vitest-environment jsdom
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ChannelList } from './ChannelList';
import { UserList } from './UserList';

// Each settings edit sends only what it changed on one scope, with the Agent
// and Bot expectations the edited view was based on. Sending the page's whole
// copy back reverted other writers' changes and deleted channels enabled since
// the page loaded; omitting expected_bot_handle broke Bot -> Agent switch-back.

const api = vi.hoisted(() => ({
  getConfig: vi.fn(), getSettings: vi.fn(), slackChannels: vi.fn(), telegramChats: vi.fn(),
  getUsers: vi.fn(), getBindCodes: vi.fn(), patchScopeSettings: vi.fn(),
}));
vi.mock('@/context/ApiContext', async (loadOriginal) => ({
  ...await loadOriginal<typeof import('@/context/ApiContext')>(), useApi: () => api,
}));
vi.mock('@/context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => ({ capabilities: { can_manage_access_members: true } }),
}));
vi.mock('@/context/ToastContext', () => ({ useToast: () => ({ showToast: vi.fn() }) }));
vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));
vi.mock('../shared/RoutingConfigPanel', () => ({
  RoutingConfigPanel: ({
    value,
    onChange,
  }: {
    value: { routing: { bot_handle?: string | null }; require_bind?: boolean | null; show_message_types: string[] };
    onChange: (patch: object) => void;
  }) => (
    <>
      {['vibey', 'reviewer'].map((agent) => (
        <button
          key={agent}
          type="button"
          onClick={() => onChange({
            routing: {
              ...value.routing,
              agent_name: agent,
              ...(value.routing.bot_handle != null ? { bot_handle: null } : {}),
            },
          })}
        >
          {`route:${agent}`}
        </button>
      ))}
      <button
        type="button"
        onClick={() => onChange({
          routing: {
            ...value.routing,
            agent_name: null,
            ...(value.routing.bot_handle != null ? { bot_handle: null } : {}),
          },
        })}
      >
        route:default
      </button>
      <button
        type="button"
        onClick={() => onChange({
          show_message_types: value.show_message_types.includes('toolcall')
            ? ['assistant']
            : ['assistant', 'toolcall'],
        })}
      >
        toggle:toolcall
      </button>
      <button
        type="button"
        onClick={() => onChange({ require_bind: !(value.require_bind === true) })}
      >
        toggle:require_bind
      </button>
    </>
  ),
}));

const agentCatalog = { default_agent_name: 'vibey', agents: [{ name: 'vibey', backend: 'vibey' }, { name: 'reviewer', backend: 'vibey' }] };

type ScopeRow = {
  display_name: string;
  is_admin: boolean;
  bound_at: string;
  enabled: boolean;
  show_message_types: string[];
  custom_cwd: string | null;
  require_mention: boolean | null;
  require_bind: boolean | null;
  routing: { agent_name: string | null; model: string | null; bot_handle: string | null };
  expected_agent_name: string | null;
  expected_bot_handle: string | null;
  bot_available?: boolean;
};

const row = (agent: string | null, botHandle: string | null = null): ScopeRow => ({
  display_name: 'Liu', is_admin: true, bound_at: '', enabled: true, show_message_types: ['assistant'], custom_cwd: null,
  require_mention: null, require_bind: botHandle ? true : null,
  routing: { agent_name: agent, model: null, bot_handle: botHandle },
  expected_agent_name: agent,
  expected_bot_handle: botHandle,
  ...(botHandle ? { bot_available: true } : {}),
});

type Patch = {
  changes: {
    enabled?: boolean;
    require_bind?: boolean | null;
    require_mention?: boolean | null;
    show_message_types?: string[];
    routing?: { agent_name?: string | null; bot_handle?: string | null };
  };
  expected_agent_name?: string | null;
  expected_bot_handle?: string | null;
};

/** Mirrors core/services/scope_settings.apply_scope_change CAS & Bot/Agent exclusivity. */
const applyContractPatch = (request: Patch, current: ScopeRow): { ok: true; settings: ScopeRow } => {
  const routingPatch = request.changes.routing;
  if (routingPatch !== undefined) {
    const expectedBot = request.expected_bot_handle ?? null;
    if (expectedBot !== current.routing.bot_handle) {
      throw new Error('settings_conflict');
    }
    const expectedAgent = request.expected_agent_name ?? null;
    if (
      expectedAgent !== current.routing.agent_name
      && (routingPatch.bot_handle != null || routingPatch.agent_name !== current.routing.agent_name)
    ) {
      throw new Error('settings_conflict');
    }
  }
  const nextAgent = routingPatch && 'agent_name' in routingPatch
    ? (routingPatch.agent_name ?? null)
    : current.routing.agent_name;
  let nextBot = routingPatch && 'bot_handle' in routingPatch
    ? (routingPatch.bot_handle ?? null)
    : current.routing.bot_handle;
  if (routingPatch?.agent_name) nextBot = null;

  const updated: ScopeRow = {
    ...current,
    ...(request.changes.enabled !== undefined ? { enabled: request.changes.enabled } : {}),
    ...(request.changes.require_bind !== undefined ? { require_bind: request.changes.require_bind } : {}),
    ...(request.changes.require_mention !== undefined ? { require_mention: request.changes.require_mention } : {}),
    ...(request.changes.show_message_types !== undefined ? { show_message_types: request.changes.show_message_types } : {}),
    routing: { ...current.routing, agent_name: nextAgent, bot_handle: nextBot },
    expected_agent_name: nextAgent,
    expected_bot_handle: nextBot,
  };
  if (nextBot) updated.bot_available = true;
  else delete updated.bot_available;
  return { ok: true, settings: updated };
};

const sent = (index: number) => api.patchScopeSettings.mock.calls[index][0];

afterEach(cleanup);
beforeEach(() => {
  vi.clearAllMocks();
  api.getBindCodes.mockResolvedValue({ ok: true, bind_codes: [] });
});

describe('users page', () => {
  beforeEach(() => {
    api.getConfig.mockResolvedValue({ platform: 'lark', platforms: { enabled: ['lark'] } });
    api.getSettings.mockResolvedValue({ agent_catalog: agentCatalog });
    serveUsers(row(null));
  });

  /** Lark is the only enabled platform; the page reads others before its config loads. */
  function serveUsers(stored: ScopeRow) {
    api.getUsers.mockImplementation(async (platform) => ({ ok: true, users: platform === 'lark' ? { ou_1: stored } : {} }));
  }
  const larkReads = () => api.getUsers.mock.calls.filter(([platform]) => platform === 'lark').length;

  async function openUser() {
    render(<MemoryRouter><UserList /></MemoryRouter>);
    await waitFor(() => expect(larkReads()).toBe(1));
    await userEvent.click(await screen.findByText('Liu'));
  }

  it('sends only the changed routing, based on the Agent its own last save stored', async () => {
    let current = row(null);
    api.patchScopeSettings.mockImplementation(async (request) => {
      const res = applyContractPatch(request, current);
      current = res.settings;
      return res;
    });
    await openUser();
    await userEvent.click(screen.getByText('route:vibey'));
    await waitFor(() => expect(api.patchScopeSettings).toHaveBeenCalledTimes(1));
    await userEvent.click(screen.getByText('route:reviewer'));
    await waitFor(() => expect(api.patchScopeSettings).toHaveBeenCalledTimes(2));

    expect(sent(0)).toEqual({
      platform: 'lark', scope: 'user', id: 'ou_1',
      changes: { routing: { agent_name: 'vibey' } }, expected_agent_name: null, expected_bot_handle: null,
    });
    expect(sent(1)).toMatchObject({
      changes: { routing: { agent_name: 'reviewer' } }, expected_agent_name: 'vibey', expected_bot_handle: null,
    });
  });

  it('reloads the stored rows after a refused save', async () => {
    let current = row('vibey');
    api.patchScopeSettings.mockImplementation(async (request) => {
      const res = applyContractPatch(request, current);
      current = res.settings;
      return res;
    });
    await openUser();
    serveUsers(current);
    await userEvent.click(screen.getByText('route:reviewer'));
    await waitFor(() => expect(larkReads()).toBe(2));
    await userEvent.click(screen.getByText('route:reviewer'));
    await waitFor(() => expect(api.patchScopeSettings).toHaveBeenCalledTimes(2));
    expect(sent(1)).toMatchObject({
      changes: { routing: { agent_name: 'reviewer' } }, expected_agent_name: 'vibey', expected_bot_handle: null,
    });
  });

  it('keeps a Bot-bound DM user on non-routing edits, switches back to an Agent with expected_bot_handle, and refuses stale Bot tokens', async () => {
    let serverRow = row(null, 'main');
    serveUsers(serverRow);
    api.patchScopeSettings.mockImplementation(async (request) => {
      const res = applyContractPatch(request, serverRow);
      serverRow = res.settings;
      serveUsers(serverRow);
      return res;
    });

    await openUser();

    // Non-routing edit leaves the Bot binding untouched.
    await userEvent.click(screen.getByText('toggle:toolcall'));
    await waitFor(() => expect(api.patchScopeSettings).toHaveBeenCalledTimes(1));
    expect(sent(0)).toEqual({
      platform: 'lark', scope: 'user', id: 'ou_1',
      changes: { show_message_types: ['assistant', 'toolcall'] },
    });
    expect(serverRow.routing.bot_handle).toBe('main');

    // Concurrent server rebind to another Bot: stale expected_bot_handle ('main') is sent and refused, never overwritten.
    serverRow = { ...serverRow, routing: { ...serverRow.routing, bot_handle: 'other' }, expected_bot_handle: 'other' };
    serveUsers(serverRow);
    await userEvent.click(screen.getByText('route:reviewer'));
    await waitFor(() => expect(larkReads()).toBe(2));
    expect(sent(1)).toEqual({
      platform: 'lark', scope: 'user', id: 'ou_1',
      changes: { routing: { agent_name: 'reviewer', bot_handle: null } },
      expected_agent_name: null,
      expected_bot_handle: 'main',
    });
    expect(serverRow.routing.bot_handle).toBe('other');

    // After reload, switching back to an Agent carries the refreshed expected_bot_handle ('other') and succeeds.
    await userEvent.click(screen.getByText('route:reviewer'));
    await waitFor(() => expect(api.patchScopeSettings).toHaveBeenCalledTimes(3));
    expect(sent(2)).toEqual({
      platform: 'lark', scope: 'user', id: 'ou_1',
      changes: { routing: { agent_name: 'reviewer', bot_handle: null } },
      expected_agent_name: null,
      expected_bot_handle: 'other',
    });
    expect(serverRow.routing).toEqual({ agent_name: 'reviewer', model: null, bot_handle: null });
  });
});

describe('channels page', () => {
  beforeEach(() => {
    api.getConfig.mockResolvedValue({ platform: 'slack', platforms: { enabled: ['slack'] }, slack: { bot_token: 'xoxb-test' } });
    api.getSettings.mockResolvedValue({
      agent_catalog: agentCatalog,
      channels: { C1: { ...row(null), enabled: true }, C2: { ...row(null), enabled: true, custom_cwd: '/c2' } },
    });
    api.slackChannels.mockResolvedValue({ ok: true, channels: [{ id: 'C1', name: 'general' }, { id: 'C2', name: 'random' }] });
  });

  async function openChannel() {
    render(<MemoryRouter><ChannelList isPage /></MemoryRouter>);
    await userEvent.click(await screen.findByText('general'));
  }

  it('sends only the edited channel and fields, based on the Agent its own last save stored', async () => {
    let current = { ...row(null), enabled: true };
    api.patchScopeSettings.mockImplementation(async (request) => {
      const res = applyContractPatch(request, current);
      current = res.settings;
      return res;
    });
    await openChannel();
    await userEvent.click(screen.getByText('route:vibey'));
    await waitFor(() => expect(api.patchScopeSettings).toHaveBeenCalledTimes(1));
    await userEvent.click(screen.getByText('route:reviewer'));
    await waitFor(() => expect(api.patchScopeSettings).toHaveBeenCalledTimes(2));

    expect(sent(0)).toEqual({
      platform: 'slack', scope: 'channel', id: 'C1',
      changes: { routing: { agent_name: 'vibey' } }, expected_agent_name: null, expected_bot_handle: null,
    });
    expect(sent(1)).toMatchObject({
      id: 'C1', changes: { routing: { agent_name: 'reviewer' } }, expected_agent_name: 'vibey', expected_bot_handle: null,
    });
  });

  it('reloads the stored rows after a refused save', async () => {
    let current = { ...row('vibey'), enabled: true };
    api.patchScopeSettings.mockImplementation(async (request) => {
      const res = applyContractPatch(request, current);
      current = res.settings;
      return res;
    });
    await openChannel();
    const reads = api.getSettings.mock.calls.length;
    api.getSettings.mockResolvedValue({ agent_catalog: agentCatalog, channels: { C1: current } });
    await userEvent.click(screen.getByText('route:reviewer'));
    await waitFor(() => expect(api.getSettings.mock.calls.length).toBeGreaterThan(reads));
    await userEvent.click(screen.getByText('route:reviewer'));
    await waitFor(() => expect(api.patchScopeSettings).toHaveBeenCalledTimes(2));
    expect(sent(1)).toMatchObject({
      changes: { routing: { agent_name: 'reviewer' } }, expected_agent_name: 'vibey', expected_bot_handle: null,
    });
  });

  it('keeps a Bot-bound channel on non-routing edits, switches back to an Agent with expected_bot_handle, and refuses stale Bot tokens', async () => {
    let serverRow = { ...row(null, 'main'), enabled: true };
    const serveChannels = () => {
      api.getSettings.mockResolvedValue({ agent_catalog: agentCatalog, channels: { C1: serverRow } });
    };
    serveChannels();
    api.patchScopeSettings.mockImplementation(async (request) => {
      const res = applyContractPatch(request, serverRow);
      serverRow = res.settings;
      serveChannels();
      return res;
    });

    await openChannel();

    // Toggling require_bind on a Bot-bound channel keeps routing.bot_handle intact.
    await userEvent.click(screen.getByText('toggle:require_bind'));
    await waitFor(() => expect(api.patchScopeSettings).toHaveBeenCalledTimes(1));
    expect(sent(0)).toEqual({
      platform: 'slack', scope: 'channel', id: 'C1',
      changes: { require_bind: false },
    });
    expect(serverRow.routing.bot_handle).toBe('main');

    // Concurrent server rebind: stale expected_bot_handle ('main') is rejected, page reloads, then switch-back succeeds.
    const readsBeforeConflict = api.getSettings.mock.calls.length;
    serverRow = { ...serverRow, routing: { ...serverRow.routing, bot_handle: 'other' }, expected_bot_handle: 'other' };
    serveChannels();
    await userEvent.click(screen.getByText('route:reviewer'));
    await waitFor(() => expect(api.getSettings.mock.calls.length).toBeGreaterThan(readsBeforeConflict));
    expect(sent(1)).toEqual({
      platform: 'slack', scope: 'channel', id: 'C1',
      changes: { routing: { agent_name: 'reviewer', bot_handle: null } },
      expected_agent_name: null,
      expected_bot_handle: 'main',
    });
    expect(serverRow.routing.bot_handle).toBe('other');

    // Switch back from 'other' to 'reviewer', then Agent -> Agent continues with expected_bot_handle: null.
    await userEvent.click(screen.getByText('route:reviewer'));
    await waitFor(() => expect(api.patchScopeSettings).toHaveBeenCalledTimes(3));
    expect(sent(2)).toEqual({
      platform: 'slack', scope: 'channel', id: 'C1',
      changes: { routing: { agent_name: 'reviewer', bot_handle: null } },
      expected_agent_name: null,
      expected_bot_handle: 'other',
    });
    expect(serverRow.routing).toEqual({ agent_name: 'reviewer', model: null, bot_handle: null });

    await userEvent.click(screen.getByText('route:vibey'));
    await waitFor(() => expect(api.patchScopeSettings).toHaveBeenCalledTimes(4));
    expect(sent(3)).toEqual({
      platform: 'slack', scope: 'channel', id: 'C1',
      changes: { routing: { agent_name: 'vibey' } },
      expected_agent_name: 'reviewer',
      expected_bot_handle: null,
    });
  });
});

describe('telegram topics', () => {
  beforeEach(() => {
    api.getConfig.mockResolvedValue({ platform: 'telegram', platforms: { enabled: ['telegram'] }, telegram: { bot_token: 'bot-test' } });
    api.getSettings.mockResolvedValue({
      agent_catalog: agentCatalog, channels: { '-1001': { ...row('vibey'), enabled: true } }, threads: {},
    });
    api.telegramChats.mockResolvedValue({
      ok: true, channels: [{ id: '-1001', name: 'forum', supports_topics: true, topics: [{ id: '7', name: 'Releases' }] }],
    });
  });

  it('creates an override from the stored channel, then edits only what changed', async () => {
    let current = { ...row('vibey'), enabled: true };
    api.patchScopeSettings.mockImplementation(async (request) => {
      const res = applyContractPatch(request, current);
      current = res.settings;
      return res;
    });
    render(<MemoryRouter><ChannelList isPage /></MemoryRouter>);
    await userEvent.click(await screen.findByText('forum'));
    await userEvent.click(await screen.findByText('channelList.topicCustomize'));
    await waitFor(() => expect(api.patchScopeSettings).toHaveBeenCalledTimes(1));
    const topicEditor = await waitFor(() => {
      const buttons = screen.getAllByText('route:reviewer');
      expect(buttons).toHaveLength(2);
      return buttons[1];
    });
    await userEvent.click(topicEditor);
    await waitFor(() => expect(api.patchScopeSettings).toHaveBeenCalledTimes(2));

    expect(sent(0)).toEqual({ platform: 'telegram', scope: 'thread', id: '-1001', thread_id: '7', changes: {} });
    expect(sent(1)).toEqual({
      platform: 'telegram', scope: 'thread', id: '-1001', thread_id: '7',
      changes: { routing: { agent_name: 'reviewer' } }, expected_agent_name: 'vibey', expected_bot_handle: null,
    });
  });

  it('keeps a Bot-bound topic on non-routing edits, switches back to an Agent with expected_bot_handle, and refuses stale Bot tokens', async () => {
    const channelRow = { ...row(null, 'main'), enabled: true };
    let topicRow: ScopeRow | null = null;
    const serveTelegram = () => {
      api.getSettings.mockResolvedValue({
        agent_catalog: agentCatalog,
        channels: { '-1001': channelRow },
        threads: topicRow ? { '-1001': { '7': topicRow } } : {},
      });
    };
    serveTelegram();
    api.patchScopeSettings.mockImplementation(async (request) => {
      const current = topicRow ?? { ...channelRow };
      const res = applyContractPatch(request, current);
      topicRow = res.settings;
      serveTelegram();
      return res;
    });

    render(<MemoryRouter><ChannelList isPage /></MemoryRouter>);
    await userEvent.click(await screen.findByText('forum'));
    await userEvent.click(await screen.findByText('channelList.topicCustomize'));
    await waitFor(() => expect(api.patchScopeSettings).toHaveBeenCalledTimes(1));
    expect(sent(0)).toEqual({ platform: 'telegram', scope: 'thread', id: '-1001', thread_id: '7', changes: {} });
    expect(topicRow?.routing.bot_handle).toBe('main');

    // Non-routing edit on the customized Bot-bound topic keeps the Bot binding.
    const topicRequireBind = await waitFor(() => {
      const buttons = screen.getAllByText('toggle:require_bind');
      expect(buttons).toHaveLength(2);
      return buttons[1];
    });
    await userEvent.click(topicRequireBind);
    await waitFor(() => expect(api.patchScopeSettings).toHaveBeenCalledTimes(2));
    expect(sent(1)).toEqual({
      platform: 'telegram', scope: 'thread', id: '-1001', thread_id: '7',
      changes: { require_bind: false },
    });
    expect(topicRow?.routing.bot_handle).toBe('main');

    // Concurrent server rebind on the topic: stale expected_bot_handle ('main') is refused and reloaded.
    const readsBeforeConflict = api.getSettings.mock.calls.length;
    topicRow = { ...topicRow!, routing: { ...topicRow!.routing, bot_handle: 'other' }, expected_bot_handle: 'other' };
    serveTelegram();
    await userEvent.click(screen.getAllByText('route:reviewer')[1]);
    await waitFor(() => expect(api.getSettings.mock.calls.length).toBeGreaterThan(readsBeforeConflict));
    expect(sent(2)).toEqual({
      platform: 'telegram', scope: 'thread', id: '-1001', thread_id: '7',
      changes: { routing: { agent_name: 'reviewer', bot_handle: null } },
      expected_agent_name: null,
      expected_bot_handle: 'main',
    });
    expect(topicRow?.routing.bot_handle).toBe('other');

    // After reload, switching the topic back to an Agent sends expected_bot_handle: 'other' and succeeds.
    await userEvent.click(screen.getAllByText('route:reviewer')[1]);
    await waitFor(() => expect(api.patchScopeSettings).toHaveBeenCalledTimes(4));
    expect(sent(3)).toEqual({
      platform: 'telegram', scope: 'thread', id: '-1001', thread_id: '7',
      changes: { routing: { agent_name: 'reviewer', bot_handle: null } },
      expected_agent_name: null,
      expected_bot_handle: 'other',
    });
    expect(topicRow?.routing).toEqual({ agent_name: 'reviewer', model: null, bot_handle: null });
  });
});
