/* @vitest-environment jsdom */

import type { TFunction } from 'i18next';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { BotsContext, type BotsState } from '@/context/BotsContext';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import { createSettingsApi } from '@/lib/apiClient/domains/settingsApi';
import { createApiTransport } from '@/lib/apiClient/transport';
import { nextBotActivityReadOrder, type Bot } from '@/lib/bots';
import { OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock('@/lib/apiFetch', () => ({ apiFetch }));

const showToast = vi.hoisted(() => vi.fn());
const patchScopeSettings = vi.hoisted(() => vi.fn());

const apiHolder = vi.hoisted(() => ({ current: null as Record<string, unknown> | null }));
vi.mock('@/context/ApiContext', async (original) => ({
  ...(await original<typeof import('@/context/ApiContext')>()),
  useApi: () => apiHolder.current,
}));
vi.mock('@/context/ToastContext', () => ({ useToast: () => ({ showToast }) }));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, values?: Record<string, unknown>) =>
      values ? `${key}:${JSON.stringify(values)}` : key,
  }),
}));

import { ChannelList } from './ChannelList';

const jsonResponse = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });

const csoBot: Bot = {
  handle: 'cso',
  display_name: 'CSO',
  avatar: null,
  role: 'Security',
  agent_name: 'cso',
  session_id: 'ses_cso',
  builtin: false,
  hide_details: false,
  rooms: { groups: 1, direct: 0 },
};

const makeBotsState = (bot: Bot = csoBot): BotsState => ({
  enabled: true,
  canManage: true,
  bots: [bot],
  loaded: true,
  listed: true,
  rosterReadOrder: nextBotActivityReadOrder(),
  limit: null,
  atLimit: false,
  mainBotUnavailable: null,
  mainBot: null,
  statusBySession: {},
  profileRequest: null,
  openProfile: vi.fn(),
  closeProfile: vi.fn(),
  afterWrite: vi.fn(),
  refresh: vi.fn().mockResolvedValue(undefined),
  botForHandle: (handle) => (handle === bot.handle ? bot : undefined),
  botForSession: () => undefined,
  botForAgent: () => undefined,
  displayName: (b) => b.display_name || b.handle,
});

const buildRealSettingsApi = (overrides: Record<string, unknown> = {}) => {
  const transport = createApiTransport({
    showToast,
    tRef: { current: ((k: string) => k) as TFunction },
  });
  const settings = createSettingsApi(transport);
  return {
    getConfig: vi.fn(),
    getSettings: vi.fn(),
    slackChannels: settings.slackChannels,
    discordChannels: settings.discordChannels,
    discordGuilds: vi.fn().mockResolvedValue({ ok: true, guilds: [{ id: 'G1', name: 'Guild 1' }, { id: 'G2', name: 'Guild 2' }] }),
    telegramChats: settings.telegramChats,
    larkChats: settings.larkChats,
    patchScopeSettings,
    saveSettings: vi.fn(),
    deleteChannel: vi.fn(),
    ...overrides,
  };
};

const renderPage = (entry = '/settings/platforms/groups') =>
  render(
    <InstanceAuthorizationContext.Provider
      value={{ remote: false, instanceKind: null, instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
    >
      <BotsContext.Provider value={makeBotsState()}>
        <MemoryRouter initialEntries={[entry]}>
          <Routes>
            <Route path="/settings/platforms/groups" element={<ChannelList isPage />} />
          </Routes>
        </MemoryRouter>
      </BotsContext.Provider>
    </InstanceAuthorizationContext.Provider>,
  );

beforeEach(() => {
  vi.spyOn(console, 'error').mockImplementation(() => {});
  apiFetch.mockReset();
  showToast.mockReset();
  patchScopeSettings.mockReset();
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('ChannelList failed-read isolation, All-tab fallback, tab counts, and config retry', () => {
  it('1) never shows or saves Slack rows on a failed Discord tab, or Guild 1 rows on a failed Guild 2 read', async () => {
    const api = buildRealSettingsApi();
    api.getConfig.mockResolvedValue({
      platform: 'slack',
      platforms: { enabled: ['slack', 'discord'] },
      slack: { has_bot_token: true, bot_token: 'xoxb-slack' },
      discord: { has_bot_token: true, bot_token: 'discord-tok', guild_allowlist: ['G1', 'G2'] },
    });
    api.getSettings.mockImplementation(async (p: string) => {
      if (p === 'slack') {
        return {
          channels: { C_SLACK_1: { enabled: true, routing: {} } },
          agent_catalog: { agents: [] },
        };
      }
      return {
        guilds: { G1: { allow: true }, G2: { allow: true } },
        channels: { D_G1_1: { enabled: true, routing: {} } },
        agent_catalog: { agents: [] },
      };
    });

    let discordG1ShouldSucceed = false;
    apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === '/api/slack/channels') {
        return jsonResponse({ ok: true, channels: [{ id: 'C_SLACK_1', name: 'slack-general' }] });
      }
      if (path === '/api/discord/channels') {
        const body = JSON.parse(String(init?.body || '{}')) as { guild_id?: string };
        if (body.guild_id === 'G1' && discordG1ShouldSucceed) {
          return jsonResponse({ ok: true, channels: [{ id: 'D_G1_1', name: 'guild1-ops', type: 0 }] });
        }
        return jsonResponse({ ok: false, error: 'discord unavailable' }, 400);
      }
      return jsonResponse({ ok: true });
    });
    apiHolder.current = api;

    renderPage();

    // Open Slack tab and confirm Slack's channel is listed.
    fireEvent.click(await screen.findByRole('button', { name: /Slack/i }));
    expect(await screen.findByText('slack-general')).toBeTruthy();

    // Switch to Discord tab (G1 returns HTTP 400): Slack's row MUST NOT appear under Discord,
    // no toast fires, and no save can go out for the foreign Slack id.
    fireEvent.click(screen.getByRole('button', { name: /Discord/i }));
    await waitFor(() => expect(screen.getByRole('alert').textContent).toContain('waits.loadErrorInitial'));
    expect(screen.queryByText('slack-general')).toBeNull();
    expect(showToast).not.toHaveBeenCalled();
    expect(patchScopeSettings).not.toHaveBeenCalled();

    // Now let Discord G1 succeed on Retry, then switch to G2 which returns HTTP 400:
    // G1's channel MUST NOT linger under G2.
    discordG1ShouldSucceed = true;
    fireEvent.click(screen.getByRole('button', { name: 'common.retry' }));
    expect(await screen.findByText('guild1-ops')).toBeTruthy();

    const guildSelect = await screen.findByDisplayValue('Guild 1');
    fireEvent.change(guildSelect, { target: { value: 'G2' } });
    await waitFor(() => expect(screen.getByRole('alert').textContent).toContain('waits.loadErrorInitial'));
    expect(screen.queryByText('guild1-ops')).toBeNull();
    expect(patchScopeSettings).not.toHaveBeenCalled();
  });

  it('2) keeps the current platform visible on the All tab when its single-platform read fails but the aggregate read succeeds', async () => {
    const api = buildRealSettingsApi();
    api.getConfig.mockResolvedValue({
      platform: 'slack',
      platforms: { enabled: ['slack', 'discord'] },
      slack: { has_bot_token: true, bot_token: 'xoxb-slack' },
      discord: { has_bot_token: true, bot_token: 'discord-tok', guild_allowlist: ['G1'] },
    });
    api.getSettings.mockImplementation(async (p: string) => ({
      guilds: p === 'discord' ? { G1: { allow: true } } : undefined,
      channels:
        p === 'slack'
          ? { C_SLACK_AGG: { enabled: true, routing: {} } }
          : { D_DISC_AGG: { enabled: true, routing: {} } },
      agent_catalog: { agents: [] },
    }));

    // First /api/slack/channels call (single-platform mount effect) fails with 500;
    // second /api/slack/channels call (aggregate All-tab read) succeeds.
    let slackCalls = 0;
    apiFetch.mockImplementation(async (path: string) => {
      if (path === '/api/slack/channels') {
        slackCalls += 1;
        if (slackCalls === 1) return jsonResponse({ ok: false, error: 'single-platform blip' }, 500);
        return jsonResponse({ ok: true, channels: [{ id: 'C_SLACK_AGG', name: 'slack-agg' }] });
      }
      if (path === '/api/discord/channels') {
        return jsonResponse({ ok: true, channels: [{ id: 'D_DISC_AGG', name: 'discord-agg', type: 0 }] });
      }
      return jsonResponse({ ok: true });
    });
    apiHolder.current = api;

    renderPage();

    expect(await screen.findByText('slack-agg')).toBeTruthy();
    expect(await screen.findByText('discord-agg')).toBeTruthy();
  });

  it('3) hides 0 pills on the All and platform tabs before first answer and after initial failure, then shows counts on success', async () => {
    const api = buildRealSettingsApi();
    api.getConfig.mockResolvedValue({
      platform: 'slack',
      platforms: { enabled: ['slack'] },
      slack: { has_bot_token: true, bot_token: 'xoxb-slack' },
    });
    api.getSettings.mockResolvedValue({
      channels: { C1: { enabled: true, routing: {} } },
      agent_catalog: { agents: [] },
    });

    const pending: Array<(r: Response) => void> = [];
    let callCount = 0;
    apiFetch.mockImplementation(async (path: string) => {
      if (path === '/api/slack/channels') {
        callCount += 1;
        if (callCount <= 2) {
          return new Promise<Response>((resolve) => {
            pending.push(resolve);
          });
        }
        return jsonResponse({ ok: true, channels: [{ id: 'C1', name: 'general' }] });
      }
      return jsonResponse({ ok: true });
    });
    apiHolder.current = api;

    renderPage();

    const allTab = await screen.findByRole('button', { name: /channelList\.allChannelsTab/ });
    const slackTab = await screen.findByRole('button', { name: /Slack/i });
    await waitFor(() => expect(pending.length).toBeGreaterThanOrEqual(2));
    // Before any answer: no 0 pill on either tab.
    expect(allTab.textContent).not.toContain('0');
    expect(slackTab.textContent).not.toContain('0');

    // Initial read fails with 400: still no 0 pill on either tab.
    apiFetch.mockImplementation(async () => jsonResponse({ ok: false, error: 'down' }, 400));
    await act(async () => {
      for (const resolve of pending.splice(0)) {
        resolve(jsonResponse({ ok: false, error: 'down' }, 400));
      }
      await Promise.resolve();
    });
    await waitFor(() => expect(screen.getByRole('alert').textContent).toContain('waits.loadErrorInitial'));
    expect(allTab.textContent).not.toContain('0');
    expect(slackTab.textContent).not.toContain('0');

    // Retry succeeds: real count 1 appears on both tabs.
    apiFetch.mockImplementation(async () => jsonResponse({ ok: true, channels: [{ id: 'C1', name: 'general' }] }));
    fireEvent.click(screen.getByRole('button', { name: 'common.retry' }));
    expect(await screen.findByText('general')).toBeTruthy();
    await waitFor(() => {
      expect(allTab.textContent).toContain('1');
      expect(slackTab.textContent).toContain('1');
    });
  });

  it('4) does not carry Slack failure flag onto an unconfigured platform tab in wizard mode', async () => {
    const api = buildRealSettingsApi();
    api.getSettings.mockResolvedValue({ channels: {}, agent_catalog: { agents: [] } });
    apiFetch.mockImplementation(async () => jsonResponse({ ok: false, error: 'slack failed' }, 400));
    apiHolder.current = api;

    render(
      <InstanceAuthorizationContext.Provider
        value={{ remote: false, instanceKind: null, instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
      >
        <BotsContext.Provider value={makeBotsState()}>
          <MemoryRouter>
            <ChannelList
              wizardPlatforms={['slack', 'telegram']}
              data={{ slack: { bot_token: 'xoxb-slack', has_bot_token: true }, telegram: { bot_token: '' } }}
            />
          </MemoryRouter>
        </BotsContext.Provider>
      </InstanceAuthorizationContext.Provider>,
    );

    await waitFor(() => expect(screen.getByRole('alert').textContent).toContain('waits.loadErrorInitial'));
    expect(showToast).not.toHaveBeenCalled();

    // Switch to Telegram (which has no token): must show addTokenFirst, NOT Slack's failure banner.
    fireEvent.click(screen.getByRole('button', { name: /Telegram/i }));
    expect(await screen.findByText('channelList.addTokenFirst')).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('5) recovers via the Rescan button after an initial getConfig failure (including under ?bot= filter)', async () => {
    const api = buildRealSettingsApi();
    api.getConfig
      .mockRejectedValueOnce(Object.assign(new Error('config down'), { status: 500 }))
      .mockResolvedValue({
        platform: 'slack',
        platforms: { enabled: ['slack'] },
        slack: { has_bot_token: true, bot_token: 'xoxb-slack' },
      });
    api.getSettings.mockResolvedValue({
      channels: { C_BOT: { enabled: true, routing: { bot_handle: 'cso' } } },
      agent_catalog: { agents: [] },
    });
    apiFetch.mockImplementation(async () => jsonResponse({ ok: true, channels: [{ id: 'C_BOT', name: 'cso-room' }] }));
    apiHolder.current = api;

    renderPage('/settings/platforms/groups?bot=cso');

    expect(await screen.findByText('bots.settings.readFailed')).toBeTruthy();
    expect(api.getConfig).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole('button', { name: /channelList\.rescan/ }));
    await waitFor(() => expect(api.getConfig).toHaveBeenCalledTimes(2));
    expect(await screen.findByText('cso-room')).toBeTruthy();
  });

  it('6) Rescan on All shows a newly discovered group for a platform previously opened on its own tab, and 403 on All removes it', async () => {
    const api = buildRealSettingsApi();
    api.getConfig.mockResolvedValue({
      platform: 'slack',
      platforms: { enabled: ['slack', 'telegram'] },
      slack: { has_bot_token: true, bot_token: 'xoxb-slack' },
      telegram: { has_bot_token: true, bot_token: 'tg-tok' },
    });
    api.getSettings.mockImplementation(async (p: string) => ({
      channels:
        p === 'telegram'
          ? {
              TG_1: { enabled: true, routing: {} },
              TG_2: { enabled: true, routing: {} },
            }
          : { SLACK_1: { enabled: true, routing: {} } },
      threads: p === 'telegram' ? {} : undefined,
      agent_catalog: { agents: [] },
    }));

    let tgMode: 'initial' | 'with-new' | 'refused' = 'initial';
    apiFetch.mockImplementation(async (path: string) => {
      if (path === '/api/slack/channels') {
        return jsonResponse({ ok: true, channels: [{ id: 'SLACK_1', name: 'slack-main' }] });
      }
      if (path === '/api/telegram/chats') {
        if (tgMode === 'refused') return jsonResponse({ ok: false, error: 'forbidden' }, 403);
        if (tgMode === 'with-new') {
          return jsonResponse({
            ok: true,
            channels: [
              { id: 'TG_1', name: 'tg-old' },
              { id: 'TG_2', name: 'tg-new' },
            ],
          });
        }
        return jsonResponse({ ok: true, channels: [{ id: 'TG_1', name: 'tg-old' }] });
      }
      return jsonResponse({ ok: true });
    });
    apiHolder.current = api;

    renderPage();
    expect(await screen.findByText('tg-old')).toBeTruthy();

    // Open Telegram tab so channelScopes['telegram'] caches ['tg-old'].
    fireEvent.click(screen.getByRole('button', { name: /Telegram/i }));
    expect(await screen.findByText('tg-old')).toBeTruthy();

    // Return to All tab, then Rescan: fresh joint read brings tg-new — it MUST show over the older own scope.
    fireEvent.click(screen.getByRole('button', { name: /channelList\.allChannelsTab/ }));
    await waitFor(() => expect(screen.getByText('tg-old')).toBeTruthy());
    tgMode = 'with-new';
    fireEvent.click(screen.getByRole('button', { name: /channelList\.rescan/ }));
    expect(await screen.findByText('tg-new')).toBeTruthy();

    // Next Rescan on All returns 403 for Telegram: both joint and own cached rows MUST be removed.
    tgMode = 'refused';
    fireEvent.click(screen.getByRole('button', { name: /channelList\.rescan/ }));
    await waitFor(() => expect(screen.queryByText('tg-old')).toBeNull());
    expect(screen.queryByText('tg-new')).toBeNull();
  });

  it('7) keeps known rows, count pill, and header count while showing waits.loadError when a platform own read fails after a good All read', async () => {
    const api = buildRealSettingsApi();
    api.getConfig.mockResolvedValue({
      platform: 'slack',
      platforms: { enabled: ['slack', 'telegram'] },
      slack: { has_bot_token: true, bot_token: 'xoxb-slack' },
      telegram: { has_bot_token: true, bot_token: 'tg-tok' },
    });
    api.getSettings.mockImplementation(async (p: string) => ({
      channels:
        p === 'telegram'
          ? {
              TG_1: { enabled: true, routing: {} },
              TG_2: { enabled: true, routing: {} },
            }
          : { SLACK_1: { enabled: true, routing: {} } },
      threads: p === 'telegram' ? {} : undefined,
      agent_catalog: { agents: [] },
    }));

    let failTelegramOwnRead = false;
    apiFetch.mockImplementation(async (path: string) => {
      if (path === '/api/slack/channels') {
        return jsonResponse({ ok: true, channels: [{ id: 'SLACK_1', name: 'slack-main' }] });
      }
      if (path === '/api/telegram/chats') {
        if (failTelegramOwnRead) return jsonResponse({ ok: false, error: 'telegram blip' }, 500);
        return jsonResponse({
          ok: true,
          channels: [
            { id: 'TG_1', name: 'tg-one' },
            { id: 'TG_2', name: 'tg-two' },
          ],
        });
      }
      return jsonResponse({ ok: true });
    });
    apiHolder.current = api;

    renderPage();
    expect(await screen.findByText('tg-one')).toBeTruthy();
    expect(await screen.findByText('tg-two')).toBeTruthy();

    // Open Telegram tab while Telegram's own read fails with 500:
    // the 2 known rows and count MUST stay (never drop to 0) with waits.loadError + Retry.
    failTelegramOwnRead = true;
    const tgTab = screen.getByRole('button', { name: /Telegram/i });
    fireEvent.click(tgTab);
    await waitFor(() => expect(screen.getByRole('alert').textContent).toContain('waits.loadError'));
    expect(screen.getByText('tg-one')).toBeTruthy();
    expect(screen.getByText('tg-two')).toBeTruthy();
    expect(tgTab.textContent).toContain('2');
    expect(tgTab.textContent).not.toContain('0');
    expect(screen.getByText(/channelList\.headerSummaryPlatform.*"active":2,"discovered":2/)).toBeTruthy();
  });

  it('8) keeps an in-flight platform read alive when the user clicks that platform tab while it is still loading', async () => {
    const api = buildRealSettingsApi();
    api.getConfig.mockResolvedValue({
      platform: 'slack',
      platforms: { enabled: ['slack'] },
      slack: { has_bot_token: true, bot_token: 'xoxb-slack' },
    });
    api.getSettings.mockResolvedValue({
      channels: { C_HOLD: { enabled: true, routing: {} } },
      agent_catalog: { agents: [] },
    });

    const pending: Array<(r: Response) => void> = [];
    apiFetch.mockImplementation(async (path: string) => {
      if (path === '/api/slack/channels') {
        return new Promise<Response>((resolve) => {
          pending.push(resolve);
        });
      }
      return jsonResponse({ ok: true });
    });
    apiHolder.current = api;

    renderPage();

    const slackTab = await screen.findByRole('button', { name: /Slack/i });
    await waitFor(() => expect(pending.length).toBeGreaterThanOrEqual(1));

    // User clicks the Slack tab while the initial Slack read is still in flight.
    fireEvent.click(slackTab);

    // The held read resolves: its rows MUST land and stand on the Slack tab (never dropped to empty).
    await act(async () => {
      for (const resolve of pending.splice(0)) {
        resolve(jsonResponse({ ok: true, channels: [{ id: 'C_HOLD', name: 'held-slack-room' }] }));
      }
      await Promise.resolve();
    });

    expect(await screen.findByText('held-slack-room')).toBeTruthy();
    expect(screen.queryByText('channelList.noChannelsLoaded')).toBeNull();
  });
});
