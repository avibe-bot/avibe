/* @vitest-environment jsdom */

import fs from 'node:fs';
import path from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes, useLocation, useNavigate, useParams } from 'react-router-dom';
import { useEffect, useSyncExternalStore } from 'react';
import type { ReactNode } from 'react';
import {
  closeSettingsOverlay,
  settingsOverlayOpenState,
  settingsOverlayStateForOrigin,
  useSettingsFocusHandoff,
  useSettingsOverlayOrigin,
} from '../lib/settingsOverlay';

import { APP_TAB_PARAM } from '../apps/appLaunch';
import {
  APP_SHELL_SCROLL_ID,
  clearMobileProjectsListSnapshot,
  holdMobileProjectsListForChatReturn,
  readMobileProjectsListSnapshot,
} from '../lib/mobileProjectsListMemory';
import { selectLanguage } from '../lib/useLanguageSelection';
import {
  SETTINGS_MENU_PLACEMENT_STORAGE_KEY,
  useStandaloneSettingsMenu,
} from '../lib/settingsMenuPlacement';
import { SETTINGS_LAST_SECTION_STORAGE_KEY } from '../lib/settingsSectionMemory';
import { saveWorkbenchWindows } from '../lib/workbenchPersistence';
import type { WindowInstance } from '../context/WindowManagerContext';
import { ToastProvider } from '../context/ToastProvider';
import { LazyMobileDockDrawer } from '../routePages';
import { setDeviceChannelRestartHint } from '../lib/deviceLinkState';
import { usePendingVaultRequestsList } from '../context/PendingVaultRequestsContext';
import { usePendingDeviceRequestsList } from '../context/PendingDeviceRequestsContext';
import { AppShell, AppShellFooter } from './AppShell';

const viewport = vi.hoisted(() => {
  const state = { isDesktop: false };
  vi.stubGlobal(
    'matchMedia',
    vi.fn().mockImplementation((query: string) => ({
      matches: query === '(max-width: 767px)' ? !state.isDesktop : state.isDesktop,
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    })),
  );
  return state;
});

const eventListeners = vi.hoisted(() => new Set<{
  onVaultsUpdated?: () => void;
  onDeviceRequestsUpdated?: () => void;
}>());
const api = vi.hoisted(() => ({
  getConfig: vi.fn(),
  getVersion: vi.fn(),
  getMacOSLoginSessionStatus: vi.fn(),
  getAuthSession: vi.fn(),
  signOut: vi.fn(),
  // The shell's read of the Vault requests waiting on the reader: none here.
  getVaultRequests: vi.fn(async () => ({ ok: true, requests: [] as Array<Record<string, unknown>> })),
  getPendingDeviceRequests: vi.fn(async () => ({ ok: true, requests: [] as Array<Record<string, unknown>> })),
  connectWorkbenchEvents: (handlers: { onVaultsUpdated?: () => void; onDeviceRequestsUpdated?: () => void }) => {
    eventListeners.add(handlers);
    return () => {
      eventListeners.delete(handlers);
    };
  },
}));
const status = vi.hoisted(() => ({ state: 'ready' as string, startup_refusal: undefined as Record<string, unknown> | undefined }));
const statusListeners = vi.hoisted(() => new Set<() => void>());
let statusVersion = 0;
const notifyStatus = () => {
  statusVersion += 1;
  for (const listener of statusListeners) listener();
};
const inbox = vi.hoisted(() => ({ totalUnread: 0, badgeTotal: 0 }));
const inboxListeners = vi.hoisted(() => new Set<() => void>());
let inboxVersion = 0;
const notifyInbox = () => {
  inboxVersion += 1;
  for (const listener of inboxListeners) listener();
};
/** One per test, not one per file: a language operation belongs to the i18n
 *  instance and outlives any render root, so a pick made in one test would
 *  follow a shared instance into the next. */
const makeI18n = () => {
  const instance = {
    language: 'en',
    // The Web UI's instance holds only the language it loaded (src/i18n/app.ts).
    options: { resources: { en: {} } },
    getResource: (lng: string, _ns: string, key: string) => {
      if (key !== 'errors.restart_to_link_phone_linked') return undefined;
      if (lng === 'zh') return '<restart>重启一次 Avibe</restart>，手机功能就能用了。';
      if (lng === 'en') return '<restart>Restart Avibe once</restart> to use phone features.';
      return undefined;
    },
    loadLanguages: vi.fn(async () => undefined),
    changeLanguage: vi.fn(async (code: string) => {
      instance.language = code;
    }),
  };
  return instance;
};

/** What `useTranslation` actually hands a component: not the instance but a copy
 *  of it, made fresh on every language change, keeping the instance itself as
 *  `__original`. The shell holds one of these, which is why a language change is
 *  what sends it back to read the config again. */
const copyOf = (instance: ReturnType<typeof makeI18n>) => Object.assign(
  Object.create(Object.getPrototypeOf(instance)),
  instance,
  { __original: instance },
);

let i18n = makeI18n();
const instanceAuth = vi.hoisted(() => ({
  remote: true,
  provisional: false,
  instanceKind: null as 'personal' | 'organization' | null,
  topicList: false,
  ownsInstance: true as boolean | undefined,
  capabilities: {
    can_manage_instance: true,
    can_manage_access_members: true,
    can_chat: true,
    can_use_agents: true,
    can_use_skills: true,
    can_use_vault_secrets: true,
    can_use_files: true,
    can_use_terminal: true,
    can_use_terminal_files: true,
    can_use_system: true,
    can_manage_agents: true,
    can_manage_projects: true,
    can_read_instance: true,
    can_use_show_pages: true,
    is_instance_owner: true,
  },
}));

vi.mock('../context/ApiContext', () => ({ useApi: () => api }));
vi.mock('../context/useUnsavedChangesActionGuard', () => ({ useUnsavedChangesActionGuard: () => () => ({ runNavigation: (go: () => void) => go() }) }));
const statusControl = vi.hoisted(() => vi.fn());
vi.mock('../context/StatusContext', () => ({
  useStatus: () => {
    useSyncExternalStore(
      (listener) => {
        statusListeners.add(listener);
        return () => statusListeners.delete(listener);
      },
      () => statusVersion,
    );
    return { status, control: statusControl };
  },
}));
vi.mock('../context/WorkbenchInboxContext', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../context/WorkbenchInboxContext')>()),
  useWorkbenchInbox: () => {
    useSyncExternalStore(
      (listener) => {
        inboxListeners.add(listener);
        return () => inboxListeners.delete(listener);
      },
      () => inboxVersion,
    );
    return inbox;
  },
}));
vi.mock('../context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => instanceAuth,
}));
vi.mock('../context/DockProvider', () => ({
  DockProvider: ({ children, enabled = true }: { children: ReactNode; enabled?: boolean }) => (
    <div data-testid="dock-provider" data-enabled={String(enabled)}>{children}</div>
  ),
}));
// Captures the one prop the shell hands the manager: what to do when a window is
// about to come forward. The real manager calls it from `focus`/`openApp`; here
// the test calls it directly, which is the same event from the shell's side.
const windowManager = vi.hoisted(() => ({
  foreground: null as (() => void) | null,
}));
vi.mock('../context/WindowManagerProvider', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../context/WindowManagerProvider')>();
  return {
    ...actual,
    WindowManagerProvider: (props: React.ComponentProps<typeof actual.WindowManagerProvider>) => {
      windowManager.foreground = props.onWindowForeground ?? null;
      return <actual.WindowManagerProvider {...props} />;
    },
  };
});
vi.mock('../context/ShowPageDragProvider', () => ({
  ShowPageDragProvider: ({ children }: { children: ReactNode }) => <>{children}</>,
}));
// Stands down when its boundary suspends it, exactly as the real launcher does
// (`useRouteSurfaceActive() ? … : null`) — a stub that always rendered would
// report a live Apps button in every state the shell retires it.
const appsLauncherMockState = vi.hoisted(() => ({ error: null as Error | null }));
vi.mock('./AppsLauncher', async () => {
  const { useRouteSurfaceActive } = await import('../lib/routeSurfaceActivity');
  return {
    AppsLauncher: () => {
      if (appsLauncherMockState.error) throw appsLauncherMockState.error;
      return useRouteSurfaceActive() ? <div data-testid="apps-launcher" /> : null;
    },
  };
});
vi.mock('./AccountMenu', () => ({
  AccountMenu: () => <div data-testid="account-menu" />,
}));
vi.mock('./LanguageSwitcher', () => ({ LanguageSwitcher: () => <div data-testid="language-switcher" /> }));
vi.mock('./ThemeToggle', () => ({ ThemeToggle: () => <div data-testid="theme-toggle" /> }));
const versionBadgeMockState = vi.hoisted(() => ({ error: null as Error | null }));
vi.mock('./VersionBadge', () => ({
  VersionBadge: () => {
    if (versionBadgeMockState.error) throw versionBadgeMockState.error;
    return <div data-testid="version-badge" />;
  },
}));
const mobileDockDrawerMockState = vi.hoisted(() => ({ error: null as Error | null }));
vi.mock('./apps/MobileDockDrawer', () => ({
  MobileDockDrawer: ({ open }: { open: boolean }) => {
    if (mobileDockDrawerMockState.error) throw mobileDockDrawerMockState.error;
    return <div data-testid="mobile-dock-drawer" data-open={String(open)} />;
  },
}));
// The native launch fallback reads the real window manager, which this suite replaces.
vi.mock('./apps/NativeAppLaunchFallback', () => ({ NativeAppLaunchFallback: () => null }));
const windowLayerMockState = vi.hoisted(() => ({ shouldThrow: false }));
vi.mock('./apps/WindowLayer', () => ({
  WindowLayer: ({ active }: { active: boolean }) => {
    if (windowLayerMockState.shouldThrow) {
      throw new TypeError('Failed to fetch dynamically imported module: WindowLayer.js');
    }
    return <div data-testid="window-layer" data-active={String(active)} />;
  },
}));
vi.mock('./workbench/NewSessionSheet', () => ({
  NewSessionSheet: () => null,
}));
const workbenchSidebarMockState = vi.hoisted(() => ({
  error: null as Error | null,
  renders: 0,
  lastOnOpenSearch: undefined as (() => void) | undefined,
}));
vi.mock('./workbench/WorkbenchSidebar', () => ({
  WorkbenchSidebar: ({ onOpenSearch }: { onOpenSearch?: () => void }) => {
    workbenchSidebarMockState.renders += 1;
    workbenchSidebarMockState.lastOnOpenSearch = onOpenSearch;
    if (workbenchSidebarMockState.error) throw workbenchSidebarMockState.error;
    return <div data-testid="workbench-sidebar" />;
  },
}));
vi.mock('./workbench/search/SearchPalette', () => ({
  SearchPalette: ({ open }: { open: boolean }) => <div data-testid="search-palette" data-open={String(open)} />,
}));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string) => key,
    i18n,
  }),
}));

const SettingsExit = ({ testId }: { testId: string }) => {
  const location = useLocation();
  const navigate = useNavigate();
  const origin = useSettingsOverlayOrigin(location);
  return <div data-testid={testId}>
    <button onClick={() => { if (origin) closeSettingsOverlay(navigate, origin); }}>settings.close</button>
  </div>;
};

// Stands in for a background route the shell can land back on, and for the one
// thing the real Settings surface reads from the shell on its way out: whether
// this close is handing focus to a window (`SettingsFocusHandoffContext`).
const chatProbe = { handoff: null as boolean | null };
const ChatProbe = () => {
  const { sessionId } = useParams();
  const handoffRef = useSettingsFocusHandoff();
  // Child effects run before the shell's own, so this reads the flag as the
  // Settings surface's deferred close callback would find it on this commit.
  useEffect(() => {
    chatProbe.handoff = handoffRef?.current ?? null;
  });
  return <div data-testid="chat">{sessionId}</div>;
};

// Stands in for the Settings surfaces, which read this and nothing else to
// decide whether their menu replaces the app sidebar or opens beside it.
const StandaloneMenuProbe = () => (
  <span data-testid="standalone-menu">{String(useStandaloneSettingsMenu())}</span>
);

beforeEach(() => {
  viewport.isDesktop = false;
  windowManager.foreground = null;
  chatProbe.handoff = null;
  window.localStorage.clear();
  clearMobileProjectsListSnapshot();
  instanceAuth.remote = true;
  instanceAuth.provisional = false;
  instanceAuth.instanceKind = null;
  instanceAuth.topicList = false;
  instanceAuth.ownsInstance = true;
  instanceAuth.capabilities.can_manage_instance = true;
  instanceAuth.capabilities.can_chat = true;
  instanceAuth.capabilities.can_use_show_pages = true;
  i18n = makeI18n();
  api.getConfig.mockResolvedValue({ platforms: { enabled: [] } });
  api.getVersion.mockResolvedValue({ version: 'test' });
  api.getMacOSLoginSessionStatus.mockResolvedValue({ ok: true, state: 'healthy' });
  api.getAuthSession.mockResolvedValue({
    remote: true,
    authenticated: true,
    email: 'max@example.com',
  });
  api.signOut.mockResolvedValue(undefined);
  inbox.totalUnread = 0;
  inbox.badgeTotal = 0;
  workbenchSidebarMockState.renders = 0;
  workbenchSidebarMockState.lastOnOpenSearch = undefined;
  api.getVaultRequests.mockResolvedValue({ ok: true, requests: [] });
  api.getPendingDeviceRequests.mockResolvedValue({ ok: true, requests: [] });
});

afterEach(() => {
  cleanup();
  clearMobileProjectsListSnapshot();
  inboxListeners.clear();
  eventListeners.clear();
  Reflect.deleteProperty(window, 'avibeNative');
  Reflect.deleteProperty(window, 'visualViewport');
  vi.clearAllMocks();
});

const installNativeAccountBridge = () => {
  const call = vi.fn(async () => null);
  Object.defineProperty(window, 'avibeNative', {
    configurable: true,
    value: {
      contract: 1,
      platform: 'ios',
      shellVersion: '1.0 (1)',
      capabilities: { accountPresentation: 2 },
      call,
      on: vi.fn(() => () => undefined),
    },
  });
  return call;
};

class FakeVisualViewport extends EventTarget {
  height = 844;
  width = 390;
  offsetTop = 0;
  offsetLeft = 0;
  pageTop = 0;
  pageLeft = 0;
  scale = 1;
}

const installNativeKeyboardBridge = () => {
  const call = vi.fn(async () => null);
  Object.defineProperty(window, 'avibeNative', {
    configurable: true,
    value: {
      contract: 1,
      platform: 'ios',
      shellVersion: '1.0 (1)',
      capabilities: { keyboardResizesViewport: 1 },
      call,
      on: vi.fn(() => () => undefined),
    },
  });
  return call;
};

const installVisualViewport = () => {
  const visualViewport = new FakeVisualViewport();
  Object.defineProperty(window, 'visualViewport', {
    configurable: true,
    value: visualViewport,
  });
  return visualViewport;
};

const flushViewportSync = async () => {
  await act(async () => {
    await new Promise<void>((resolve) => window.requestAnimationFrame(() => resolve()));
  });
};

describe('AppShell macOS login session notice', () => {
  it.each([
    // The service outlived the login session it started in.
    ['stale_login_session', 'errors.stale_login_session'],
    // The service started outside the user's desktop session, so the Keychain is out of reach.
    ['outside_gui_session', 'errors.outside_gui_session'],
  ] as const)('shows the restart instruction for %s', async (state, copy) => {
    api.getMacOSLoginSessionStatus.mockResolvedValue({ ok: true, state });

    render(
      <MemoryRouter initialEntries={['/']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route path="/" element={<div>workbench</div>} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );

    await waitFor(() => expect(screen.getByRole('alert').textContent).toContain(copy));
  });

  it('reserves notice space on full-height app surfaces', async () => {
    api.getMacOSLoginSessionStatus.mockResolvedValue({ ok: true, state: 'stale_login_session' });

    render(
      <MemoryRouter initialEntries={['/apps/terminal']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route path="/apps/terminal" element={<div data-testid="terminal-surface" />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );

    await screen.findByRole('alert');
    expect(document.querySelector('main')?.className).toContain('flex-col');
    expect(screen.getByTestId('terminal-surface').parentElement?.className).toContain('min-h-0 flex-1 p-0');
  });
  it('keeps the notice above mobile chat surfaces', async () => {
    api.getMacOSLoginSessionStatus.mockResolvedValue({ ok: true, state: 'stale_login_session' });

    const box = vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockReturnValue(new DOMRect(0, 0, 390, 44));
    const sheet = document.head.appendChild(document.createElement('style'));
    sheet.textContent = '[role="alert"] { margin-bottom: 16px; }';
    render(
      <MemoryRouter initialEntries={['/chat/session-2']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route path="/chat/:sessionId" element={<div data-testid="chat-surface" />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );

    const notice = await screen.findByRole('alert');
    expect(notice.className).toContain('fixed inset-x-0 top-0 z-50');
    // The gap below it is the desktop's: here the page begins right at its edge.
    expect(document.querySelector('main')?.style.getPropertyValue('--macos-stale-login-session-notice-h')).toBe('44px');
    expect(screen.getByTestId('chat-surface')).toBeTruthy();
    box.mockRestore();
    sheet.remove();
  });

  it.each(['/chat/session-2', '/topics/new'])('gives %s on a desktop the height the notice takes, its gap included', async (path) => {
    viewport.isDesktop = true;
    api.getMacOSLoginSessionStatus.mockResolvedValue({ ok: true, state: 'stale_login_session' });
    const box = vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockReturnValue(new DOMRect(0, 0, 800, 44));
    const sheet = document.head.appendChild(document.createElement('style'));
    sheet.textContent = '[role="alert"] { margin-bottom: 16px; }';
    try {
      render(
        <MemoryRouter initialEntries={[path]}>
          <Routes>
            <Route element={<AppShell />}>
              <Route path="*" element={<div>page</div>} />
            </Route>
          </Routes>
        </MemoryRouter>,
      );
      await screen.findByRole('alert');
      expect(document.querySelector('main')?.style.getPropertyValue('--macos-stale-login-session-notice-h')).toBe('60px');
    } finally {
      box.mockRestore();
      sheet.remove();
    }
  });

  it('is not asked for by who may not manage the instance, and is once they may', async () => {
    api.getMacOSLoginSessionStatus.mockResolvedValue({ ok: true, state: 'stale_login_session' });
    instanceAuth.capabilities.can_manage_instance = false;
    const page = () => (
      <MemoryRouter initialEntries={['/inbox']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route path="/inbox" element={<div>inbox</div>} />
          </Route>
        </Routes>
      </MemoryRouter>
    );
    render(page());
    await screen.findByText('inbox');
    await act(async () => { await Promise.resolve(); });
    expect(api.getMacOSLoginSessionStatus).not.toHaveBeenCalled();
    expect(screen.queryByRole('alert')).toBeNull();
    cleanup();
    instanceAuth.capabilities.can_manage_instance = true;
    render(page());
    await waitFor(() => expect(screen.getByRole('alert').textContent).toContain('errors.stale_login_session'));
  });

  it('rechecks the state while the Workbench stays visible', async () => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    const intervalSpy = vi.spyOn(window, 'setInterval').mockImplementation((callback) => {
      void Promise.resolve().then(() => (callback as () => void)());
      return 1;
    });
    api.getMacOSLoginSessionStatus
      .mockResolvedValueOnce({ ok: true, state: 'healthy' })
      .mockResolvedValueOnce({ ok: true, state: 'stale_login_session' });

    try {
      render(
        <MemoryRouter initialEntries={['/']}>
          <Routes>
            <Route element={<AppShell />}>
              <Route path="/" element={<div>workbench</div>} />
            </Route>
          </Routes>
        </MemoryRouter>,
      );
      await waitFor(() => expect(api.getMacOSLoginSessionStatus).toHaveBeenCalledTimes(1));
      await waitFor(() => expect(api.getMacOSLoginSessionStatus).toHaveBeenCalledTimes(2));
      await waitFor(() => expect(screen.getByRole('alert')).toBeTruthy());
    } finally {
      intervalSpy.mockRestore();
    }
  });
  it('renders the instance restart and low-space hint verbatim by app language and clears when reset', async () => {
    const cases = [
      {
        lang: 'en-US',
        hint: { en: 'Restart Avibe once to use phone features.', zh: '重启一次 Avibe，手机功能就能用了。' },
        expected: 'Restart Avibe once to use phone features.',
      },
      {
        lang: 'zh-CN',
        hint: { en: 'Restart Avibe once to use phone features.', zh: '重启一次 Avibe，手机功能就能用了。' },
        expected: '重启一次 Avibe，手机功能就能用了。',
      },
      {
        lang: 'zh-TW',
        hint: {
          en: 'Not enough disk space for phone features. Free up space, then restart Avibe once.',
          zh: '磁盘空间不足，手机功能暂时不可用。腾出空间后重启一次 Avibe。',
        },
        expected: '磁盘空间不足，手机功能暂时不可用。腾出空间后重启一次 Avibe。',
      },
    ] as const;

    try {
      for (const { lang, hint, expected } of cases) {
        await i18n.changeLanguage(lang);
        setDeviceChannelRestartHint(hint);
        const { unmount } = render(
          <MemoryRouter initialEntries={['/']}>
            <Routes>
              <Route element={<AppShell />}>
                <Route path="/" element={<div>workbench</div>} />
              </Route>
            </Routes>
          </MemoryRouter>,
        );
        await waitFor(() => expect(screen.getByRole('alert').textContent).toBe(expected));
        act(() => setDeviceChannelRestartHint(null));
        await waitFor(() => expect(screen.queryByRole('alert')).toBeNull());
        unmount();
      }
    } finally {
      setDeviceChannelRestartHint(null);
      await i18n.changeLanguage('en');
    }
  });

  it('links the restart phrase to Settings > Service only for device.storageWaiting and instance owners', async () => {
    const waitingHint = {
      key: 'device.storageWaiting',
      en: 'Restart Avibe once to use phone features.',
      zh: '重启一次 Avibe，手机功能就能用了。',
    };
    const lowSpaceHint = {
      key: 'device.storageLowSpace',
      en: 'Not enough disk space for phone features. Free up space, then restart Avibe once.',
      zh: '磁盘空间不足，手机功能暂时不可用。腾出空间后重启一次 Avibe。',
    };
    const legacyWaitingHint = {
      en: 'Restart Avibe once to use phone features.',
      zh: '重启一次 Avibe，手机功能就能用了。',
    };

    try {
      // Owner + device.storageWaiting -> link in both languages.
      for (const [lang, label, full] of [
        ['zh-CN', '重启一次 Avibe', waitingHint.zh],
        ['en-US', 'Restart Avibe once', waitingHint.en],
      ] as const) {
        await i18n.changeLanguage(lang);
        setDeviceChannelRestartHint(waitingHint);
        const { unmount } = render(
          <MemoryRouter initialEntries={['/']}>
            <Routes>
              <Route element={<AppShell />}>
                <Route path="/" element={<div>workbench</div>} />
              </Route>
            </Routes>
          </MemoryRouter>,
        );
        const alert = await screen.findByRole('alert');
        expect(alert.textContent).toBe(full);
        const link = screen.getByRole('link', { name: label });
        expect(link.getAttribute('href')).toBe('/settings/service#service-runtime');
        unmount();
      }

      // Low space and older service (no key) stay plain text with no link.
      await i18n.changeLanguage('zh-CN');
      for (const hint of [lowSpaceHint, legacyWaitingHint]) {
        setDeviceChannelRestartHint(hint);
        const { unmount } = render(
          <MemoryRouter initialEntries={['/']}>
            <Routes>
              <Route element={<AppShell />}>
                <Route path="/" element={<div>workbench</div>} />
              </Route>
            </Routes>
          </MemoryRouter>,
        );
        const alert = await screen.findByRole('alert');
        expect(alert.textContent).toBe(hint.zh);
        expect(alert.querySelector('a')).toBeNull();
        unmount();
      }

      // Non-owner sees plain text with no link even for device.storageWaiting.
      instanceAuth.capabilities.is_instance_owner = false;
      setDeviceChannelRestartHint(waitingHint);
      const { unmount: unmountMember } = render(
        <MemoryRouter initialEntries={['/']}>
          <Routes>
            <Route element={<AppShell />}>
              <Route path="/" element={<div>workbench</div>} />
            </Route>
          </Routes>
        </MemoryRouter>,
      );
      const memberAlert = await screen.findByRole('alert');
      expect(memberAlert.textContent).toBe(waitingHint.zh);
      expect(memberAlert.querySelector('a')).toBeNull();
      unmountMember();
    } finally {
      instanceAuth.capabilities.is_instance_owner = true;
      setDeviceChannelRestartHint(null);
      await i18n.changeLanguage('en');
    }
  });
});

describe('AppShell setup access', () => {
  it.each([
    { remote: false, instanceKind: 'personal' as const },
    { remote: true, instanceKind: 'personal' as const },
    { remote: true, instanceKind: 'organization' as const },
  ])('renders the wizard for $instanceKind access (remote: $remote)', async (context) => {
    Object.assign(instanceAuth, context);
    render(
      <MemoryRouter initialEntries={['/setup']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route path="/setup" element={<div data-testid="wizard">wizard</div>} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );

    expect(await screen.findByTestId('wizard')).toBeTruthy();
    expect(screen.queryByTestId('workbench-sidebar')).toBeNull();
  });
});

describe('AppShell search shortcut ownership', () => {
  it('yields a consumed search chord to the focused surface', async () => {
    render(
      <MemoryRouter initialEntries={['/']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route index element={<div data-testid="workbench-surface" />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );
    await screen.findByTestId('workbench-surface');

    const consumed = new KeyboardEvent('keydown', {
      key: 'k',
      metaKey: true,
      bubbles: true,
      cancelable: true,
    });
    consumed.preventDefault();
    act(() => window.dispatchEvent(consumed));
    expect(screen.queryByTestId('search-palette')).toBeNull();

    await act(async () => {
      window.dispatchEvent(new KeyboardEvent('keydown', {
        key: 'k',
        metaKey: true,
        bubbles: true,
        cancelable: true,
      }));
    });
    expect((await screen.findByTestId('search-palette')).getAttribute('data-open')).toBe('true');
  });
});

describe('AppShell workbench sidebar', () => {
  // The sidebar's own container is hidden below md by CSS, which does not
  // unmount it. Its consumers fetch the inbox feed and the project tree on
  // mount, so a demand gate keyed on mounting is only true if mounting means
  // visible — the mount site owns that, not the sidebar's callers.
  it.each([
    [false, 0],
    [true, 1],
  ])('mounts only where it is visible (desktop: %s)', async (isDesktop, expectedMounts) => {
    viewport.isDesktop = isDesktop;

    render(
      <MemoryRouter initialEntries={['/']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route index element={<div data-testid="workbench-surface" />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );

    expect(await screen.findByTestId('workbench-surface')).toBeTruthy();
    if (expectedMounts > 0) {
      expect(await screen.findAllByTestId('workbench-sidebar')).toHaveLength(expectedMounts);
    } else {
      expect(screen.queryAllByTestId('workbench-sidebar')).toHaveLength(0);
    }
    // The surrounding chrome is unaffected: only the data-reading member of the
    // desktop-only container is gated, not the container.
    expect(screen.getAllByText('appShell.title').length).toBeGreaterThan(0);
  });

  it('exposes the mobile scroll owner for page-level restoration', async () => {
    render(
      <MemoryRouter initialEntries={['/projects']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route path="/projects" element={<div data-testid="projects-surface" />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );

    expect(await screen.findByTestId('projects-surface')).toBeTruthy();
    expect(document.getElementById(APP_SHELL_SCROLL_ID)).not.toBeNull();
  });

  it('forgets the mobile projects list when leaving chat or projects', async () => {
    const user = userEvent.setup();
    holdMobileProjectsListForChatReturn({ visibleCounts: { proj_a: 16 }, scrollTop: 180 });

    const ChatProbe = () => {
      const navigate = useNavigate();
      return (
        <div data-testid="chat-surface">
          <button type="button" onClick={() => navigate('/inbox')}>
            leave-chat
          </button>
        </div>
      );
    };

    render(
      <MemoryRouter initialEntries={['/chat/ses_1']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route path="/chat/:sessionId" element={<ChatProbe />} />
            <Route path="/inbox" element={<div data-testid="inbox-surface" />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );

    expect(await screen.findByTestId('chat-surface')).toBeTruthy();
    expect(readMobileProjectsListSnapshot()).toEqual({
      visibleCounts: { proj_a: 16 },
      scrollTop: 180,
    });

    await user.click(screen.getByRole('button', { name: 'leave-chat' }));
    expect(await screen.findByTestId('inbox-surface')).toBeTruthy();
    expect(readMobileProjectsListSnapshot()).toEqual({ visibleCounts: {}, scrollTop: 0 });
  });
});

describe('AppShell sidebar width', () => {
  const renderShell = (initialEntry = '/') => render(
    <MemoryRouter initialEntries={[initialEntry]}>
      <Routes>
        <Route element={<AppShell />}>
          <Route path="*" element={<div data-testid="surface" />} />
        </Route>
      </Routes>
    </MemoryRouter>,
  );

  // The sidebar and the content offset must read ONE value, or dragging the
  // divider would move the sidebar out from under the page it frames.
  it('sizes the sidebar and offsets the content from the same width', async () => {
    viewport.isDesktop = true;
    renderShell();
    await screen.findByTestId('surface');

    expect(document.querySelector('aside')?.className).toContain('w-[var(--app-sidebar-w)]');
    expect(document.getElementById(APP_SHELL_SCROLL_ID)?.className)
      .toContain('md:ml-[var(--app-sidebar-w)]');
  });

  it.each([
    [true, 1],
    [false, 0],
  ])('offers the resize separator only in desktop layout (desktop: %s)', async (isDesktop, expected) => {
    viewport.isDesktop = isDesktop;
    renderShell();
    await screen.findByTestId('surface');

    if (expected > 0) {
      expect(await screen.findAllByRole('separator', { name: 'appShell.resizeSidebar' }))
        .toHaveLength(expected);
    } else {
      expect(screen.queryAllByRole('separator', { name: 'appShell.resizeSidebar' }))
        .toHaveLength(0);
    }
  });

  // Standalone Settings stands IN FOR this column, so the two have to agree on
  // one width or the left edge jumps as Settings opens. Inline Settings opens
  // beside the column, which therefore has to stay live — navigable, keyboard
  // reachable, and able to raise the palettes, which float above the surface.
  it.each([
    ['standalone', true],
    ['inline', false],
  ] as const)('retires the sidebar only where Settings replaces it (%s)', async (
    placement,
    covered,
  ) => {
    viewport.isDesktop = true;
    window.localStorage.setItem(SETTINGS_MENU_PLACEMENT_STORAGE_KEY, placement);
    renderShell('/settings/general');
    await screen.findByTestId('surface');

    const aside = document.querySelector('aside');
    expect(aside?.hasAttribute('inert')).toBe(covered);
    expect(aside?.className.includes('invisible')).toBe(covered);
    expect(document.getElementById(APP_SHELL_SCROLL_ID)?.className
      .includes('md:ml-[var(--app-sidebar-w)]')).toBe(!covered);

    // ⌘K belongs to whichever surface owns the shell.
    await act(async () => {
      window.dispatchEvent(new KeyboardEvent('keydown', {
        key: 'k',
        metaKey: true,
        bubbles: true,
        cancelable: true,
      }));
    });
    if (covered) {
      expect(screen.queryByTestId('search-palette')).toBeNull();
    } else {
      expect((await screen.findByTestId('search-palette')).getAttribute('data-open')).toBe('true');
    }
  });

  const sampleWindow: WindowInstance = {
    id: 'win-1',
    appId: 'files',
    bounds: { x: 100, y: 100, width: 760, height: 520 },
    z: 1,
    minimized: false,
    maximized: false,
  };

  it('defers mounting WindowLayer on mobile or when no windows are open', async () => {
    viewport.isDesktop = true;
    renderShell('/');
    await screen.findByTestId('surface');
    expect(screen.queryByTestId('window-layer')).toBeNull();
  });

  // The exception to the rule above, and the reason the two flags exist at all.
  // The window layer spans the whole viewport at z-20 so a window can be dragged
  // over the sidebar; inline Settings is opaque from the sidebar's trailing edge
  // at z-30. Left live, a window would show as a strip over the very column
  // inline exists to keep, with everything that makes it a window — title bar,
  // controls, content — behind Settings. Live-but-invisible is worse than
  // retired, so this one retires in both placements.
  it.each(['standalone', 'inline'] as const)(
    'retires the window layer under %s Settings',
    async (placement) => {
      viewport.isDesktop = true;
      saveWorkbenchWindows([sampleWindow]);
      window.localStorage.setItem(SETTINGS_MENU_PLACEMENT_STORAGE_KEY, placement);
      renderShell('/settings/general');
      await screen.findByTestId('surface');

      const layer = await screen.findByTestId('window-layer');
      expect(layer.parentElement?.hasAttribute('hidden')).toBe(true);
      expect(layer.getAttribute('data-active')).toBe('false');
    },
  );

  // ...and comes back, so retiring it is not a way of losing it.
  it('restores the window layer once Settings closes', async () => {
    viewport.isDesktop = true;
    saveWorkbenchWindows([sampleWindow]);
    window.localStorage.setItem(SETTINGS_MENU_PLACEMENT_STORAGE_KEY, 'inline');
    renderShell('/');
    await screen.findByTestId('surface');

    const layer = await screen.findByTestId('window-layer');
    expect(layer.parentElement?.hasAttribute('hidden')).toBe(false);
    expect(layer.getAttribute('data-active')).toBe('true');
    expect(screen.getByTestId('apps-launcher')).toBeTruthy();
  });

  // The launcher does NOT go with the layer. It is a sidebar control, and it
  // retires with the column it sits in like every other control there: gone
  // under standalone, which stands in for that column, present under inline,
  // which keeps it. Taking Apps away under inline is the sidebar losing a button
  // that is on screen the rest of the time, for no reason the user can see.
  it.each([
    ['standalone', false],
    ['inline', true],
  ] as const)('keeps the Apps launcher wherever the sidebar stays live (%s)', async (
    placement,
    live,
  ) => {
    viewport.isDesktop = true;
    window.localStorage.setItem(SETTINGS_MENU_PLACEMENT_STORAGE_KEY, placement);
    renderShell('/settings/general');
    await screen.findByTestId('surface');

    expect(Boolean(screen.queryByTestId('apps-launcher'))).toBe(live);
  });

  // What makes keeping it safe: the layer a window arrives in is hidden while
  // Settings is open, so coming forward has to leave Settings first — the same
  // exit a sidebar link takes by navigating, and the toggle beside it by closing.
  // The shell says it once, to the manager, rather than each caller working out
  // what is covering the layer.
  it('leaves Settings when a window comes forward', async () => {
    viewport.isDesktop = true;
    saveWorkbenchWindows([sampleWindow]);
    window.localStorage.setItem(SETTINGS_MENU_PLACEMENT_STORAGE_KEY, 'inline');
    const user = userEvent.setup();

    render(
      <MemoryRouter initialEntries={['/chat/session-1']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route path="chat/:sessionId" element={<div data-testid="chat" />} />
            <Route path="settings/general" element={<SettingsExit testId="settings" />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );

    expect(await screen.findByTestId('chat')).toBeTruthy();
    await user.click(screen.getByRole('link', { name: 'appShell.openControlPanel' }));
    expect(await screen.findByTestId('settings')).toBeTruthy();
    expect((await screen.findByTestId('window-layer')).parentElement?.hasAttribute('hidden')).toBe(true);

    act(() => windowManager.foreground?.());

    expect(await screen.findByTestId('chat')).toBeTruthy();
    expect((await screen.findByTestId('window-layer')).parentElement?.hasAttribute('hidden')).toBe(false);
  });

  // Coming forward is announced per window, and one gesture can raise many: the
  // Dock's "Show all windows" restores every minimized window in a loop, so the
  // announcements all land before React can re-render with Settings closed.
  // Leaving is not per window — it is per gesture. Answering each would run the
  // exit's history traversal once per window and land that many entries before
  // the origin, on a route the user never asked to see.
  it('leaves Settings once however many windows come forward', async () => {
    viewport.isDesktop = true;
    window.localStorage.setItem(SETTINGS_MENU_PLACEMENT_STORAGE_KEY, 'inline');
    // The exit walks history back to the origin when it can tell where that is,
    // which is the path a repeat overshoots; the fallback replace is idempotent
    // and would hide the defect.
    const origin = {
      historyIndex: 1,
      location: {
        pathname: '/chat/session-2', search: '', hash: '', state: null, key: 'origin',
      },
    };
    window.history.replaceState({ idx: 2 }, '');
    try {
      render(
        <MemoryRouter
          initialEntries={[
            '/chat/session-1',
            '/chat/session-2',
            { pathname: '/settings/general', state: settingsOverlayStateForOrigin(origin, null) },
          ]}
          initialIndex={2}
        >
          <Routes>
            <Route element={<AppShell />}>
              <Route path="chat/:sessionId" element={<ChatProbe />} />
              <Route path="settings/general" element={<SettingsExit testId="settings" />} />
            </Route>
          </Routes>
        </MemoryRouter>,
      );
      expect(await screen.findByTestId('settings')).toBeTruthy();

      // One gesture, three windows: the same synchronous batch the Dock produces.
      act(() => {
        windowManager.foreground?.();
        windowManager.foreground?.();
        windowManager.foreground?.();
      });

      // The origin, not two entries further back.
      expect((await screen.findByTestId('chat')).textContent).toBe('session-2');
    } finally {
      window.history.replaceState(null, '', '/');
    }
  });

  // Who holds DOM focus after this exit is not the Settings surface's usual
  // answer. The window that caused it has already taken focus, and the window
  // chords read their target from focus, so handing it back to the control that
  // opened Settings would put a window on screen that ⌘W no longer closes. Only
  // the shell knows this close had a cause, so the shell is what says so.
  it('marks the window exit as a focus handoff, and spends it only there', async () => {
    viewport.isDesktop = true;
    window.localStorage.setItem(SETTINGS_MENU_PLACEMENT_STORAGE_KEY, 'inline');
    const user = userEvent.setup();
    render(
      <MemoryRouter initialEntries={['/chat/session-1']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route path="chat/:sessionId" element={<ChatProbe />} />
            <Route path="settings/general" element={<SettingsExit testId="settings" />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );

    expect(await screen.findByTestId('chat')).toBeTruthy();
    await user.click(screen.getByRole('link', { name: 'appShell.openControlPanel' }));
    expect(await screen.findByTestId('settings')).toBeTruthy();

    act(() => windowManager.foreground?.());
    expect(await screen.findByTestId('chat')).toBeTruthy();
    expect(chatProbe.handoff).toBe(true);

    // The same flag, one visit later. Nothing about the toggle's own close hands
    // focus anywhere, so a flag still standing from the previous exit would take
    // the return focus away from the control that asked for it.
    await user.click(screen.getByRole('link', { name: 'appShell.openControlPanel' }));
    await user.click(await screen.findByRole('button', { name: 'settings.close' }));
    expect(await screen.findByTestId('chat')).toBeTruthy();
    expect(chatProbe.handoff).toBe(false);
  });

  // The window it opens is the foreground, not a reason to leave one route for
  // another: with Settings closed there is nothing to clear out of the way.
  it('stays put when a window comes forward outside Settings', async () => {
    viewport.isDesktop = true;
    render(
      <MemoryRouter initialEntries={['/chat/session-1']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route index element={<div data-testid="workbench" />} />
            <Route path="chat/:sessionId" element={<div data-testid="chat" />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );
    expect(await screen.findByTestId('chat')).toBeTruthy();

    act(() => windowManager.foreground?.());

    expect(screen.getByTestId('chat')).toBeTruthy();
    expect(screen.queryByTestId('workbench')).toBeNull();
  });

  it('covers the shell below md even when inline is the stored preference', async () => {
    viewport.isDesktop = false;
    window.localStorage.setItem(SETTINGS_MENU_PLACEMENT_STORAGE_KEY, 'inline');
    renderShell('/settings/general');
    await screen.findByTestId('surface');

    // A phone has no room for two rails, so the preference is not in force.
    expect(document.querySelector('aside')?.hasAttribute('inert')).toBe(true);
    expect(document.getElementById(APP_SHELL_SCROLL_ID)?.className)
      .not.toContain('md:ml-[var(--app-sidebar-w)]');
  });

  it('leaves a standalone app tab without a sidebar to resize', async () => {
    viewport.isDesktop = true;
    // The shell reads standalone mode from the document URL, once, at mount.
    window.history.replaceState({}, '', `/apps/editor?${APP_TAB_PARAM}=1`);
    try {
      renderShell('/apps/editor');
      await screen.findByTestId('surface');

      expect(document.querySelector('aside')).toBeNull();
      expect(screen.queryByRole('separator', { name: 'appShell.resizeSidebar' })).toBeNull();
    } finally {
      window.history.replaceState({}, '', '/');
    }
  });

  // The same tab, asked the question Settings actually asks. `inline` is a claim
  // about the app sidebar being on screen to open beside; here there is none, so
  // Settings has to come up standalone however the owner set the preference for
  // the windows that do have one. The shell states that, because only the shell
  // can: standalone mode comes from a document flag frozen at mount, which no
  // pathname predicate can recover — and the route Settings lands on says
  // nothing about the shell it opened over anyway, as with the config-recovery
  // banner's Diagnostics link in a single-app tab.
  it('publishes a sidebar-free shell to the Settings surfaces above it', async () => {
    viewport.isDesktop = true;
    window.localStorage.setItem(SETTINGS_MENU_PLACEMENT_STORAGE_KEY, 'inline');
    window.history.replaceState({}, '', `/apps/editor?${APP_TAB_PARAM}=1`);
    try {
      render(
        <MemoryRouter initialEntries={['/apps/editor']}>
          <Routes>
            <Route element={<AppShell />}>
              <Route path="*" element={<StandaloneMenuProbe />} />
            </Route>
          </Routes>
        </MemoryRouter>,
      );

      expect((await screen.findByTestId('standalone-menu')).textContent).toBe('true');
    } finally {
      window.history.replaceState({}, '', '/');
    }
  });
});

describe('AppShell persistent Workbench chrome', () => {
  it('removes the native phone tab bar and its clearance only for a contracted software-keyboard viewport', async () => {
    installNativeKeyboardBridge();
    const visualViewport = installVisualViewport();
    const view = render(
      <MemoryRouter initialEntries={['/']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route index element={<textarea aria-label="Home composer" />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );
    const main = view.container.querySelector('main#app-shell-scroll')!;
    const tabBar = () => view.container.querySelector('nav.fixed.bottom-0');
    const composer = screen.getByRole('textbox', { name: 'Home composer' });

    expect(tabBar()).not.toBeNull();
    expect(main.className).toContain('pb-[var(--mobile-nav-clearance)]');

    composer.focus();
    await act(async () => undefined);
    // Focus with a hardware keyboard does not change the viewport.
    expect(tabBar()).not.toBeNull();
    expect(main.className).toContain('pb-[var(--mobile-nav-clearance)]');

    act(() => {
      visualViewport.height = 500;
      visualViewport.dispatchEvent(new Event('resize'));
    });
    await waitFor(() => expect(tabBar()).toBeNull());
    expect(main.className).toContain('pb-0');
    expect(main.className).not.toContain('pb-[var(--mobile-nav-clearance)]');

    composer.blur();
    act(() => {
      visualViewport.height = 844;
      visualViewport.dispatchEvent(new Event('resize'));
    });
    await waitFor(() => expect(tabBar()).not.toBeNull());
    expect(main.className).toContain('pb-[var(--mobile-nav-clearance)]');
  });

  it('keeps browser and PWA bottom chrome when the native keyboard contract is absent', async () => {
    const visualViewport = installVisualViewport();
    const view = render(
      <MemoryRouter initialEntries={['/']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route index element={<textarea aria-label="Browser composer" />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );
    const main = view.container.querySelector('main#app-shell-scroll')!;
    const composer = screen.getByRole('textbox', { name: 'Browser composer' });

    composer.focus();
    act(() => {
      visualViewport.height = 500;
      visualViewport.dispatchEvent(new Event('resize'));
    });
    await act(async () => undefined);

    expect(view.container.querySelector('nav.fixed.bottom-0')).not.toBeNull();
    expect(main.className).toContain('pb-[var(--mobile-nav-clearance)]');
  });

  it('rebases native keyboard detection when a focused phone rotates', async () => {
    installNativeKeyboardBridge();
    const visualViewport = installVisualViewport();
    visualViewport.width = 375;
    visualViewport.height = 667;
    const view = render(
      <MemoryRouter initialEntries={['/']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route index element={<textarea aria-label="Rotating composer" />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );
    const main = view.container.querySelector('main#app-shell-scroll')!;
    const tabBar = () => view.container.querySelector('nav.fixed.bottom-0');
    const composer = screen.getByRole('textbox', { name: 'Rotating composer' });

    composer.focus();
    act(() => {
      visualViewport.width = 667;
      visualViewport.height = 375;
      visualViewport.dispatchEvent(new Event('resize'));
      window.dispatchEvent(new Event('resize'));
    });
    await flushViewportSync();
    await waitFor(() => expect(tabBar()).not.toBeNull());
    expect(main.className).toContain('pb-[var(--mobile-nav-clearance)]');
    composer.blur();
    await act(async () => undefined);
    expect(tabBar()).not.toBeNull();
    composer.focus();

    act(() => {
      visualViewport.width = 375;
      visualViewport.height = 667;
      visualViewport.dispatchEvent(new Event('resize'));
      window.dispatchEvent(new Event('resize'));
    });
    await flushViewportSync();
    await waitFor(() => expect(tabBar()).not.toBeNull());

    act(() => {
      visualViewport.height = 350;
      visualViewport.dispatchEvent(new Event('resize'));
    });
    await flushViewportSync();
    await waitFor(() => expect(tabBar()).toBeNull());

    act(() => {
      visualViewport.width = 667;
      visualViewport.height = 200;
      visualViewport.dispatchEvent(new Event('resize'));
      window.dispatchEvent(new Event('resize'));
    });
    await flushViewportSync();
    await waitFor(() => expect(tabBar()).toBeNull());

    act(() => {
      visualViewport.height = 220;
      visualViewport.dispatchEvent(new Event('resize'));
    });
    await flushViewportSync();
    await waitFor(() => expect(tabBar()).toBeNull());

    act(() => {
      visualViewport.height = 375;
      visualViewport.dispatchEvent(new Event('resize'));
    });
    await flushViewportSync();
    await waitFor(() => expect(tabBar()).not.toBeNull());
    expect(main.className).toContain('pb-[var(--mobile-nav-clearance)]');
  });

  it('applies the instance language while Settings controls stay unmounted', async () => {
    viewport.isDesktop = true;
    api.getConfig.mockResolvedValue({ language: 'zh', platforms: { enabled: [] } });

    render(
      <MemoryRouter initialEntries={['/']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route index element={<div data-testid="workbench" />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );

    expect(await screen.findByTestId('workbench')).toBeTruthy();
    expect(screen.queryByTestId('language-switcher')).toBeNull();
    await waitFor(() => expect(i18n.changeLanguage).toHaveBeenCalledWith('zh'));
  });

  it.each([
    ['keeps the reader language while setup is pending', { needs_setup: true }, []],
    ['applies the saved language once setup is finished', { needs_setup: false }, ['en']],
  ])('%s', async (_name, setupState, expected) => {
    viewport.isDesktop = true;
    // A fresh instance stores the default `en`; nobody chose it yet.
    api.getConfig.mockResolvedValue({ language: 'en', setup_state: setupState, platforms: { enabled: [] } });
    i18n.language = 'zh';

    render(
      <MemoryRouter initialEntries={['/']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route index element={<div data-testid="workbench" />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );

    expect(await screen.findByTestId('workbench')).toBeTruthy();
    await waitFor(() => expect(api.getConfig).toHaveBeenCalled());
    await act(async () => {});
    expect(i18n.changeLanguage.mock.calls.map(([code]: [string]) => code)).toEqual(expected);
  });

  // Not theirs, or not known yet (a session kept by an earlier version): no language comes from the instance.
  it.each([false, undefined])('leaves a visitor the language of their browser (own: %s)', async (own) => {
    viewport.isDesktop = true;
    instanceAuth.ownsInstance = own;
    api.getConfig.mockResolvedValue({ language: 'zh', platforms: { enabled: [] } });

    render(
      <MemoryRouter initialEntries={['/']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route index element={<div data-testid="workbench" />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );

    expect(await screen.findByTestId('workbench')).toBeTruthy();
    await waitFor(() => expect(api.getConfig).toHaveBeenCalled());
    await act(async () => {});
    expect(i18n.changeLanguage).not.toHaveBeenCalled();
  });

  it('keeps a language the user picked while the instance config was still being read', async () => {
    viewport.isDesktop = true;
    const instance = i18n;
    let answer: (config: unknown) => void = () => {};
    api.getConfig.mockReturnValue(new Promise((resolve) => { answer = resolve; }));

    render(
      <MemoryRouter initialEntries={['/']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route index element={<div data-testid="workbench" />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );
    expect(await screen.findByTestId('workbench')).toBeTruthy();

    // They pick before the read answers, from a control the shell never sees.
    await act(async () => { await selectLanguage(instance, 'zh'); });
    await act(async () => { answer({ language: 'en', platforms: { enabled: [] } }); });

    // A read that started before the pick cannot be the answer to it.
    expect(instance.changeLanguage.mock.calls.map(([code]) => code)).toEqual(['zh']);
    expect(instance.language).toBe('zh');
  });

  it('does not undo that pick when the language change itself starts the read again', async () => {
    viewport.isDesktop = true;
    const instance = i18n;
    // The instance config as it was before the pick — what a reader that cached
    // it, or one racing the save, still has to hand back.
    api.getConfig.mockResolvedValue({ language: 'en', platforms: { enabled: [] } });

    // A function, not one element: React skips a re-render handed back the very
    // element it already rendered, and the shell re-rendering is the point here.
    const tree = () => (
      <MemoryRouter initialEntries={['/']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route index element={<div data-testid="workbench" />} />
          </Route>
        </Routes>
      </MemoryRouter>
    );
    const view = render(tree());
    expect(await screen.findByTestId('workbench')).toBeTruthy();
    await waitFor(() => expect(api.getConfig).toHaveBeenCalledTimes(1));

    await act(async () => { await selectLanguage(instance, 'zh'); });

    // The language change replaces the object every consumer holds, which is
    // what sends the shell back for a second read of the older config.
    i18n = copyOf(instance);
    await act(async () => { view.rerender(tree()); });

    await waitFor(() => expect(api.getConfig).toHaveBeenCalledTimes(2));
    await act(async () => {});
    expect(instance.changeLanguage.mock.calls.map(([code]) => code)).toEqual(['zh']);
    expect(instance.language).toBe('zh');
  });

  it.each([
    'personal',
    null,
    'organization',
  ] as const)('keeps Settings in the Workbench sidebar without preference controls for %s instances', async (instanceKind) => {
    viewport.isDesktop = true;
    instanceAuth.instanceKind = instanceKind;

    render(
      <MemoryRouter initialEntries={['/']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route index element={<div data-testid="workbench" />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );

    expect(await screen.findByTestId('workbench')).toBeTruthy();
    expect(screen.getByRole('link', { name: 'appShell.openControlPanel' }).getAttribute('href')).toBe(
      '/settings/general',
    );
    expect(screen.queryByTestId('language-switcher')).toBeNull();
    expect(screen.queryByTestId('theme-toggle')).toBeNull();
    expect(screen.queryByTestId('account-menu')).toBeNull();
  });

  it('opens Settings on the section this device was left on', async () => {
    viewport.isDesktop = true;
    window.localStorage.setItem(SETTINGS_LAST_SECTION_STORAGE_KEY, '/settings/backends');
    const user = userEvent.setup();

    render(
      <MemoryRouter initialEntries={['/']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route index element={<div data-testid="workbench" />} />
            <Route path="settings/backends" element={<div data-testid="backends" />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );

    expect(await screen.findByTestId('workbench')).toBeTruthy();
    // Resolved on the link itself, not left to the Settings root to redirect,
    // so the section is what the click paints rather than what a second frame
    // corrects — and so the href a user hovers names where they will land.
    const settingsToggle = screen.getByRole('link', { name: 'appShell.openControlPanel' });
    expect(settingsToggle.getAttribute('href')).toBe('/settings/backends');

    await user.click(settingsToggle);
    expect(await screen.findByTestId('backends')).toBeTruthy();
  });

  it('follows the section another tab moved to', async () => {
    viewport.isDesktop = true;
    window.localStorage.setItem(SETTINGS_LAST_SECTION_STORAGE_KEY, '/settings/backends');

    render(
      <MemoryRouter initialEntries={['/']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route index element={<div data-testid="workbench" />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );

    expect(await screen.findByTestId('workbench')).toBeTruthy();
    const settingsToggle = screen.getByRole('link', { name: 'appShell.openControlPanel' });
    expect(settingsToggle.getAttribute('href')).toBe('/settings/backends');

    // A second tab of the same origin selecting a different row reaches this
    // one as a storage event. Without a subscriber the link keeps offering the
    // section the rail has left, for as long as nothing else rerenders here.
    act(() => {
      window.localStorage.setItem(SETTINGS_LAST_SECTION_STORAGE_KEY, '/settings/messages');
      window.dispatchEvent(new StorageEvent('storage', {
        key: SETTINGS_LAST_SECTION_STORAGE_KEY,
        newValue: '/settings/messages',
      }));
    });

    expect(screen.getByRole('link', { name: 'appShell.openControlPanel' }).getAttribute('href'))
      .toBe('/settings/messages');
  });

  it('uses the Settings button to return to the route that opened Settings', async () => {
    viewport.isDesktop = true;
    const user = userEvent.setup();

    render(
      <MemoryRouter initialEntries={['/chat/session-1']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route index element={<div data-testid="workbench" />} />
            <Route path="chat/:sessionId" element={<div data-testid="chat" />} />
            <Route path="settings/general" element={<SettingsExit testId="settings" />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );

    expect(await screen.findByTestId('chat')).toBeTruthy();
    const settingsToggle = screen.getByRole('link', { name: 'appShell.openControlPanel' });
    expect(settingsToggle.getAttribute('href')).toBe('/settings/general');
    await user.click(settingsToggle);

    expect(await screen.findByTestId('settings')).toBeTruthy();
    await user.click(screen.getByRole('button', { name: 'settings.close' }));
    expect(await screen.findByTestId('chat')).toBeTruthy();
  });

  it('returns to chat when a recovery action opens Settings without route state', async () => {
    viewport.isDesktop = true;
    api.getConfig.mockResolvedValue({
      config_recovery: { required: true, warnings: ['invalid-config'] },
    });
    const user = userEvent.setup();

    render(
      <MemoryRouter initialEntries={['/chat/session-1']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route path="chat/:sessionId" element={<div data-testid="chat" />} />
            <Route path="settings/diagnostics" element={<SettingsExit testId="diagnostics" />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );

    await user.click(await screen.findByRole('link', { name: 'configRecovery.action' }));
    expect(await screen.findByTestId('diagnostics')).toBeTruthy();

    await user.click(screen.getByRole('button', { name: 'settings.close' }));
    expect(await screen.findByTestId('chat')).toBeTruthy();
  });
});

describe('AppShell remote Apps access', () => {
  it('keeps one registered native account avatar for chat-capable users and viewers', async () => {
    const call = installNativeAccountBridge();
    const tree = () => (
      <MemoryRouter initialEntries={['/']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route index element={<div data-testid="workbench-surface" />} />
          </Route>
        </Routes>
      </MemoryRouter>
    );
    const view = render(tree());

    expect((await screen.findByRole('button', { name: 'appShell.accountMenuLabel' })).textContent).toBe('M');
    expect(call).toHaveBeenCalledWith(
      'app.setAccountActionAvailable',
      { available: true },
    );

    instanceAuth.capabilities.can_chat = false;
    view.rerender(tree());

    expect((await screen.findByRole('button', { name: 'appShell.accountMenuLabel' })).textContent).toBe('M');
    // Viewer retains the read-only Apps drawer (loaded on first open) to reach Show Pages without registering a second account avatar.
    expect(screen.queryByTestId('mobile-dock-drawer')).toBeNull();
    await userEvent.click(screen.getByRole('button', { name: 'nav.apps' }));
    expect((await screen.findByTestId('mobile-dock-drawer')).getAttribute('data-open')).toBe('true');
    expect(call.mock.calls.filter(([method]) => method === 'app.setAccountActionAvailable')).toEqual([
      ['app.setAccountActionAvailable', { available: true }],
    ]);
  });

  it('leaves account presentation to the compatibility shell at desktop width', async () => {
    viewport.isDesktop = true;
    const userAgent = vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue('AvibeAndroidCompat/1');
    const call = vi.fn(async () => null);
    Object.defineProperty(window, 'avibeAndroidVoice', {
      configurable: true,
      value: { contract: 1, platform: 'android', capabilities: { accountPresentation: 2 }, call, on: vi.fn() },
    });
    try {
      render(
        <MemoryRouter initialEntries={['/']}>
          <Routes>
            <Route element={<AppShell />}>
              <Route index element={<div data-testid="workbench-surface" />} />
            </Route>
          </Routes>
        </MemoryRouter>,
      );
      await screen.findByTestId('workbench-surface');
      expect(call.mock.calls).toEqual([['app.setAccountActionAvailable', { available: false }]]);
    } finally {
      cleanup();
      Reflect.deleteProperty(window, 'avibeAndroidVoice');
      userAgent.mockRestore();
    }
  });

  it('gives the mobile Show Page app the full viewport without duplicate shell chrome', async () => {
    render(
      <MemoryRouter initialEntries={['/apps/show/session-1']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route path="apps/show/:sessionId" element={<div data-testid="show-page-surface" />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );

    const surface = await screen.findByTestId('show-page-surface');
    expect(screen.queryByRole('banner')).toBeNull();
    expect(document.querySelector('nav.fixed.inset-x-0.bottom-0')).toBeNull();
    expect(surface.parentElement?.className).toContain('min-h-0 flex-1 p-0');
    expect(surface.parentElement?.className).not.toContain('px-4 py-5');
  });

  it.each(['/apps/files', '/apps/terminal', '/apps/editor'])('gives the mobile built-in app %s the full viewport', async (path) => {
    render(
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route element={<AppShell />}>
            <Route path={path.slice(1)} element={<div data-testid="builtin-app-surface" />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );

    const surface = await screen.findByTestId('builtin-app-surface');
    expect(screen.queryByRole('banner')).toBeNull();
    expect(document.querySelector('nav.fixed.inset-x-0.bottom-0')).toBeNull();
    expect(surface.parentElement?.className).toContain('min-h-0 flex-1 p-0');
    expect(surface.parentElement?.className).not.toContain('px-4 py-5');
  });

  it('keeps the sidebar offset for desktop embedded apps', async () => {
    viewport.isDesktop = true;
    render(
      <MemoryRouter initialEntries={['/apps/terminal']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route path="/apps/terminal" element={<div data-testid="desktop-terminal-surface" />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );

    const surface = await screen.findByTestId('desktop-terminal-surface');
    expect(document.querySelector('main')?.className).toContain('md:ml-[var(--app-sidebar-w)]');
    expect(surface.parentElement?.className).toContain('md:px-10 md:py-8');
  });

  it.each([
    ['owner', true],
    ['member', false],
  ])('mounts the Apps shell for an authenticated remote %s', async (_role, canManageInstance) => {
    viewport.isDesktop = true;
    saveWorkbenchWindows([{
      id: 'win-1',
      appId: 'files',
      bounds: { x: 100, y: 100, width: 760, height: 520 },
      z: 1,
      minimized: false,
      maximized: false,
    }]);
    instanceAuth.capabilities.can_manage_instance = canManageInstance;
    instanceAuth.capabilities.can_chat = true;

    render(
      <MemoryRouter initialEntries={['/']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route index element={<div data-testid="workbench-surface" />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );

    expect(await screen.findByTestId('workbench-surface')).toBeTruthy();
    expect(screen.getByTestId('dock-provider')).toBeTruthy();
    expect(screen.getByTestId('apps-launcher')).toBeTruthy();
    // Closed-by-default mobile drawer stays unmounted until the Apps tab opens it.
    expect(screen.queryByTestId('mobile-dock-drawer')).toBeNull();
    await userEvent.click(screen.getByRole('button', { name: 'nav.apps' }));
    expect((await screen.findByTestId('mobile-dock-drawer')).getAttribute('data-open')).toBe('true');
    expect(await screen.findByTestId('window-layer')).toBeTruthy();
  });

  it('hides Apps surfaces and redirects App routes when neither chat nor Show Pages is allowed', async () => {
    instanceAuth.capabilities.can_chat = false;
    instanceAuth.capabilities.can_use_show_pages = false;

    render(
      <MemoryRouter initialEntries={['/apps/library']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route path="apps/library" element={<div data-testid="library-surface" />} />
            <Route index element={<div data-testid="workbench-surface" />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );

    expect(await screen.findByTestId('workbench-surface')).toBeTruthy();
    expect(screen.queryByTestId('library-surface')).toBeNull();
    expect(screen.queryByTestId('apps-launcher')).toBeNull();
    expect(screen.queryByTestId('mobile-dock-drawer')).toBeNull();
    expect(screen.queryByTestId('window-layer')).toBeNull();
    expect(screen.getByTestId('dock-provider').getAttribute('data-enabled')).toBe('false');
  });

  it('keeps the requested App route while replayed capabilities still deny it, until the check confirms', async () => {
    // A cold start replays the last session (App.tsx AuthGuard). The reader has
    // been granted Apps since then; the replayed capabilities do not know yet.
    instanceAuth.provisional = true;
    instanceAuth.capabilities.can_chat = false;
    const tree = () => (
      <MemoryRouter initialEntries={['/apps/library']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route path="apps/library" element={<div data-testid="library-surface" />} />
            <Route index element={<div data-testid="redirected-workbench" />} />
          </Route>
        </Routes>
      </MemoryRouter>
    );
    const view = render(tree());
    await act(async () => undefined);
    expect(screen.queryByTestId('redirected-workbench')).toBeNull();

    // The check answers with the grant.
    instanceAuth.provisional = false;
    instanceAuth.capabilities.can_chat = true;
    view.rerender(tree());
    expect(await screen.findByTestId('library-surface')).toBeTruthy();
  });

  it.each([
    ['owner', true],
    ['member', false],
  ])('keeps App Library available to a remote %s', async (_role, canManageInstance) => {
    instanceAuth.capabilities.can_manage_instance = canManageInstance;
    instanceAuth.capabilities.can_chat = true;

    render(
      <MemoryRouter initialEntries={['/apps/library']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route path="apps/library" element={<div data-testid="library-surface" />} />
            <Route index element={<div data-testid="redirected-workbench" />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );

    expect(await screen.findByTestId('library-surface')).toBeTruthy();
    expect(screen.queryByTestId('redirected-workbench')).toBeNull();
  });

  it.each([
    '/apps/files',
    '/apps/editor',
    '/apps/terminal',
    '/apps/library',
    '/apps/show/session-1',
  ])('keeps the remote App route %s available when legacy capabilities are false', async (path) => {
    instanceAuth.capabilities.can_manage_instance = false;
    instanceAuth.capabilities.can_chat = true;

    render(
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route element={<AppShell />}>
            <Route path={path.slice(1)} element={<div data-testid="app-surface" />} />
            <Route index element={<div data-testid="redirected-workbench" />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );

    expect(await screen.findByTestId('app-surface')).toBeTruthy();
    expect(screen.queryByTestId('redirected-workbench')).toBeNull();
  });

  it('lets a Viewer open an authorized Show Page app without the Editor Apps capability', async () => {
    instanceAuth.capabilities.can_manage_instance = false;
    instanceAuth.capabilities.can_chat = false;
    instanceAuth.capabilities.can_use_show_pages = true;

    render(
      <MemoryRouter initialEntries={['/apps/show/session-1']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route path="apps/show/:sessionId" element={<div data-testid="show-page-surface" />} />
            <Route index element={<div data-testid="redirected-workbench" />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );

    expect(await screen.findByTestId('show-page-surface')).toBeTruthy();
    expect(screen.queryByTestId('redirected-workbench')).toBeNull();
  });

  it('exposes read-only Apps/Library entry for a Viewer while withholding Editor-only built-in Apps', async () => {
    viewport.isDesktop = true;
    saveWorkbenchWindows([{
      id: 'win-1',
      appId: 'library',
      bounds: { x: 100, y: 100, width: 760, height: 520 },
      z: 1,
      minimized: false,
      maximized: false,
    }]);
    instanceAuth.capabilities.can_manage_instance = false;
    instanceAuth.capabilities.can_chat = false;
    instanceAuth.capabilities.can_use_show_pages = true;

    render(
      <MemoryRouter initialEntries={['/apps/library']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route path="apps/library" element={<div data-testid="library-surface" />} />
            <Route index element={<div data-testid="workbench-surface" />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );

    expect(await screen.findByTestId('library-surface')).toBeTruthy();
    expect(screen.getByTestId('apps-launcher')).toBeTruthy();
    expect(screen.queryByTestId('mobile-dock-drawer')).toBeNull();
    expect(await screen.findByTestId('window-layer')).toBeTruthy();
    expect(screen.getByTestId('dock-provider').getAttribute('data-enabled')).toBe('false');

    for (const editorPath of ['/apps/files', '/apps/terminal', '/apps/editor']) {
      cleanup();
      render(
        <MemoryRouter initialEntries={[editorPath]}>
          <Routes>
            <Route element={<AppShell />}>
              <Route path={editorPath.slice(1)} element={<div data-testid="editor-app-surface" />} />
              <Route index element={<div data-testid="workbench-surface" />} />
            </Route>
          </Routes>
        </MemoryRouter>,
      );
      expect(await screen.findByTestId('workbench-surface')).toBeTruthy();
      expect(screen.queryByTestId('editor-app-surface')).toBeNull();
    }
  });

  it('redirects a Member away from Owner-only Voicebox while allowing other Settings › Experimental routes, and blocks Viewers from all', async () => {
    instanceAuth.capabilities.can_manage_instance = true;
    instanceAuth.capabilities.is_instance_owner = false;

    for (const path of ['/settings/experimental', '/settings/experimental/source-filter']) {
      cleanup();
      render(
        <MemoryRouter initialEntries={[path]}>
          <Routes>
            <Route element={<AppShell />}>
              <Route path="settings/experimental/*" element={<div data-testid="experimental-surface" />} />
              <Route path="settings/experimental" element={<div data-testid="experimental-surface" />} />
              <Route index element={<div data-testid="workbench-surface" />} />
            </Route>
          </Routes>
        </MemoryRouter>,
      );
      expect(await screen.findByTestId('experimental-surface')).toBeTruthy();
    }

    cleanup();
    render(
      <MemoryRouter initialEntries={['/settings/experimental/voicebox']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route path="settings/experimental/*" element={<div data-testid="experimental-surface" />} />
            <Route path="settings/experimental" element={<div data-testid="experimental-surface" />} />
            <Route index element={<div data-testid="workbench-surface" />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );
    expect(await screen.findByTestId('workbench-surface')).toBeTruthy();
    expect(screen.queryByTestId('experimental-surface')).toBeNull();

    instanceAuth.capabilities.can_manage_instance = false;
    cleanup();
    render(
      <MemoryRouter initialEntries={['/settings/experimental']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route path="settings/experimental/*" element={<div data-testid="experimental-surface" />} />
            <Route path="settings/experimental" element={<div data-testid="experimental-surface" />} />
            <Route index element={<div data-testid="workbench-surface" />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );
    expect(await screen.findByTestId('workbench-surface')).toBeTruthy();
    expect(screen.queryByTestId('experimental-surface')).toBeNull();
  });

  it('redirects lower roles away from Settings › Computer Use without mounting it, while allowing instance managers', async () => {
    instanceAuth.capabilities.can_manage_instance = false;
    instanceAuth.capabilities.can_chat = false;

    render(
      <MemoryRouter initialEntries={['/settings/computer-use']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route path="settings/computer-use" element={<div data-testid="computer-use-surface" />} />
            <Route index element={<div data-testid="workbench-surface" />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );
    expect(await screen.findByTestId('workbench-surface')).toBeTruthy();
    expect(screen.queryByTestId('computer-use-surface')).toBeNull();

    cleanup();
    instanceAuth.capabilities.can_manage_instance = true;
    instanceAuth.capabilities.is_instance_owner = false;
    render(
      <MemoryRouter initialEntries={['/settings/computer-use']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route path="settings/computer-use" element={<div data-testid="computer-use-surface" />} />
            <Route index element={<div data-testid="workbench-surface" />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );
    expect(await screen.findByTestId('computer-use-surface')).toBeTruthy();
  });
});

// Read-only members need the host guidance even though no update control is allowed.
it.each(['editor', 'viewer'])('mounts the version badge for a read-capable %s', async () => {
  viewport.isDesktop = true;
  instanceAuth.capabilities.can_manage_instance = false;
  instanceAuth.capabilities.can_read_instance = true;
  render(<MemoryRouter initialEntries={['/']}><Routes><Route element={<AppShell />}><Route index element={<div />} /></Route></Routes></MemoryRouter>);
  expect(await screen.findByTestId('version-badge')).toBeTruthy();
});

// Once the shell is up it fetches the other routed pages in idle time, one at a
// time (src/routePages.ts). That chain belongs to the shell: when the shell
// goes, a step still pending must not schedule another, or its timer fires into
// a closed window, or into a test environment already torn down.
describe('AppShell route prefetch', () => {
  // Fresh modules, so the chain starts from its first page; jsdom has no
  // requestIdleCallback, so each step waits on a timer.
  const startShell = async () => {
    vi.resetModules();
    const [{ AppShell: Shell }, pages, { LazyNewProjectDialog }] = await Promise.all([
      import('./AppShell'),
      import('../routePages'),
      import('./workbench/LazyNewProjectDialog'),
    ]);
    let finishFirst!: () => void;
    const firstStep = new Promise<void>((resolve) => { finishFirst = resolve; });
    // The order is routePages' own: the new-project dialog, then the conversation.
    const first = vi.spyOn(LazyNewProjectDialog, 'preload').mockReturnValue(firstStep as never);
    const second = vi.spyOn(pages.ChatPage, 'preload').mockResolvedValue(undefined as never);
    const view = render(
      <MemoryRouter initialEntries={['/']}>
        <Routes>
          <Route element={<Shell />}>
            <Route index element={<div data-testid="workbench-surface" />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );
    // The first idle step starts the first page, which stays on its way.
    await act(async () => { vi.advanceTimersByTime(5_000); });
    expect(first).toHaveBeenCalledOnce();
    return { view, finishFirst, second };
  };

  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('goes on to the next page while the shell stays', async () => {
    const { finishFirst, second } = await startShell();

    await act(async () => { finishFirst(); });
    await act(async () => { vi.advanceTimersByTime(5_000); });

    expect(second).toHaveBeenCalledOnce();
  });

  it('runs no later step once the shell unmounts while a page is on its way', async () => {
    const { view, finishFirst, second } = await startShell();

    view.unmount();
    await act(async () => { finishFirst(); });
    await act(async () => { vi.advanceTimersByTime(60_000); });

    expect(second).not.toHaveBeenCalled();
  });

  it('leaves no step waiting once the shell unmounts between pages', async () => {
    const { view, finishFirst, second } = await startShell();
    await act(async () => { finishFirst(); });
    expect(vi.getTimerCount()).toBeGreaterThan(0);

    view.unmount();

    expect(vi.getTimerCount()).toBe(0);
    await act(async () => { vi.advanceTimersByTime(60_000); });
    expect(second).not.toHaveBeenCalled();
  });
});

it('the Web bottom row shows the running state on the left and the version chip on the right', async () => {
  viewport.isDesktop = true;
  render(<MemoryRouter><Routes><Route element={<AppShell />}><Route path="*" element={<div />} /></Route></Routes></MemoryRouter>);
  // VersionBadge is stubbed in this file; its chip is covered by DesktopAccountRow.test.
  const badge = await screen.findByTestId('version-badge');
  const row = document.querySelector('[data-sidebar-footer] [data-sidebar-status-row]')!;
  expect(row.firstElementChild!.querySelector('[data-status-indicator]')).toBeTruthy();
  expect(row.lastElementChild!.contains(badge)).toBe(true);
});

it('uses the real footer slot without replacing the Apps/Settings tools', async () => {
  viewport.isDesktop = true;
  render(<MemoryRouter><Routes><Route element={<AppShell footer={({ tools }) => <AppShellFooter tools={tools}><span>Injected account row</span></AppShellFooter>} />}><Route path="*" element={<div />} /></Route></Routes></MemoryRouter>);
  expect(await screen.findByText('Injected account row')).toBeTruthy();
  const footer = document.querySelector('[data-sidebar-footer]')!;
  expect(footer.querySelector('[data-settings-toggle]')).toBeTruthy();
  expect(footer.firstElementChild?.className).toContain('h-[39px]');
  // Only the desktop app's footer draws the line above its bottom row (Max, 2026-11-22).
  expect(footer.querySelector('[data-sidebar-footer-divider]')).toBeNull();
});

it('a divided footer draws its line between the tools and the bottom row', () => {
  render(<AppShellFooter tools={<span>Tools</span>} divided><span>Bottom row</span></AppShellFooter>);
  const footer = document.querySelector('[data-sidebar-footer]')!;
  const line = footer.querySelector('[data-sidebar-footer-divider]')!;
  expect(line.getAttribute('aria-hidden')).toBe('true');
  expect(line.previousElementSibling).toBe(footer.firstElementChild);
  expect(line.nextElementSibling?.textContent).toBe('Bottom row');
});

it('shows the startup disk-space refusal under Stopped in the Web sidebar and omits it when absent', async () => {
  viewport.isDesktop = true;
  status.state = 'stopped';
  status.startup_refusal = undefined;
  try {
    render(<MemoryRouter><Routes><Route element={<AppShell />}><Route path="*" element={<div />} /></Route></Routes></MemoryRouter>);
    await screen.findByTestId('version-badge');
    const footer = document.querySelector('[data-sidebar-footer]')!;
    expect(footer.querySelector('[data-startup-refusal]')).toBeNull();
    expect(footer.querySelector('[data-sidebar-status-group]')).toBeNull();
    cleanup();

    status.startup_refusal = {
      kind: 'insufficient_disk_space',
      need_bytes: 2_100_000_001,
      path: '/Volumes/Data/Avibe/state',
      nothing_changed: true,
    };
    render(<MemoryRouter><Routes><Route element={<AppShell />}><Route path="*" element={<div />} /></Route></Routes></MemoryRouter>);
    await screen.findByTestId('version-badge');
    const notice = document.querySelector('[data-sidebar-footer] [data-startup-refusal]')!;
    expect(notice.getAttribute('role')).toBe('alert');
    expect(notice.querySelector('p')?.textContent).toBe('common.startupRefusal.insufficientDiskSpace');
    const startButton = notice.querySelector('button')!;
    expect(startButton.textContent).toContain('common.start');
    await userEvent.click(startButton);
    expect(statusControl).toHaveBeenCalledWith('start');
  } finally {
    status.state = 'ready';
    status.startup_refusal = undefined;
  }
});

it('keeps the mobile page glow on the non-scrolling shell and desktop glow on a fixed backdrop instead of the scrolling main', () => {
  viewport.isDesktop = false;
  for (const path of ['/vaults', '/agents', '/inbox', '/projects']) {
    const view = render(
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route element={<AppShell />}>
            <Route path="*" element={<div />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );
    const main = view.container.querySelector('main#app-shell-scroll')!;
    const shell = main.parentElement!;
    const glow = shell.querySelector('[data-app-shell-glow="console"]')!;
    expect(shell.className.split(/\s+/)).toContain('max-md:page-glow-console');
    expect(shell.className.split(/\s+/)).not.toContain('md:bg-background');
    expect(main.className).not.toContain('page-glow-');
    expect(glow).toBeTruthy();
    expect(glow.getAttribute('aria-hidden')).toBe('true');
    expect(glow.className.split(/\s+/)).toEqual(expect.arrayContaining([
      'pointer-events-none',
      'fixed',
      'inset-0',
      '-z-10',
      'hidden',
      'md:block',
      'page-glow-console',
    ]));
    cleanup();
  }

  const homeView = render(
    <MemoryRouter initialEntries={['/']}>
      <Routes>
        <Route element={<AppShell />}>
          <Route index element={<div />} />
        </Route>
      </Routes>
    </MemoryRouter>,
  );
  const homeMain = homeView.container.querySelector('main#app-shell-scroll')!;
  const homeShell = homeMain.parentElement!;
  expect(homeShell.className.split(/\s+/)).toContain('bg-background');
  expect(homeShell.className).not.toContain('page-glow-');
  expect(homeMain.className.split(/\s+/)).toContain('bg-background');
  expect(homeMain.className).not.toContain('page-glow-');
  expect(homeShell.querySelector('[data-app-shell-glow]')).toBeNull();
  cleanup();

  // Settings opened over Home must still take the settings glow on phones and desktop backdrop.
  const homeOrigin = {
    historyIndex: 0,
    location: { pathname: '/', search: '', hash: '', state: null, key: 'home-origin' },
  };
  const settingsOverHome = render(
    <MemoryRouter
      initialEntries={[
        '/',
        { pathname: '/settings/general', state: settingsOverlayStateForOrigin(homeOrigin, null) },
      ]}
      initialIndex={1}
    >
      <Routes>
        <Route element={<AppShell />}>
          <Route path="settings/general" element={<div />} />
        </Route>
      </Routes>
    </MemoryRouter>,
  );
  const settingsMain = settingsOverHome.container.querySelector('main#app-shell-scroll')!;
  const settingsShell = settingsMain.parentElement!;
  const settingsGlow = settingsShell.querySelector('[data-app-shell-glow="settings"]')!;
  expect(settingsShell.className.split(/\s+/)).toContain('max-md:page-glow-settings');
  expect(settingsShell.className.split(/\s+/)).not.toContain('md:bg-background');
  expect(settingsMain.className).not.toContain('page-glow-');
  expect(settingsGlow).toBeTruthy();
  expect(settingsGlow.className.split(/\s+/)).toEqual(expect.arrayContaining([
    'pointer-events-none',
    'fixed',
    'inset-0',
    '-z-10',
    'hidden',
    'md:block',
    'page-glow-settings',
  ]));

  // Guard against re-introducing `background-attachment: fixed` in source CSS,
  // which forces macOS WKWebView to repaint all mounted rows on every scroll tick.
  const indexCss = fs
    .readFileSync(path.resolve(__dirname, '../index.css'), 'utf8')
    .replace(/\/\*[\s\S]*?\*\//g, '');
  expect(indexCss).not.toMatch(/background-attachment\s*:\s*fixed/i);
});

it('isolates StatusContext updates to SidebarStatusFooter without re-rendering AppShell or Outlet', async () => {
  viewport.isDesktop = true;
  status.state = 'stopped';
  const onOutletCommit = vi.fn();
  const OutletCounter = () => {
    useEffect(() => {
      onOutletCommit();
    });
    return <div data-testid="outlet-probe" />;
  };

  try {
    render(
      <MemoryRouter initialEntries={['/']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route index element={<OutletCounter />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );

    await screen.findByTestId('outlet-probe');
    await screen.findByText('common.stopped');
    const commitsBeforeStatusUpdate = onOutletCommit.mock.calls.length;

    act(() => {
      status.state = 'running';
      notifyStatus();
    });

    await screen.findByText('common.running');
    expect(onOutletCommit).toHaveBeenCalledTimes(commitsBeforeStatusUpdate);
  } finally {
    status.state = 'ready';
    notifyStatus();
  }
});

it('isolates totalUnread and pending vault/device request updates from AppShell, Outlet, and WorkbenchSidebar on desktop', async () => {
  viewport.isDesktop = true;
  const onOutletCommit = vi.fn();
  const OutletCounter = () => {
    useEffect(() => {
      onOutletCommit();
    });
    return <div data-testid="outlet-probe" />;
  };
  const PendingConsumer = () => {
    const vault = usePendingVaultRequestsList();
    const device = usePendingDeviceRequestsList();
    return <div data-testid="pending-counts">{vault.requests.length}:{device.requests.length}</div>;
  };

  render(
    <MemoryRouter initialEntries={['/']}>
      <Routes>
        <Route element={<AppShell />}>
          <Route
            index
            element={
              <>
                <OutletCounter />
                <PendingConsumer />
              </>
            }
          />
        </Route>
      </Routes>
    </MemoryRouter>,
  );

  await screen.findByTestId('outlet-probe');
  await screen.findByTestId('workbench-sidebar');
  await waitFor(() => {
    expect(api.getConfig).toHaveBeenCalled();
    expect(api.getVaultRequests).toHaveBeenCalled();
    expect(api.getPendingDeviceRequests).toHaveBeenCalled();
  });
  await act(async () => {
    await Promise.resolve();
  });
  expect(screen.getByTestId('pending-counts').textContent).toBe('0:0');

  const outletCommitsBefore = onOutletCommit.mock.calls.length;
  const sidebarRendersBefore = workbenchSidebarMockState.renders;
  const initialOnOpenSearch = workbenchSidebarMockState.lastOnOpenSearch;

  api.getVaultRequests.mockResolvedValue({
    ok: true,
    requests: [{ id: 'vrq_1', request_type: 'access', card: { request_type: 'access' } }],
  });
  api.getPendingDeviceRequests.mockResolvedValue({
    ok: true,
    requests: [{ id: 'drq_1', expires_at: '2099-01-01T00:00:00Z', fire_at: '2099-01-01T00:00:00Z' }],
  });

  await act(async () => {
    inbox.totalUnread = 4;
    inbox.badgeTotal = 4;
    notifyInbox();
    for (const listener of [...eventListeners]) {
      listener.onVaultsUpdated?.();
      listener.onDeviceRequestsUpdated?.();
    }
  });

  await waitFor(() => {
    expect(screen.getByTestId('pending-counts').textContent).toBe('1:1');
  });

  expect(onOutletCommit).toHaveBeenCalledTimes(outletCommitsBefore);
  expect(workbenchSidebarMockState.renders).toBe(sidebarRendersBefore);
  expect(workbenchSidebarMockState.lastOnOpenSearch).toBe(initialOnOpenSearch);
});

it('shows the combined badgeTotal + pending vault + pending device badge on the mobile Inbox tab, ignoring muted unread', async () => {
  viewport.isDesktop = false;
  inbox.totalUnread = 7;
  inbox.badgeTotal = 3;
  api.getVaultRequests.mockResolvedValue({
    ok: true,
    requests: [
      { id: 'vrq_1', request_type: 'access', card: { request_type: 'access' } },
      { id: 'vrq_2', request_type: 'sign', card: { request_type: 'sign' } },
    ],
  });
  api.getPendingDeviceRequests.mockResolvedValue({
    ok: true,
    requests: [{ id: 'drq_1', expires_at: '2099-01-01T00:00:00Z', fire_at: '2099-01-01T00:00:00Z' }],
  });

  render(
    <MemoryRouter initialEntries={['/']}>
      <Routes>
        <Route element={<AppShell />}>
          <Route index element={<div data-testid="mobile-home" />} />
        </Route>
      </Routes>
    </MemoryRouter>,
  );

  await screen.findByTestId('mobile-home');
  const inboxTab = screen.getByRole('link', { name: /nav\.inbox/ });
  // 3 loud unread + 2 vault + 1 device = 6 (4 muted unread excluded)
  await waitFor(() => {
    expect(inboxTab.textContent).toContain('6');
  });

  await act(async () => {
    inbox.totalUnread = 9;
    inbox.badgeTotal = 5;
    notifyInbox();
  });
  await waitFor(() => {
    expect(inboxTab.textContent).toContain('8');
  });

  // Muted-only unread leaves only the pending request count (0 + 2 + 1 = 3).
  await act(async () => {
    inbox.totalUnread = 4;
    inbox.badgeTotal = 0;
    notifyInbox();
  });
  await waitFor(() => {
    expect(inboxTab.textContent).toContain('3');
  });
});

it('shows recoverable retry UI when WindowLayer fails to load and mounts it on retry', async () => {
  const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
  viewport.isDesktop = true;
  windowLayerMockState.shouldThrow = true;
  localStorage.setItem(
    'avibe.workbench.windows.v1',
    JSON.stringify({
      version: 1,
      windows: [
        {
          id: 'win-1',
          appId: 'library',
          bounds: { x: 100, y: 100, width: 500, height: 400 },
          z: 1,
          minimized: false,
          maximized: false,
        },
      ],
    }),
  );

  try {
    render(
      <ToastProvider>
        <MemoryRouter initialEntries={['/']}>
          <Routes>
            <Route element={<AppShell />}>
              <Route index element={<div data-testid="shell-route-alive">Route alive</div>} />
            </Route>
          </Routes>
        </MemoryRouter>
      </ToastProvider>,
    );

    expect(await screen.findByTestId('shell-route-alive')).toBeTruthy();
    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toContain('errorBoundary.chunkLoadTitle');

    windowLayerMockState.shouldThrow = false;
    await userEvent.click(screen.getByRole('button', { name: 'errorBoundary.retry' }));

    expect(await screen.findByTestId('window-layer')).toBeTruthy();
  } finally {
    windowLayerMockState.shouldThrow = false;
    localStorage.removeItem('avibe.workbench.windows.v1');
    consoleError.mockRestore();
  }
});

it('isolates a failing optional desktop chrome widget without tearing down AppShell or Outlet', async () => {
  const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
  viewport.isDesktop = true;
  versionBadgeMockState.error = new TypeError('Failed to fetch dynamically imported module: VersionBadge.js');

  try {
    const view = render(
      <MemoryRouter initialEntries={['/']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route index element={<div data-testid="shell-route-alive">Route alive</div>} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );

    expect(await screen.findByTestId('shell-route-alive')).toBeTruthy();
    expect(await screen.findByTestId('workbench-sidebar')).toBeTruthy();
    expect(screen.queryByTestId('version-badge')).toBeNull();
    view.unmount();

    versionBadgeMockState.error = null;
    render(
      <ToastProvider>
        <MemoryRouter initialEntries={['/']}>
          <Routes>
            <Route element={<AppShell />}>
              <Route index element={<div data-testid="shell-route-alive">Route alive</div>} />
            </Route>
          </Routes>
        </MemoryRouter>
      </ToastProvider>,
    );

    expect(await screen.findByTestId('version-badge')).toBeTruthy();
  } finally {
    versionBadgeMockState.error = null;
    consoleError.mockRestore();
  }
});

it.each([
  ['chunk-load', new TypeError('Failed to fetch dynamically imported module: WorkbenchSidebar.js'), 'errorBoundary.chunkLoadTitle'],
  ['runtime', new Error('sidebar render boom'), 'errorBoundary.title'],
] as const)('reports %s errors in the WorkbenchSidebar boundary and recovers on retry', async (_kind, error, expectedTitle) => {
  const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
  viewport.isDesktop = true;
  workbenchSidebarMockState.error = error;

  try {
    render(
      <ToastProvider>
        <MemoryRouter initialEntries={['/']}>
          <Routes>
            <Route element={<AppShell />}>
              <Route index element={<div data-testid="shell-route-alive">Route alive</div>} />
            </Route>
          </Routes>
        </MemoryRouter>
      </ToastProvider>,
    );

    expect(await screen.findByTestId('shell-route-alive')).toBeTruthy();
    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toContain(expectedTitle);

    workbenchSidebarMockState.error = null;
    await userEvent.click(screen.getByRole('button', { name: 'errorBoundary.retry' }));

    expect(await screen.findByTestId('workbench-sidebar')).toBeTruthy();
  } finally {
    workbenchSidebarMockState.error = null;
    consoleError.mockRestore();
  }
});

it('defers AppsLauncher on mobile and isolates a failing desktop AppsLauncher without tearing down AppShell', async () => {
  const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});

  try {
    viewport.isDesktop = false;
    const mobileView = render(
      <MemoryRouter initialEntries={['/']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route index element={<div data-testid="shell-route-alive">Route alive</div>} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );
    expect(await screen.findByTestId('shell-route-alive')).toBeTruthy();
    expect(screen.queryByTestId('apps-launcher')).toBeNull();
    mobileView.unmount();

    viewport.isDesktop = true;
    appsLauncherMockState.error = new TypeError('Failed to fetch dynamically imported module: AppsLauncher.js');
    const failedView = render(
      <MemoryRouter initialEntries={['/']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route index element={<div data-testid="shell-route-alive">Route alive</div>} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );

    expect(await screen.findByTestId('shell-route-alive')).toBeTruthy();
    expect(await screen.findByTestId('workbench-sidebar')).toBeTruthy();
    expect(screen.queryByTestId('apps-launcher')).toBeNull();
    failedView.unmount();

    appsLauncherMockState.error = null;
    render(
      <ToastProvider>
        <MemoryRouter initialEntries={['/']}>
          <Routes>
            <Route element={<AppShell />}>
              <Route index element={<div data-testid="shell-route-alive">Route alive</div>} />
            </Route>
          </Routes>
        </MemoryRouter>
      </ToastProvider>,
    );

    expect(await screen.findByTestId('apps-launcher')).toBeTruthy();
  } finally {
    appsLauncherMockState.error = null;
    consoleError.mockRestore();
  }
});

it('resets LazyMobileDockDrawer after a transient load failure so reopening Apps succeeds', async () => {
  const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
  const resetSpy = vi.spyOn(LazyMobileDockDrawer, 'reset');

  try {
    viewport.isDesktop = false;
    mobileDockDrawerMockState.error = new TypeError('Failed to fetch dynamically imported module: MobileDockDrawer.js');

    render(
      <ToastProvider>
        <MemoryRouter initialEntries={['/']}>
          <Routes>
            <Route element={<AppShell />}>
              <Route index element={<div data-testid="shell-route-alive">Route alive</div>} />
            </Route>
          </Routes>
        </MemoryRouter>
      </ToastProvider>,
    );

    expect(await screen.findByTestId('shell-route-alive')).toBeTruthy();
    await userEvent.click(screen.getByRole('button', { name: 'nav.apps' }));
    await waitFor(() => expect(resetSpy).toHaveBeenCalledTimes(1));
    expect(screen.queryByTestId('mobile-dock-drawer')).toBeNull();

    mobileDockDrawerMockState.error = null;
    await userEvent.click(screen.getByRole('button', { name: 'nav.apps' }));
    expect((await screen.findByTestId('mobile-dock-drawer')).getAttribute('data-open')).toBe('true');
  } finally {
    mobileDockDrawerMockState.error = null;
    resetSpy.mockRestore();
    consoleError.mockRestore();
  }
});

it('transitions from /setup to /projects without hook-order errors and marks Workbench active on /topics/:place when topic_list is on', async () => {
  viewport.isDesktop = false;
  instanceAuth.topicList = true;

  const SetupStep = () => {
    const navigate = useNavigate();
    return (
      <button type="button" onClick={() => navigate('/projects')}>
        finish-setup
      </button>
    );
  };

  const ProjectsStep = () => {
    const navigate = useNavigate();
    return (
      <button type="button" onClick={() => navigate('/topics/proj_harbor')}>
        open-all-topics
      </button>
    );
  };

  render(
    <ToastProvider>
      <MemoryRouter initialEntries={['/setup']}>
        <Routes>
          <Route element={<AppShell />}>
            <Route path="/setup" element={<SetupStep />} />
            <Route path="/projects" element={<ProjectsStep />} />
            <Route path="/topics/:place" element={<div data-testid="topics-place">All topics</div>} />
          </Route>
        </Routes>
      </MemoryRouter>
    </ToastProvider>,
  );

  await userEvent.click(screen.getByRole('button', { name: 'finish-setup' }));
  expect(await screen.findByRole('button', { name: 'open-all-topics' })).toBeTruthy();

  await userEvent.click(screen.getByRole('button', { name: 'open-all-topics' }));
  expect(await screen.findByTestId('topics-place')).toBeTruthy();
  expect(screen.getByRole('link', { name: 'nav.workbench' }).className).toContain('text-mint-ink');
});

describe('AppShell desktop inner scroll', () => {
  it.each(['/agents', '/skills', '/vaults', '/inbox'])('uses <main id="app-shell-scroll"> as the desktop scroll container on %s', async (path) => {
    viewport.isDesktop = true;
    render(
      <ToastProvider>
        <MemoryRouter initialEntries={[path]}>
          <Routes>
            <Route element={<AppShell />}>
              <Route path={path} element={<div data-testid="inner-scroll-page" />} />
            </Route>
          </Routes>
        </MemoryRouter>
      </ToastProvider>,
    );

    expect(await screen.findByTestId('inner-scroll-page')).toBeTruthy();
    const main = document.getElementById('app-shell-scroll');
    expect(main).toBeTruthy();
    expect(main?.tabIndex).toBe(-1);
    expect(main?.className).toContain('outline-none');
    expect(main?.className).toContain('overflow-y-auto');
    expect(main?.className).not.toContain('md:overflow-visible');
    expect(main?.parentElement?.className).not.toContain('md:overflow-visible');
    expect(document.documentElement.hasAttribute('data-desktop-shell-scroll')).toBe(true);
  });

  it('keeps <main> as the desktop scroller and preserves scrollTop when inline or standalone Settings opens and closes over /skills', async () => {
    viewport.isDesktop = true;
    const SkillsSurface = () => {
      const location = useLocation();
      const navigate = useNavigate();
      return (
        <div data-testid="skills-surface">
          <button
            type="button"
            onClick={() => navigate('/settings/general', { state: settingsOverlayOpenState(location) })}
          >
            open-settings
          </button>
          <button type="button" onClick={() => navigate(-1)}>
            close-settings
          </button>
        </div>
      );
    };

    const { rerender } = render(
      <ToastProvider>
        <MemoryRouter initialEntries={['/skills']}>
          <Routes>
            <Route element={<AppShell />}>
              <Route path="/skills" element={<SkillsSurface />} />
              <Route path="/settings/general" element={<SkillsSurface />} />
            </Route>
          </Routes>
        </MemoryRouter>
      </ToastProvider>,
    );

    expect(await screen.findByTestId('skills-surface')).toBeTruthy();
    const main = document.getElementById('app-shell-scroll')!;
    Object.defineProperty(main, 'scrollHeight', { configurable: true, value: 2400 });
    Object.defineProperty(main, 'clientHeight', { configurable: true, value: 800 });
    main.scrollTop = 640;
    main.dispatchEvent(new Event('scroll'));

    // Open inline Settings overlay over /skills.
    await userEvent.click(screen.getByRole('button', { name: 'open-settings' }));
    expect(main.className).not.toContain('md:overflow-visible');
    expect(main.className).toContain('md:overflow-y-auto');
    expect(main.parentElement?.className).not.toContain('md:overflow-visible');
    expect(document.documentElement.hasAttribute('data-desktop-shell-scroll')).toBe(true);
    expect(main.querySelector('[data-shell-page-pad="app"]')).toBeTruthy();
    expect(main.scrollTop).toBe(640);

    // Close Settings overlay -> exact scrollTop preserved without losing scroll container.
    await userEvent.click(screen.getByRole('button', { name: 'close-settings' }));
    expect(main.className).toContain('overflow-y-auto');
    expect(main.className).not.toContain('md:overflow-visible');
    expect(main.scrollTop).toBe(640);

    // Verify standalone Settings placement over /skills also keeps <main> scrolling.
    window.localStorage.setItem(SETTINGS_MENU_PLACEMENT_STORAGE_KEY, 'standalone');
    try {
      rerender(
        <ToastProvider>
          <MemoryRouter initialEntries={['/skills']}>
            <Routes>
              <Route element={<AppShell />}>
                <Route path="/skills" element={<SkillsSurface />} />
                <Route path="/settings/general" element={<SkillsSurface />} />
              </Route>
            </Routes>
          </MemoryRouter>
        </ToastProvider>,
      );
      await userEvent.click(screen.getByRole('button', { name: 'open-settings' }));
      expect(main.className).toContain('md:overflow-y-auto');
      expect(main.className).not.toContain('md:overflow-visible');
      expect(main.scrollTop).toBe(640);
    } finally {
      window.localStorage.removeItem(SETTINGS_MENU_PLACEMENT_STORAGE_KEY);
    }
  });

  it('leaves non-inner-scroll routes like /harness with desktop md:overflow-visible', async () => {
    viewport.isDesktop = true;
    render(
      <ToastProvider>
        <MemoryRouter initialEntries={['/harness']}>
          <Routes>
            <Route element={<AppShell />}>
              <Route path="/harness" element={<div data-testid="harness-surface" />} />
            </Route>
          </Routes>
        </MemoryRouter>
      </ToastProvider>,
    );

    expect(await screen.findByTestId('harness-surface')).toBeTruthy();
    const main = document.getElementById('app-shell-scroll');
    expect(main?.tabIndex).toBe(-1);
    expect(main?.hasAttribute('tabindex')).toBe(false);
    expect(main?.className).toContain('md:overflow-visible');
    expect(document.documentElement.hasAttribute('data-desktop-shell-scroll')).toBe(false);
  });
});
