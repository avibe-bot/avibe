/* @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter, useLocation } from 'react-router-dom';

import { BotsContext, type BotsState } from '@/context/BotsContext';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import type { BotCard } from '@/lib/apiClient/types';
import { nextBotActivityReadOrder, type Bot, type BotRooms } from '@/lib/bots';
import { RouteSurfaceActiveContext } from '@/lib/routeSurfaceActivity';
import {
  DENIED_INSTANCE_CAPABILITIES,
  OWNER_INSTANCE_CAPABILITIES,
  type InstanceCapabilities,
} from '@/lib/sessionInfo';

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
      if (key === 'bots.removeConfirm.stops.and') return `${values?.first}和 ${values?.second}`;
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

const SLACK_RUNNABLE_CONFIG = {
  platform: 'slack',
  platforms: { enabled: ['slack'] },
  slack: { has_bot_token: true },
};

const WECHAT_RUNNABLE_CONFIG = {
  platform: 'wechat',
  platforms: { enabled: ['wechat'] },
  wechat: { account_id: 'wx-demo' },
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
  surfaceActive = true,
  onNavigate,
}: {
  handle: string | null;
  bots: Bot[];
  rosterReadOrder?: number;
  capabilities?: InstanceCapabilities;
  surfaceActive?: boolean;
  onNavigate?: (href: string) => void;
}) =>
  render(
    <RouteSurfaceActiveContext.Provider value={surfaceActive}>
      <InstanceAuthorizationContext.Provider
        value={{
          remote: false,
          instanceKind: null,
          instanceRole: capabilities.is_instance_owner ? 'owner' : 'member',
          capabilities,
        }}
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
  it('renders server directory verbatim with middle-ellipsis preserving handle, opens /apps/files?path=, and works for main partner', async () => {
    const nav = vi.fn();
    mocks.api.getBotCard.mockResolvedValue({
      handle: 'main',
      session_id: 'ses_main',
      directory: '/srv/custom-home/bots/main',
      rooms: { groups: 2, direct: 1 },
    } satisfies BotCard);
    mocks.api.getConfig.mockResolvedValue(SLACK_RUNNABLE_CONFIG);

    renderRows({ handle: 'main', bots: [makeBot('main', { groups: 2, direct: 1 }, true)], onNavigate: nav });

    const folderRow = await waitFor(() => {
      const el = document.querySelector('[data-partner-memory-folder]') as HTMLElement;
      expect(el.querySelector('[title="/srv/custom-home/bots/main"]')).toBeTruthy();
      return el;
    });
    const pathEl = folderRow.querySelector('[title="/srv/custom-home/bots/main"]') as HTMLElement;
    expect(pathEl.textContent).toBe('/srv/custom-home/bots/main');
    // Middle truncation keeps the trailing `/main` handle shrink-0 so narrow widths never cut it off.
    expect(pathEl.lastElementChild?.textContent).toBe('/main');
    expect(pathEl.lastElementChild?.className).toContain('shrink-0');

    const folderLink = within(folderRow).getByRole('link');
    expect(folderLink.getAttribute('href')).toBe('/apps/files?standalone=1&path=%2Fsrv%2Fcustom-home%2Fbots%2Fmain');
    fireEvent.click(folderLink);
    expect(nav).toHaveBeenCalledWith('/apps/files?standalone=1&path=%2Fsrv%2Fcustom-home%2Fbots%2Fmain');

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
    mocks.api.getConfig.mockResolvedValue(WECHAT_RUNNABLE_CONFIG);

    renderRows({
      handle: 'cso',
      bots: [makeBot('cso', { groups: 0, direct: 1 })],
      capabilities: { ...OWNER_INSTANCE_CAPABILITIES, is_instance_owner: false, can_use_files: false }, // A Member.
    });

    const folderRow = await waitFor(() => {
      const el = document.querySelector('[data-partner-memory-folder]') as HTMLElement;
      expect(el.querySelector('[title="/srv/custom-home/bots/cso"]')).toBeTruthy();
      return el;
    });
    expect(within(folderRow).queryByRole('link')).toBeNull();

    // Direct-only bound routes to /settings/platforms/users?bot=cso
    const chatRow = document.querySelector('[data-partner-chat-apps]') as HTMLElement;
    expect(within(chatRow).getByText('1 个私聊')).toBeTruthy();
    expect(within(chatRow).getByRole('link').getAttribute('href')).toBe('/settings/platforms/users?bot=cso');
  });

  it('hides 记忆文件夹 at once for who only reads (no shimmer or error even if card read fails)', () => {
    mocks.api.getBotCard.mockRejectedValue(new Error('offline'));
    mocks.api.getConfig.mockResolvedValue(SLACK_RUNNABLE_CONFIG);

    renderRows({
      handle: 'cso',
      bots: [makeBot('cso')],
      capabilities: {
        ...DENIED_INSTANCE_CAPABILITIES,
        can_read_instance: true,
        can_use_files: true,
      },
    });

    expect(document.querySelector('[data-partner-memory-folder]')).toBeNull();
    expect(mocks.api.getBotCard).not.toHaveBeenCalled();
  });

  it('checks platform connectivity first (with platformHasRunnableConfig) and routes 「没有」 without ?bot=', async () => {
    // 1. Platform enabled WITHOUT credentials + stale bindings left on disk -> still "还没有接入聊天应用"
    mocks.api.getBotCard.mockResolvedValue({
      handle: 'cso',
      session_id: 'ses_cso',
      directory: '/Users/lin/.avibe/bots/cso',
      rooms: { groups: 2, direct: 0 },
    } satisfies BotCard);
    mocks.api.getConfig.mockResolvedValue({ platform: 'slack', platforms: { enabled: ['slack'] } });

    const view1 = renderRows({ handle: 'cso', bots: [makeBot('cso', { groups: 2, direct: 0 })] });
    await waitFor(() =>
      expect(within(document.querySelector('[data-partner-chat-apps]') as HTMLElement).getByText('bots.settings.noChatAppsConnected')).toBeTruthy(),
    );
    expect(within(document.querySelector('[data-partner-chat-apps]') as HTMLElement).getByRole('link').getAttribute('href')).toBe('/settings/platforms');
    view1.unmount();

    // 2. Slack enabled WITH runnable credentials, 0 bound -> 「没有」 links to /settings/platforms/groups (NO ?bot=)
    mocks.api.getBotCard.mockResolvedValue({
      handle: 'cso',
      session_id: 'ses_cso',
      directory: '/Users/lin/.avibe/bots/cso',
      rooms: { groups: 0, direct: 0 },
    } satisfies BotCard);
    mocks.api.getConfig.mockResolvedValue(SLACK_RUNNABLE_CONFIG);
    const view2 = renderRows({ handle: 'cso', bots: [makeBot('cso', { groups: 0, direct: 0 })] });
    await waitFor(() =>
      expect(within(document.querySelector('[data-partner-chat-apps]') as HTMLElement).getByText('bots.settings.noBoundRooms')).toBeTruthy(),
    );
    expect(within(document.querySelector('[data-partner-chat-apps]') as HTMLElement).getByRole('link').getAttribute('href')).toBe('/settings/platforms/groups');
    view2.unmount();

    // 3. WeChat only (no group-capable platform connected), 0 bound -> 「没有」 links to /settings/platforms/users (NO ?bot=)
    mocks.api.getConfig.mockResolvedValue(WECHAT_RUNNABLE_CONFIG);
    renderRows({ handle: 'cso', bots: [makeBot('cso', { groups: 0, direct: 0 })] });
    await waitFor(() =>
      expect(within(document.querySelector('[data-partner-chat-apps]') as HTMLElement).getByText('bots.settings.noBoundRooms')).toBeTruthy(),
    );
    expect(within(document.querySelector('[data-partner-chat-apps]') as HTMLElement).getByRole('link').getAttribute('href')).toBe('/settings/platforms/users');
  });

  it('fault guard 1: a failed retry on surface return keeps the last known directory, rooms, and connected state', async () => {
    mocks.api.getBotCard
      .mockResolvedValueOnce({
        handle: 'cso',
        session_id: 'ses_cso',
        directory: '/Users/lin/.avibe/bots/cso',
        rooms: { groups: 2, direct: 0 },
      } satisfies BotCard)
      .mockRejectedValueOnce(new Error('temporary outage'));
    mocks.api.getConfig
      .mockResolvedValueOnce(SLACK_RUNNABLE_CONFIG)
      .mockRejectedValueOnce(new Error('config outage'));

    const bot = makeBot('cso', { groups: 2, direct: 0 });
    const view = renderRows({ handle: 'cso', bots: [bot], rosterReadOrder: 1, surfaceActive: true });

    await waitFor(() => expect(document.querySelector('[title="/Users/lin/.avibe/bots/cso"]')).toBeTruthy());
    expect(screen.getByText('2 个群')).toBeTruthy();

    // Leave to Settings overlay and return (`surfaceActive: false -> true`): retry fails, prior values stay.
    const wrap = (active: boolean) => (
      <RouteSurfaceActiveContext.Provider value={active}>
        <InstanceAuthorizationContext.Provider
          value={{ remote: false, instanceKind: null, instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
        >
          <BotsContext.Provider value={makeBotsState([bot], 1)}>
            <MemoryRouter initialEntries={['/agents']}>
              <Harness handle="cso" />
            </MemoryRouter>
          </BotsContext.Provider>
        </InstanceAuthorizationContext.Provider>
      </RouteSurfaceActiveContext.Provider>
    );
    view.rerender(wrap(false));
    view.rerender(wrap(true));

    await waitFor(() => expect(mocks.api.getBotCard).toHaveBeenCalledTimes(2));
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(document.querySelector('[title="/Users/lin/.avibe/bots/cso"]')).toBeTruthy();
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
    mocks.api.getConfig.mockResolvedValue(SLACK_RUNNABLE_CONFIG);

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
        directory: '/Users/lin/.avibe/bots/pm',
        rooms: { groups: 1, direct: 0 },
      });
    });
    await waitFor(() => expect(document.querySelector('[title="/Users/lin/.avibe/bots/pm"]')).toBeTruthy());
    expect(screen.getByText('1 个群')).toBeTruthy();

    // Now the stale `cso` card arrives late; it must NOT overwrite `pm`.
    await act(async () => {
      csoCard.resolve({
        handle: 'cso',
        session_id: 'ses_cso',
        directory: '/Users/lin/.avibe/bots/cso',
        rooms: { groups: 9, direct: 4 },
      });
    });
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(document.querySelector('[title="/Users/lin/.avibe/bots/pm"]')).toBeTruthy();
    expect(screen.getByText('1 个群')).toBeTruthy();
    expect(document.querySelector('[title="/Users/lin/.avibe/bots/cso"]')).toBeNull();
  });

  it('fault guard 4 + Decision 9: newer roster read wins for rooms WITHOUT re-reading getBotCard on every roster refresh', async () => {
    const olderRosterOrder = nextBotActivityReadOrder();
    mocks.api.getBotCard.mockResolvedValueOnce({
      handle: 'cso',
      session_id: 'ses_cso',
      directory: '/Users/lin/.avibe/bots/cso',
      rooms: { groups: 2, direct: 1 },
    } satisfies BotCard);
    mocks.api.getConfig.mockResolvedValue(SLACK_RUNNABLE_CONFIG);

    // Card read is issued AFTER olderRosterOrder, so card's {2, 1} beats roster's {1, 0}.
    const view = renderRows({
      handle: 'cso',
      bots: [makeBot('cso', { groups: 1, direct: 0 })],
      rosterReadOrder: olderRosterOrder,
    });
    await waitFor(() => expect(screen.getByText('2 个群和 1 个私聊')).toBeTruthy());
    expect(mocks.api.getBotCard).toHaveBeenCalledTimes(1);

    // Now a newer roster read lands (bots.changed): newer roster's {3, 0} wins AND getBotCard is NOT called again.
    const newerRosterOrder = nextBotActivityReadOrder() + 50;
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
    expect(mocks.api.getBotCard).toHaveBeenCalledTimes(1);
  });
});
