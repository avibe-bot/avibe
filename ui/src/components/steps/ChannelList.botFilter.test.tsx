/* @vitest-environment jsdom */

import { useState } from 'react';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';

import { BotsContext, type BotsState } from '@/context/BotsContext';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import { nextBotActivityReadOrder, type Bot } from '@/lib/bots';
import { OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';

const mocks = vi.hoisted(() => ({
  api: {
    getConfig: vi.fn(),
    getSettings: vi.fn(),
    slackChannels: vi.fn(),
    telegramChats: vi.fn(),
    discordGuilds: vi.fn(),
    discordChannels: vi.fn(),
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

const deferred = <T,>() => {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
};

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

const makeBotsState = (
  bot: Bot = csoBot,
  refresh = vi.fn().mockResolvedValue(undefined),
  rosterReadOrder = 1,
): BotsState => ({
  enabled: true,
  canManage: true,
  bots: [bot],
  loaded: true,
  listed: true,
  rosterReadOrder,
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

/** Provider harness whose `refresh()` advances `rosterReadOrder` like `BotsProvider`. */
function LiveBotsHarness({
  bot,
  onRefresh,
  holdRefresh = false,
  children,
}: {
  bot: Bot;
  onRefresh?: () => void;
  holdRefresh?: boolean;
  children: React.ReactNode;
}) {
  const [rosterOrder, setRosterOrder] = useState(1);
  const refresh = () => {
    onRefresh?.();
    if (!holdRefresh) {
      setRosterOrder(nextBotActivityReadOrder());
    }
    return Promise.resolve();
  };
  return (
    <BotsContext.Provider value={makeBotsState(bot, refresh, rosterOrder)}>
      {children}
    </BotsContext.Provider>
  );
}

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
  mocks.api.discordGuilds.mockResolvedValue({ ok: true, guilds: [] });
  mocks.api.discordChannels.mockResolvedValue({ ok: true, channels: [] });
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
  mocks.api.patchScopeSettings.mockImplementation(async (req: {
    id?: string;
    changes?: { enabled?: boolean; require_mention?: boolean; routing?: Record<string, unknown> };
  }) => ({
    ok: true,
    settings: {
      enabled: req.changes?.enabled ?? true,
      require_mention: req.changes?.require_mention ?? false,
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
    await waitFor(() => expect(refresh).toHaveBeenCalledTimes(1));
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

  it('Decision A: while reads are held open on ChannelList or UserList, neither "noChannelsForBot" nor "noUsersForBot" stands on the page', async () => {
    const pendingConfig = deferred<unknown>();
    mocks.api.getConfig.mockReturnValue(pendingConfig.promise);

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
    expect(screen.queryByText(/channelList\.noChannelsForBot/)).toBeNull();
    expect(screen.getByText('common.loading')).toBeTruthy();
    view1.unmount();

    const view2 = render(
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
    expect(screen.queryByText(/userList\.noUsersForBot/)).toBeNull();
    expect(screen.getByText('common.loading')).toBeTruthy();
    // Config not settled yet -> getUsers must NOT have run with fallback 'slack'
    expect(mocks.api.getUsers).not.toHaveBeenCalled();
    view2.unmount();
  });

  it('Decision 1 + 4 + B1: unbinding under ?bot= keeps row open, refreshes roster, and shows NO unreadableRooms while roster refresh is held open', async () => {
    const refreshSpy = vi.fn();
    render(
      <InstanceAuthorizationContext.Provider
        value={{ remote: false, instanceKind: null, instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
      >
        <LiveBotsHarness
          bot={{ ...csoBot, rooms: { groups: 1, direct: 0 } }}
          onRefresh={refreshSpy}
          holdRefresh
        >
          <MemoryRouter initialEntries={['/settings/platforms/groups?bot=cso']}>
            <Routes>
              <Route path="/settings/platforms/groups" element={<ChannelList isPage />} />
            </Routes>
          </MemoryRouter>
        </LiveBotsHarness>
      </InstanceAuthorizationContext.Provider>,
    );

    await waitFor(() => expect(screen.getByText('sec-alerts')).toBeTruthy());
    await waitFor(() => expect(refreshSpy).toHaveBeenCalledTimes(1));

    // Open the channel row and click Agent (unbinds bot_handle -> null)
    fireEvent.click(screen.getByText('sec-alerts'));
    const agentRadio = await waitFor(() =>
      screen.getByRole('radio', { name: 'channelList.bindTargetAgent' }),
    );
    fireEvent.click(agentRadio);

    await waitFor(() => expect(mocks.api.patchScopeSettings).toHaveBeenCalledTimes(1));
    expect(screen.getByText('sec-alerts')).toBeTruthy();
    expect(screen.getByRole('radio', { name: 'channelList.bindTargetAgent' })).toBeTruthy();
    await waitFor(() => expect(refreshSpy).toHaveBeenCalledTimes(2));

    // Roster refresh is held open (rosterReadOrder still behind lastBindingSaveOrder),
    // so NO false "还有 1 个现在读不到" line appears!
    expect(screen.queryByText(/channelList\.unreadableRooms/)).toBeNull();
  });

  it('Decision B2: two quick edits where the first binding save finishes after the second still trigger a roster refresh', async () => {
    type SaveReply = { ok: boolean; settings: Record<string, unknown> };
    const firstSave = deferred<SaveReply>();
    const secondSave = deferred<SaveReply>();
    mocks.api.patchScopeSettings
      .mockReturnValueOnce(firstSave.promise)
      .mockReturnValueOnce(secondSave.promise);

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
    await waitFor(() => expect(refresh).toHaveBeenCalledTimes(1));
    refresh.mockClear();

    fireEvent.click(screen.getByText('sec-alerts'));
    // Edit 1: unbind partner (bot_handle: null)
    const agentRadio = await waitFor(() =>
      screen.getByRole('radio', { name: 'channelList.bindTargetAgent' }),
    );
    fireEvent.click(agentRadio);
    // Edit 2 immediately before Edit 1 finishes: toggle require_mention (does NOT change bot_handle)
    const mentionSwitch = screen.getByRole('switch', { name: 'channelList.requireMention' });
    fireEvent.click(mentionSwitch);

    await waitFor(() => expect(mocks.api.patchScopeSettings).toHaveBeenCalledTimes(2));

    // Edit 1 resolves after Edit 2 started -> hits stale-version early return,
    // yet MUST still refresh roster because Edit 1 itself changed bot_handle!
    await act(async () => {
      firstSave.resolve({ ok: true, settings: { enabled: true, routing: { bot_handle: null } } });
      secondSave.resolve({ ok: true, settings: { enabled: true, require_mention: true, routing: { bot_handle: null } } });
    });

    await waitFor(() => expect(refresh).toHaveBeenCalledTimes(1));
  });

  it('Decision 2a + 2b-d + A: matches a Telegram topic, reports unreadable rooms once roster is fresh, and never draws noChannelsForBot beside unreadableRooms', async () => {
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
        <LiveBotsHarness bot={{ ...csoBot, rooms: { groups: 3, direct: 0 } }}>
          <MemoryRouter initialEntries={['/settings/platforms/groups?bot=cso']}>
            <Routes>
              <Route path="/settings/platforms/groups" element={<ChannelList isPage />} />
            </Routes>
          </MemoryRouter>
        </LiveBotsHarness>
      </InstanceAuthorizationContext.Provider>,
    );

    await waitFor(() => expect(screen.getByText('ops-forum')).toBeTruthy());
    expect(screen.queryByText('other-group')).toBeNull();
    await waitFor(() => expect(screen.getByText('channelList.unreadableRooms:{"count":2}')).toBeTruthy());
  });

  it('Decision 3 + A: empty filtered pages show partner-specific empty copy once finished with nothing unreadable, and omit it when unreadable > 0', async () => {
    mocks.api.getSettings.mockResolvedValue({
      channels: { C_GEN: { enabled: true, routing: { bot_handle: null } } },
      threads: {},
      agent_catalog: { agents: [], default_agent_name: 'vibey' },
    });
    mocks.api.getUsers.mockResolvedValue({
      ok: true,
      users: { U_BOB: { enabled: true, display_name: 'Bob', routing: { bot_handle: null } } },
    });

    // 1. 0 counted, 0 shown -> shows noChannelsForBot
    const view1 = render(
      <InstanceAuthorizationContext.Provider
        value={{ remote: false, instanceKind: null, instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
      >
        <LiveBotsHarness bot={{ ...csoBot, rooms: { groups: 0, direct: 0 } }}>
          <MemoryRouter initialEntries={['/settings/platforms/groups?bot=cso']}>
            <Routes>
              <Route path="/settings/platforms/groups" element={<ChannelList isPage />} />
            </Routes>
          </MemoryRouter>
        </LiveBotsHarness>
      </InstanceAuthorizationContext.Provider>,
    );
    await waitFor(() => expect(screen.getByText('channelList.noChannelsForBot:{"name":"首席安全官"}')).toBeTruthy());
    expect(screen.queryByText('channelList.noChannelsLoaded')).toBeNull();
    view1.unmount();

    // 2. 2 counted, 0 readable -> shows unreadableRooms and MUST NOT draw noChannelsForBot beside it
    const view2 = render(
      <InstanceAuthorizationContext.Provider
        value={{ remote: false, instanceKind: null, instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
      >
        <LiveBotsHarness bot={{ ...csoBot, rooms: { groups: 2, direct: 0 } }}>
          <MemoryRouter initialEntries={['/settings/platforms/groups?bot=cso']}>
            <Routes>
              <Route path="/settings/platforms/groups" element={<ChannelList isPage />} />
            </Routes>
          </MemoryRouter>
        </LiveBotsHarness>
      </InstanceAuthorizationContext.Provider>,
    );
    await waitFor(() => expect(screen.getByText('channelList.unreadableRooms:{"count":2}')).toBeTruthy());
    expect(screen.queryByText(/channelList\.noChannelsForBot/)).toBeNull();
    view2.unmount();

    // 3. UserList: 0 counted, 0 shown -> shows noUsersForBot
    render(
      <InstanceAuthorizationContext.Provider
        value={{ remote: false, instanceKind: null, instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
      >
        <LiveBotsHarness bot={{ ...csoBot, rooms: { groups: 0, direct: 0 } }}>
          <MemoryRouter initialEntries={['/settings/platforms/users?bot=cso']}>
            <Routes>
              <Route path="/settings/platforms/users" element={<UserList />} />
            </Routes>
          </MemoryRouter>
        </LiveBotsHarness>
      </InstanceAuthorizationContext.Provider>,
    );
    await waitFor(() => expect(screen.getByText('userList.noUsersForBot:{"name":"首席安全官"}')).toBeTruthy());
    expect(screen.queryByText('userList.noUsers')).toBeNull();
  });

  it('UserList filters direct chats, keeps row visible on unbind, refreshes roster, counts filtered rows, and cross-links to groups', async () => {
    const refreshSpy = vi.fn();
    render(
      <InstanceAuthorizationContext.Provider
        value={{ remote: false, instanceKind: null, instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
      >
        <LiveBotsHarness bot={csoBot} onRefresh={refreshSpy} holdRefresh>
          <MemoryRouter initialEntries={['/settings/platforms/users?bot=cso']}>
            <LocationProbe />
            <Routes>
              <Route path="/settings/platforms/users" element={<UserList />} />
              <Route path="/settings/platforms/groups" element={<div data-testid="groups-page" />} />
            </Routes>
          </MemoryRouter>
        </LiveBotsHarness>
      </InstanceAuthorizationContext.Provider>,
    );

    await waitFor(() => expect(screen.getByText('Alice')).toBeTruthy());
    expect(screen.queryByText('Bob')).toBeNull();
    await waitFor(() => expect(refreshSpy).toHaveBeenCalledTimes(1));
    expect(screen.getByText('userList.filteredByBot:{"name":"首席安全官"}')).toBeTruthy();

    const moreLink = screen.getByRole('link', { name: 'userList.moreGroups:{"count":2}' });
    expect(moreLink.getAttribute('href')).toBe('/settings/platforms/groups?bot=cso');

    // Expand Alice and tap Agent to unbind: Alice stays visible, roster refreshes, no false unreadableRooms line
    fireEvent.click(screen.getByText('Alice'));
    const agentRadio = await waitFor(() => screen.getByRole('radio', { name: 'channelList.bindTargetAgent' }));
    fireEvent.click(agentRadio);
    await waitFor(() => expect(mocks.api.patchScopeSettings).toHaveBeenCalledTimes(1));
    expect(screen.getByText('Alice')).toBeTruthy();
    await waitFor(() => expect(refreshSpy).toHaveBeenCalledTimes(2));
    expect(screen.queryByText(/userList\.unreadableRooms/)).toBeNull();

    // Clear filter -> shows all users
    fireEvent.click(screen.getByRole('button', { name: 'userList.clearBotFilter' }));
    await waitFor(() => expect(screen.getByText('Bob')).toBeTruthy());
    expect(screen.getByTestId('current-url').textContent).toBe('/settings/platforms/users');
  });

  it('Decision A1: with platforms.enabled [] and no filter, ChannelList settles in noChannelsLoaded instead of spinning on loading forever', async () => {
    mocks.api.getConfig.mockResolvedValue({
      platform: 'avibe',
      platforms: { enabled: [] },
      agent_catalog: { agents: [], default_agent_name: 'vibey' },
    });

    render(
      <InstanceAuthorizationContext.Provider
        value={{ remote: false, instanceKind: null, instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
      >
        <BotsContext.Provider value={makeBotsState(csoBot)}>
          <MemoryRouter initialEntries={['/settings/platforms/groups']}>
            <Routes>
              <Route path="/settings/platforms/groups" element={<ChannelList isPage />} />
            </Routes>
          </MemoryRouter>
        </BotsContext.Provider>
      </InstanceAuthorizationContext.Provider>,
    );

    await waitFor(() => expect(screen.getByText('channelList.noChannelsLoaded')).toBeTruthy());
    expect(screen.queryByText('common.loading')).toBeNull();
  });

  it('Decision A2: Discord alone with guild allowlist only in settings re-runs all-platforms load, settles cleanly, and refreshes roster', async () => {
    const refreshSpy = vi.fn();
    mocks.api.getConfig.mockResolvedValue({
      platform: 'discord',
      platforms: { enabled: ['discord'] },
      discord: { bot_token: 'discord-test' },
      agent_catalog: { agents: [], default_agent_name: 'vibey' },
    });
    mocks.api.getSettings.mockResolvedValue({
      channels: {},
      guild_allowlist: ['G_OPS'],
      agent_catalog: { agents: [], default_agent_name: 'vibey' },
    });
    mocks.api.discordGuilds.mockResolvedValue({
      ok: true,
      guilds: [{ id: 'G_OPS', name: 'Ops Guild' }],
    });
    mocks.api.discordChannels.mockResolvedValue({
      ok: true,
      channels: [{ id: 'DC_1', name: 'ops-alerts', type: 0 }],
    });

    render(
      <InstanceAuthorizationContext.Provider
        value={{ remote: false, instanceKind: null, instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
      >
        <LiveBotsHarness bot={{ ...csoBot, rooms: { groups: 0, direct: 0 } }} onRefresh={refreshSpy}>
          <MemoryRouter initialEntries={['/settings/platforms/groups?bot=cso']}>
            <Routes>
              <Route path="/settings/platforms/groups" element={<ChannelList isPage />} />
            </Routes>
          </MemoryRouter>
        </LiveBotsHarness>
      </InstanceAuthorizationContext.Provider>,
    );

    await waitFor(() =>
      expect(screen.getByText('channelList.noChannelsForBot:{"name":"首席安全官"}')).toBeTruthy(),
    );
    expect(mocks.api.discordChannels).toHaveBeenCalledWith('discord-test', 'G_OPS', false, false);
    await waitFor(() => expect(refreshSpy).toHaveBeenCalled());
  });

  it('Decision A3: while known count > 0 and roster is not fresh yet, empty filtered ChannelList and UserList show readFailed instead of noChannelsForBot/noUsersForBot', async () => {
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
        <LiveBotsHarness bot={{ ...csoBot, rooms: { groups: 2, direct: 0 } }} holdRefresh>
          <MemoryRouter initialEntries={['/settings/platforms/groups?bot=cso']}>
            <Routes>
              <Route path="/settings/platforms/groups" element={<ChannelList isPage />} />
            </Routes>
          </MemoryRouter>
        </LiveBotsHarness>
      </InstanceAuthorizationContext.Provider>,
    );
    await waitFor(() => expect(screen.getByText('bots.settings.readFailed')).toBeTruthy());
    expect(screen.queryByText(/channelList\.noChannelsForBot/)).toBeNull();
    view1.unmount();

    render(
      <InstanceAuthorizationContext.Provider
        value={{ remote: false, instanceKind: null, instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
      >
        <LiveBotsHarness bot={{ ...csoBot, rooms: { groups: 0, direct: 1 } }} holdRefresh>
          <MemoryRouter initialEntries={['/settings/platforms/users?bot=cso']}>
            <Routes>
              <Route path="/settings/platforms/users" element={<UserList />} />
            </Routes>
          </MemoryRouter>
        </LiveBotsHarness>
      </InstanceAuthorizationContext.Provider>,
    );
    await waitFor(() => expect(screen.getByText('bots.settings.readFailed')).toBeTruthy());
    expect(screen.queryByText(/userList\.noUsersForBot/)).toBeNull();
  });
});
