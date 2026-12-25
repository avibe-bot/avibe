/* @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';

import { BotsContext, type BotsState } from '@/context/BotsContext';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import type { Bot } from '@/lib/bots';
import { OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';

const mocks = vi.hoisted(() => ({
  api: {
    getConfig: vi.fn(),
    getSettings: vi.fn(),
    slackChannels: vi.fn(),
    telegramChats: vi.fn(),
    getUsers: vi.fn(),
    getBindCodes: vi.fn(),
    patchScopeSettings: vi.fn(),
  },
}));

vi.mock('@/context/ApiContext', async () => {
  const actual = await vi.importActual<typeof import('@/context/ApiContext')>('@/context/ApiContext');
  return { ...actual, useApi: () => mocks.api };
});
vi.mock('@/context/ToastContext', () => ({ useToast: () => ({ showToast: vi.fn() }) }));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, values?: Record<string, unknown>) =>
      values ? `${key}:${JSON.stringify(values)}` : key,
  }),
}));

import { ChannelList } from './ChannelList';
import { UserList } from './UserList';

const csoBot: Bot = {
  handle: 'cso',
  display_name: '首席安全官',
  avatar: null,
  role: 'Security',
  agent_name: 'cso',
  session_id: 'ses_cso',
  builtin: false,
  hide_details: false,
  rooms: { groups: 2, direct: 1 },
};

const makeBotsState = (bot: Bot = csoBot, refresh = vi.fn().mockResolvedValue(undefined)): BotsState => ({
  enabled: true,
  canManage: true,
  bots: [bot],
  loaded: true,
  listed: true,
  limit: null,
  atLimit: false,
  mainBotUnavailable: null,
  mainBot: null,
  statusBySession: {},
  profileRequest: null,
  openProfile: vi.fn(),
  closeProfile: vi.fn(),
  refresh,
  afterWrite: vi.fn(),
  botForHandle: (h) => (h === bot.handle ? bot : undefined),
  botForAgent: (name) => (name === bot.agent_name ? bot : undefined),
  botForSession: (sid) => (sid === bot.session_id ? bot : undefined),
  displayName: (b) => b.display_name || 'Vibey',
  holdOrder: () => () => {},
  setHideDetails: vi.fn().mockResolvedValue(true),
});

const LocationProbe = () => {
  const loc = useLocation();
  return <span data-testid="current-url">{loc.pathname + loc.search}</span>;
};

beforeEach(() => {
  vi.clearAllMocks();
  mocks.api.getConfig.mockResolvedValue({
    platform: 'slack',
    platforms: { enabled: ['slack'] },
    slack: { bot_token: 'xoxb-test' },
    agent_catalog: { agents: [], default_agent_name: 'vibey' },
  });
  mocks.api.slackChannels.mockResolvedValue({
    ok: true,
    channels: [
      { id: 'C_SEC', name: 'sec-alerts' },
      { id: 'C_GEN', name: 'general' },
    ],
  });
  mocks.api.telegramChats.mockResolvedValue({ ok: true, channels: [] });
  mocks.api.getBindCodes.mockResolvedValue({ ok: true, bind_codes: [] });
  mocks.api.getSettings.mockImplementation(async (platform: string) => ({
    channels:
      platform === 'slack'
        ? {
            C_SEC: { enabled: true, routing: { bot_handle: 'cso' } },
            C_GEN: { enabled: true, routing: { bot_handle: null } },
          }
        : {},
    threads: {},
    agent_catalog: { agents: [], default_agent_name: 'vibey' },
  }));
  mocks.api.getUsers.mockImplementation(async (platform: string) => ({
    ok: true,
    users:
      platform === 'slack'
        ? {
            U_ALICE: { enabled: true, display_name: 'Alice', routing: { bot_handle: 'cso' } },
            U_BOB: { enabled: true, display_name: 'Bob', routing: { bot_handle: null } },
          }
        : {},
  }));
  mocks.api.patchScopeSettings.mockImplementation(async (req: any) => ({
    ok: true,
    settings: {
      enabled: true,
      display_name: req.id === 'U_ALICE' ? 'Alice' : undefined,
      routing: req.changes?.routing ?? { bot_handle: null, agent_name: null },
    },
  }));
});

afterEach(() => cleanup());

describe('Settings › 通讯平台 ?bot=<handle> filter, guards, and cross-links', () => {
  it('ChannelList filters groups, refreshes roster on open, counts only filtered rows, keeps cross-link, and clears cleanly', async () => {
    const refresh = vi.fn().mockResolvedValue(undefined);
    render(
      <InstanceAuthorizationContext.Provider
        value={{ remote: false, instanceKind: null, instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
      >
        <BotsContext.Provider value={makeBotsState({ ...csoBot, rooms: { groups: 1, direct: 1 } }, refresh)}>
          <MemoryRouter initialEntries={['/settings/platforms/groups?bot=cso']}>
            <LocationProbe />
            <Routes>
              <Route path="/settings/platforms/groups" element={<ChannelList isPage />} />
              <Route path="/settings/platforms/users" element={<div data-testid="users-page" />} />
            </Routes>
          </MemoryRouter>
        </BotsContext.Provider>
      </InstanceAuthorizationContext.Provider>,
    );

    await waitFor(() => expect(screen.getByText('sec-alerts')).toBeTruthy());
    expect(screen.queryByText('general')).toBeNull();
    expect(refresh).toHaveBeenCalledTimes(1);
    expect(screen.getByText('channelList.filteredByBot:{"name":"首席安全官"}')).toBeTruthy();
    // Decision 11: summary counts only filtered rows (1 active / 1 discovered), not all 2 groups
    expect(screen.getByText('channelList.headerSummary:{"active":1,"discovered":1}')).toBeTruthy();

    const moreLink = screen.getByRole('link', { name: 'channelList.moreDirectChats:{"count":1}' });
    expect(moreLink.getAttribute('href')).toBe('/settings/platforms/users?bot=cso');

    // Clear filter -> shows all groups and full count
    fireEvent.click(screen.getByRole('button', { name: 'channelList.clearBotFilter' }));
    await waitFor(() => expect(screen.getByText('general')).toBeTruthy());
    expect(screen.getByTestId('current-url').textContent).toBe('/settings/platforms/groups');
  });

  it('Decision 1 + 4: tapping Agent to unbind a room under ?bot= keeps the row and open panel visible AND refreshes roster', async () => {
    const refresh = vi.fn().mockResolvedValue(undefined);
    render(
      <InstanceAuthorizationContext.Provider
        value={{ remote: false, instanceKind: null, instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
      >
        <BotsContext.Provider value={makeBotsState({ ...csoBot, rooms: { groups: 1, direct: 0 } }, refresh)}>
          <MemoryRouter initialEntries={['/settings/platforms/groups?bot=cso']}>
            <Routes>
              <Route path="/settings/platforms/groups" element={<ChannelList isPage />} />
            </Routes>
          </MemoryRouter>
        </BotsContext.Provider>
      </InstanceAuthorizationContext.Provider>,
    );

    await waitFor(() => expect(screen.getByText('sec-alerts')).toBeTruthy());
    expect(refresh).toHaveBeenCalledTimes(1);

    // Open the channel row
    fireEvent.click(screen.getByText('sec-alerts'));
    // Click the "Agent" radio tab in RoutingConfigPanel (sends bot_handle: null immediately)
    const agentRadio = await waitFor(() =>
      screen.getByRole('radio', { name: 'channelList.bindTargetAgent' }),
    );
    fireEvent.click(agentRadio);

    // Save fires AND the row + open panel stay visible (do NOT vanish under ?bot=cso!)
    await waitFor(() => expect(mocks.api.patchScopeSettings).toHaveBeenCalledTimes(1));
    expect(screen.getByText('sec-alerts')).toBeTruthy();
    expect(screen.getByRole('radio', { name: 'channelList.bindTargetAgent' })).toBeTruthy();
    // Decision 4: saving a bot_handle change refreshes roster
    await waitFor(() => expect(refresh).toHaveBeenCalledTimes(2));
  });

  it('Decision 2a + 2b-d: matches a Telegram group when a topic is bound to the partner and reports unreadable rooms when counted > shown', async () => {
    mocks.api.getConfig.mockResolvedValue({
      platform: 'telegram',
      platforms: { enabled: ['telegram'] },
      telegram: { bot_token: 'tg-test' },
      agent_catalog: { agents: [], default_agent_name: 'vibey' },
    });
    mocks.api.telegramChats.mockResolvedValue({
      ok: true,
      channels: [
        { id: '-1001', name: 'ops-forum', supports_topics: true },
        { id: '-1002', name: 'other-group', supports_topics: false },
      ],
    });
    mocks.api.getSettings.mockResolvedValue({
      channels: {
        '-1001': { enabled: true, routing: { bot_handle: null } },
        '-1002': { enabled: true, routing: { bot_handle: null } },
      },
      threads: {
        '-1001': {
          '42': { enabled: true, routing: { bot_handle: 'cso' } },
        },
      },
      agent_catalog: { agents: [], default_agent_name: 'vibey' },
    });

    // Server counted 3 bound groups, while the page can read 1 (topic 42 inside ops-forum) -> 2 unreadable
    render(
      <InstanceAuthorizationContext.Provider
        value={{ remote: false, instanceKind: null, instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
      >
        <BotsContext.Provider value={makeBotsState({ ...csoBot, rooms: { groups: 3, direct: 0 } })}>
          <MemoryRouter initialEntries={['/settings/platforms/groups?bot=cso']}>
            <Routes>
              <Route path="/settings/platforms/groups" element={<ChannelList isPage />} />
            </Routes>
          </MemoryRouter>
        </BotsContext.Provider>
      </InstanceAuthorizationContext.Provider>,
    );

    await waitFor(() => expect(screen.getByText('ops-forum')).toBeTruthy());
    expect(screen.queryByText('other-group')).toBeNull();
    expect(screen.getByText('channelList.unreadableRooms:{"count":2}')).toBeTruthy();
  });

  it('Decision 3: empty filtered pages show partner-specific empty copy instead of untrue loaded/noUsers messages', async () => {
    mocks.api.getSettings.mockResolvedValue({
      channels: { C_GEN: { enabled: true, routing: { bot_handle: null } } },
      threads: {},
      agent_catalog: { agents: [], default_agent_name: 'vibey' },
    });
    mocks.api.getUsers.mockResolvedValue({
      ok: true,
      users: { U_BOB: { enabled: true, display_name: 'Bob', routing: { bot_handle: null } } },
    });

    const view1 = render(
      <InstanceAuthorizationContext.Provider
        value={{ remote: false, instanceKind: null, instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
      >
        <BotsContext.Provider value={makeBotsState({ ...csoBot, rooms: { groups: 0, direct: 0 } })}>
          <MemoryRouter initialEntries={['/settings/platforms/groups?bot=cso']}>
            <Routes>
              <Route path="/settings/platforms/groups" element={<ChannelList isPage />} />
            </Routes>
          </MemoryRouter>
        </BotsContext.Provider>
      </InstanceAuthorizationContext.Provider>,
    );
    await waitFor(() => expect(screen.getByText('channelList.noChannelsForBot:{"name":"首席安全官"}')).toBeTruthy());
    expect(screen.queryByText('channelList.noChannelsLoaded')).toBeNull();
    view1.unmount();

    render(
      <InstanceAuthorizationContext.Provider
        value={{ remote: false, instanceKind: null, instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
      >
        <BotsContext.Provider value={makeBotsState({ ...csoBot, rooms: { groups: 0, direct: 0 } })}>
          <MemoryRouter initialEntries={['/settings/platforms/users?bot=cso']}>
            <Routes>
              <Route path="/settings/platforms/users" element={<UserList />} />
            </Routes>
          </MemoryRouter>
        </BotsContext.Provider>
      </InstanceAuthorizationContext.Provider>,
    );
    await waitFor(() => expect(screen.getByText('userList.noUsersForBot:{"name":"首席安全官"}')).toBeTruthy());
    expect(screen.queryByText('userList.noUsers')).toBeNull();
  });

  it('UserList filters direct chats, keeps row visible on unbind, refreshes roster, counts filtered rows, and cross-links to groups', async () => {
    const refresh = vi.fn().mockResolvedValue(undefined);
    render(
      <InstanceAuthorizationContext.Provider
        value={{ remote: false, instanceKind: null, instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
      >
        <BotsContext.Provider value={makeBotsState(csoBot, refresh)}>
          <MemoryRouter initialEntries={['/settings/platforms/users?bot=cso']}>
            <LocationProbe />
            <Routes>
              <Route path="/settings/platforms/users" element={<UserList />} />
              <Route path="/settings/platforms/groups" element={<div data-testid="groups-page" />} />
            </Routes>
          </MemoryRouter>
        </BotsContext.Provider>
      </InstanceAuthorizationContext.Provider>,
    );

    await waitFor(() => expect(screen.getByText('Alice')).toBeTruthy());
    expect(screen.queryByText('Bob')).toBeNull();
    expect(refresh).toHaveBeenCalledTimes(1);
    expect(screen.getByText('userList.filteredByBot:{"name":"首席安全官"}')).toBeTruthy();

    const moreLink = screen.getByRole('link', { name: 'userList.moreGroups:{"count":2}' });
    expect(moreLink.getAttribute('href')).toBe('/settings/platforms/groups?bot=cso');

    // Expand Alice and tap Agent to unbind: Alice stays visible & roster refreshes
    fireEvent.click(screen.getByText('Alice'));
    const agentRadio = await waitFor(() => screen.getByRole('radio', { name: 'channelList.bindTargetAgent' }));
    fireEvent.click(agentRadio);
    await waitFor(() => expect(mocks.api.patchScopeSettings).toHaveBeenCalledTimes(1));
    expect(screen.getByText('Alice')).toBeTruthy();
    await waitFor(() => expect(refresh).toHaveBeenCalledTimes(2));

    // Clear filter -> shows all users
    fireEvent.click(screen.getByRole('button', { name: 'userList.clearBotFilter' }));
    await waitFor(() => expect(screen.getByText('Bob')).toBeTruthy());
    expect(screen.getByTestId('current-url').textContent).toBe('/settings/platforms/users');
  });
});
