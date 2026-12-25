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
    getUsers: vi.fn(),
    getBindCodes: vi.fn(),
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

const botsState: BotsState = {
  enabled: true,
  canManage: true,
  bots: [csoBot],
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
  refresh: vi.fn(),
  afterWrite: vi.fn(),
  botForHandle: (h) => (h === 'cso' ? csoBot : undefined),
  botForAgent: (name) => (name === 'cso' ? csoBot : undefined),
  botForSession: (sid) => (sid === 'ses_cso' ? csoBot : undefined),
  displayName: (b) => b.display_name || 'Vibey',
  holdOrder: () => () => {},
  setHideDetails: vi.fn().mockResolvedValue(true),
};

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
  mocks.api.getBindCodes.mockResolvedValue({ ok: true, bind_codes: [] });
  mocks.api.getSettings.mockImplementation(async (platform: string) => ({
    channels:
      platform === 'slack'
        ? {
            C_SEC: { enabled: true, routing: { bot_handle: 'cso' } },
            C_GEN: { enabled: true, routing: { bot_handle: null } },
          }
        : {},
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
});

afterEach(() => cleanup());

describe('Settings › 通讯平台 ?bot=<handle> filter and cross-links', () => {
  it('ChannelList filters groups by ?bot=, links to direct chats when bound, and lets the user clear the filter', async () => {
    render(
      <InstanceAuthorizationContext.Provider
        value={{ remote: false, instanceKind: null, instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
      >
        <BotsContext.Provider value={botsState}>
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
    expect(screen.getByText('channelList.filteredByBot:{"name":"首席安全官"}')).toBeTruthy();

    const moreLink = screen.getByRole('link', { name: 'channelList.moreDirectChats:{"count":1}' });
    expect(moreLink.getAttribute('href')).toBe('/settings/platforms/users?bot=cso');

    // Clear filter -> shows all groups
    fireEvent.click(screen.getByRole('button', { name: 'channelList.clearBotFilter' }));
    await waitFor(() => expect(screen.getByText('general')).toBeTruthy());
    expect(screen.getByTestId('current-url').textContent).toBe('/settings/platforms/groups');
  });

  it('UserList filters direct chats by ?bot=, links to groups when bound, and lets the user clear the filter', async () => {
    render(
      <InstanceAuthorizationContext.Provider
        value={{ remote: false, instanceKind: null, instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
      >
        <BotsContext.Provider value={botsState}>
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
    expect(screen.getByText('userList.filteredByBot:{"name":"首席安全官"}')).toBeTruthy();

    const moreLink = screen.getByRole('link', { name: 'userList.moreGroups:{"count":2}' });
    expect(moreLink.getAttribute('href')).toBe('/settings/platforms/groups?bot=cso');

    // Clear filter -> shows all users
    fireEvent.click(screen.getByRole('button', { name: 'userList.clearBotFilter' }));
    await waitFor(() => expect(screen.getByText('Bob')).toBeTruthy());
    expect(screen.getByTestId('current-url').textContent).toBe('/settings/platforms/users');
  });
});
