/* @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter, useLocation } from 'react-router-dom';

import { BotsContext, type BotsState } from '@/context/BotsContext';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import type { BotCard } from '@/lib/apiClient/types';
import { nextBotActivityReadOrder, type Bot, type BotRooms } from '@/lib/bots';
import { RouteSurfaceActiveContext } from '@/lib/routeSurfaceActivity';
import { OWNER_INSTANCE_CAPABILITIES, type InstanceCapabilities } from '@/lib/sessionInfo';

import { PartnerSettingsRows } from './PartnerSettingsRows';
import { usePartnerSettingsMeta } from './usePartnerSettingsMeta';

const mocks = vi.hoisted(() => ({
  api: {
    getBotCard: vi.fn(),
    getConfig: vi.fn(),
  },
}));

vi.mock('@/context/ApiContext', async () => {
  const actual = await vi.importActual<typeof import('@/context/ApiContext')>('@/context/ApiContext');
  return { ...actual, useApi: () => mocks.api };
});

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, values?: Record<string, unknown>) => {
      if (key === 'bots.removeConfirm.stops.groups') return `${values?.count} 个群`;
      if (key === 'bots.removeConfirm.stops.direct') return `${values?.count} 个私聊`;
      if (key === 'bots.removeConfirm.stops.groupsAndDirect') return `${values?.groups}和 ${values?.direct}`;
      return values ? `${key}:${JSON.stringify(values)}` : key;
    },
  }),
}));

const deferred = <T,>() => {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
};

const makeBot = (handle: string, rooms?: BotRooms | null, builtin = false): Bot => ({
  handle,
  display_name: builtin ? '' : handle.toUpperCase(),
  avatar: null,
  role: 'Partner',
  agent_name: handle,
  session_id: `ses_${handle}`,
  builtin,
  hide_details: false,
  ...(rooms !== undefined ? { rooms } : {}),
});

const makeBotsState = (bots: Bot[], rosterReadOrder = 1): BotsState => ({
  enabled: true,
  canManage: true,
  bots,
  loaded: true,
  listed: true,
  rosterReadOrder,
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
  setHideDetails: vi.fn().mockResolvedValue(true),
});

const Harness = ({
  handle,
  onNavigate,
}: {
  handle: string | null;
  onNavigate?: (href: string) => void;
}) => {
  const meta = usePartnerSettingsMeta(handle);
  const loc = useLocation();
  return (
    <div>
      <span data-testid="loc">{loc.pathname + loc.search}</span>
      <PartnerSettingsRows
        memoryFolder={meta.memoryFolder}
        chatApps={meta.chatApps}
        onNavigate={onNavigate}
      />
    </div>
  );
};

const renderRows = ({
  handle,
  bots,
  rosterReadOrder = 1,
  capabilities = OWNER_INSTANCE_CAPABILITIES,
  onNavigate,
}: {
  handle: string | null;
  bots: Bot[];
  rosterReadOrder?: number;
  capabilities?: InstanceCapabilities;
  onNavigate?: (href: string) => void;
}) =>
  render(
    <RouteSurfaceActiveContext.Provider value={true}>
      <InstanceAuthorizationContext.Provider
        value={{ remote: false, instanceKind: null, instanceRole: 'owner', capabilities }}
      >
        <BotsContext.Provider value={makeBotsState(bots, rosterReadOrder)}>
          <MemoryRouter initialEntries={['/agents']}>
            <Harness handle={handle} onNavigate={onNavigate} />
          </MemoryRouter>
        </BotsContext.Provider>
      </InstanceAuthorizationContext.Provider>
    </RouteSurfaceActiveContext.Provider>,
  );

beforeEach(() => {
  vi.clearAllMocks();
});

afterEach(() => cleanup());

describe('PartnerSettingsRows (记忆文件夹 and 聊天应用)', () => {
  it('renders server directory verbatim (never synthesized), opens /apps/files?path=, and works for main partner', async () => {
    const nav = vi.fn();
    mocks.api.getBotCard.mockResolvedValue({
      handle: 'main',
      session_id: 'ses_main',
      directory: '/srv/custom-home/bots/main',
      rooms: { groups: 2, direct: 1 },
    } satisfies BotCard);
    mocks.api.getConfig.mockResolvedValue({ platform: 'slack', platforms: { enabled: ['slack'] } });

    renderRows({ handle: 'main', bots: [makeBot('main', { groups: 2, direct: 1 }, true)], onNavigate: nav });

    const folderRow = await waitFor(() => {
      const el = document.querySelector('[data-partner-memory-folder]') as HTMLElement;
      expect(within(el).getByText('/srv/custom-home/bots/main')).toBeTruthy();
      return el;
    });
    const folderLink = within(folderRow).getByRole('link');
    expect(folderLink.getAttribute('href')).toBe('/apps/files?path=%2Fsrv%2Fcustom-home%2Fbots%2Fmain');
    fireEvent.click(folderLink);
    expect(nav).toHaveBeenCalledWith('/apps/files?path=%2Fsrv%2Fcustom-home%2Fbots%2Fmain');

    const chatRow = document.querySelector('[data-partner-chat-apps]') as HTMLElement;
    expect(within(chatRow).getByText('2 个群和 1 个私聊')).toBeTruthy();
    const chatLink = within(chatRow).getByRole('link');
    expect(chatLink.getAttribute('href')).toBe('/settings/platforms/groups?bot=main');
  });

  it('shows server directory without a link when the reader may not open files', async () => {
    mocks.api.getBotCard.mockResolvedValue({
      handle: 'cso',
      session_id: 'ses_cso',
      directory: '/srv/custom-home/bots/cso',
      rooms: { groups: 0, direct: 1 },
    } satisfies BotCard);
    mocks.api.getConfig.mockResolvedValue({ platform: 'wechat', platforms: { enabled: ['wechat'] } });

    renderRows({
      handle: 'cso',
      bots: [makeBot('cso', { groups: 0, direct: 1 })],
      capabilities: { ...OWNER_INSTANCE_CAPABILITIES, can_use_files: false },
    });

    const folderRow = await waitFor(() => {
      const el = document.querySelector('[data-partner-memory-folder]') as HTMLElement;
      expect(within(el).getByText('/srv/custom-home/bots/cso')).toBeTruthy();
      return el;
    });
    expect(within(folderRow).queryByRole('link')).toBeNull();

    // Direct-only bound routes to /settings/platforms/users?bot=cso
    const chatRow = document.querySelector('[data-partner-chat-apps]') as HTMLElement;
    expect(within(chatRow).getByText('1 个私聊')).toBeTruthy();
    expect(within(chatRow).getByRole('link').getAttribute('href')).toBe('/settings/platforms/users?bot=cso');
  });

  it('distinguishes none connected (还没有接入聊天应用) from none bound (没有)', async () => {
    // 1. No IM platform enabled (workbench 'avibe' alone does not count as a chat app)
    mocks.api.getBotCard.mockResolvedValue({
      handle: 'cso',
      session_id: 'ses_cso',
      directory: '/home/u/.avibe/bots/cso',
      rooms: { groups: 0, direct: 0 },
    } satisfies BotCard);
    mocks.api.getConfig.mockResolvedValue({ platform: 'avibe', platforms: { enabled: ['avibe'] } });

    const view = renderRows({ handle: 'cso', bots: [makeBot('cso', { groups: 0, direct: 0 })] });
    await waitFor(() =>
      expect(within(document.querySelector('[data-partner-chat-apps]') as HTMLElement).getByText('bots.settings.noChatAppsConnected')).toBeTruthy(),
    );
    expect(within(document.querySelector('[data-partner-chat-apps]') as HTMLElement).getByRole('link').getAttribute('href')).toBe('/settings/platforms');
    view.unmount();

    // 2. Slack enabled, 0 bound
    mocks.api.getConfig.mockResolvedValue({ platform: 'slack', platforms: { enabled: ['slack'] } });
    renderRows({ handle: 'cso', bots: [makeBot('cso', { groups: 0, direct: 0 })] });
    await waitFor(() =>
      expect(within(document.querySelector('[data-partner-chat-apps]') as HTMLElement).getByText('bots.settings.noBoundRooms')).toBeTruthy(),
    );
    expect(within(document.querySelector('[data-partner-chat-apps]') as HTMLElement).getByRole('link').getAttribute('href')).toBe('/settings/platforms/groups?bot=cso');
  });

  it('fault guard 1: a failed retry keeps the last known directory, rooms, and connected state', async () => {
    mocks.api.getBotCard
      .mockResolvedValueOnce({
        handle: 'cso',
        session_id: 'ses_cso',
        directory: '/home/u/.avibe/bots/cso',
        rooms: { groups: 2, direct: 0 },
      } satisfies BotCard)
      .mockRejectedValueOnce(new Error('temporary outage'));
    mocks.api.getConfig
      .mockResolvedValueOnce({ platform: 'slack', platforms: { enabled: ['slack'] } })
      .mockRejectedValueOnce(new Error('config outage'));

    const bot = makeBot('cso', { groups: 2, direct: 0 });
    const view = renderRows({ handle: 'cso', bots: [bot], rosterReadOrder: 1 });

    await waitFor(() => expect(screen.getByText('/home/u/.avibe/bots/cso')).toBeTruthy());
    expect(screen.getByText('2 个群')).toBeTruthy();

    // Trigger retry via bumped rosterReadOrder; both fetches fail, prior values stay.
    view.rerender(
      <RouteSurfaceActiveContext.Provider value={true}>
        <InstanceAuthorizationContext.Provider
          value={{ remote: false, instanceKind: null, instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
        >
          <BotsContext.Provider value={makeBotsState([bot], 2)}>
            <MemoryRouter initialEntries={['/agents']}>
              <Harness handle="cso" />
            </MemoryRouter>
          </BotsContext.Provider>
        </InstanceAuthorizationContext.Provider>
      </RouteSurfaceActiveContext.Provider>,
    );

    await waitFor(() => expect(mocks.api.getBotCard).toHaveBeenCalledTimes(2));
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(screen.getByText('/home/u/.avibe/bots/cso')).toBeTruthy();
    expect(screen.getByText('2 个群')).toBeTruthy();
    expect(screen.queryByText('bots.settings.readFailed')).toBeNull();
  });

  it('fault guard 2: unknown or failed first reads never draw "没有" or "还没有接入聊天应用"', async () => {
    const pendingCard = deferred<BotCard>();
    const pendingConfig = deferred<unknown>();
    mocks.api.getBotCard.mockReturnValueOnce(pendingCard.promise);
    mocks.api.getConfig.mockReturnValueOnce(pendingConfig.promise);

    // While loading: skeleton, never "none" or "no chat apps"
    renderRows({ handle: 'cso', bots: [makeBot('cso')] });
    expect(screen.queryByText('bots.settings.noBoundRooms')).toBeNull();
    expect(screen.queryByText('bots.settings.noChatAppsConnected')).toBeNull();

    // Both fail on first load -> unavailable, never "none" or "no chat apps"
    await act(async () => {
      pendingCard.reject(new Error('offline'));
      pendingConfig.reject(new Error('offline'));
    });
    await waitFor(() => expect(screen.getAllByText('bots.settings.readFailed').length).toBe(2));
    expect(screen.queryByText('bots.settings.noBoundRooms')).toBeNull();
    expect(screen.queryByText('bots.settings.noChatAppsConnected')).toBeNull();
  });

  it('fault guard 3: a late card response for a partner the user has left is dropped and never overwrites the new partner', async () => {
    const csoCard = deferred<BotCard>();
    const pmCard = deferred<BotCard>();
    mocks.api.getBotCard.mockImplementation((handle: string) =>
      handle === 'cso' ? csoCard.promise : pmCard.promise,
    );
    mocks.api.getConfig.mockResolvedValue({ platform: 'slack', platforms: { enabled: ['slack'] } });

    const bots = [makeBot('cso'), makeBot('pm')];
    const view = renderRows({ handle: 'cso', bots });
    await waitFor(() => expect(mocks.api.getBotCard).toHaveBeenCalledWith('cso', { cache: false, handleError: false }));

    // User switches to `pm` before `cso` answers.
    view.rerender(
      <RouteSurfaceActiveContext.Provider value={true}>
        <InstanceAuthorizationContext.Provider
          value={{ remote: false, instanceKind: null, instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
        >
          <BotsContext.Provider value={makeBotsState(bots, 1)}>
            <MemoryRouter initialEntries={['/agents']}>
              <Harness handle="pm" />
            </MemoryRouter>
          </BotsContext.Provider>
        </InstanceAuthorizationContext.Provider>
      </RouteSurfaceActiveContext.Provider>,
    );

    await act(async () => {
      pmCard.resolve({
        handle: 'pm',
        session_id: 'ses_pm',
        directory: '/home/u/.avibe/bots/pm',
        rooms: { groups: 1, direct: 0 },
      });
    });
    await waitFor(() => expect(screen.getByText('/home/u/.avibe/bots/pm')).toBeTruthy());
    expect(screen.getByText('1 个群')).toBeTruthy();

    // Now the stale `cso` card arrives late; it must NOT overwrite `pm`.
    await act(async () => {
      csoCard.resolve({
        handle: 'cso',
        session_id: 'ses_cso',
        directory: '/home/u/.avibe/bots/cso',
        rooms: { groups: 9, direct: 4 },
      });
    });
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(screen.getByText('/home/u/.avibe/bots/pm')).toBeTruthy();
    expect(screen.getByText('1 个群')).toBeTruthy();
    expect(screen.queryByText('/home/u/.avibe/bots/cso')).toBeNull();
  });

  it('fault guard 4: when roster rooms and card rooms disagree, the newer read order always wins', async () => {
    const olderRosterOrder = nextBotActivityReadOrder();
    mocks.api.getBotCard.mockResolvedValueOnce({
      handle: 'cso',
      session_id: 'ses_cso',
      directory: '/home/u/.avibe/bots/cso',
      rooms: { groups: 2, direct: 1 },
    } satisfies BotCard);
    mocks.api.getConfig.mockResolvedValue({ platform: 'slack', platforms: { enabled: ['slack'] } });

    // Card read is issued AFTER olderRosterOrder, so card's {2, 1} beats roster's {1, 0}.
    const view = renderRows({
      handle: 'cso',
      bots: [makeBot('cso', { groups: 1, direct: 0 })],
      rosterReadOrder: olderRosterOrder,
    });
    await waitFor(() => expect(screen.getByText('2 个群和 1 个私聊')).toBeTruthy());

    // Now a newer roster read lands (with card re-read still pending): newer roster's {3, 0} beats the older card.
    const newerRosterOrder = nextBotActivityReadOrder() + 50;
    const pendingCard = deferred<BotCard>();
    mocks.api.getBotCard.mockReturnValueOnce(pendingCard.promise);
    view.rerender(
      <RouteSurfaceActiveContext.Provider value={true}>
        <InstanceAuthorizationContext.Provider
          value={{ remote: false, instanceKind: null, instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
        >
          <BotsContext.Provider value={makeBotsState([makeBot('cso', { groups: 3, direct: 0 })], newerRosterOrder)}>
            <MemoryRouter initialEntries={['/agents']}>
              <Harness handle="cso" />
            </MemoryRouter>
          </BotsContext.Provider>
        </InstanceAuthorizationContext.Provider>
      </RouteSurfaceActiveContext.Provider>,
    );
    await waitFor(() => expect(screen.getByText('3 个群')).toBeTruthy());
  });
});
