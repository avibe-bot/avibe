import { useContext, useLayoutEffect, useMemo, type ReactNode } from 'react';
import { MemoryRouter } from 'react-router-dom';
import { useTranslation } from 'react-i18next';

import { ApiProvider } from '@/context/ApiContext';
import { BotRosterProvider } from '@/context/BotRosterProvider';
import { BotsProvider } from '@/context/BotsProvider';
import { DockContext, type DockValue } from '@/context/DockContext';
import { ShowPageDragContext, type ShowPageDragValue } from '@/context/showPageDrag';
import { AskTurnOffStateOverride, type AskTurnOffState } from '@/lib/useAskTurnOff';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import { StatusContext, type RuntimeStatus } from '@/context/StatusContext';
import { deriveReadinessFromStatus, ServiceReadinessContext } from '@/lib/useServiceReadiness';
import { ThemeContext } from '@/context/ThemeContext';
import { setArchiveRestoreUiEnabledForTests } from '@/components/workbench/sessionArchived';
import { ToastProvider } from '@/context/ToastProvider';
import { UnsavedChangesContext } from '@/context/unsavedChangesContext';
import { WindowManagerContext, type WindowManagerValue } from '@/context/WindowManagerContext';
import { WorkbenchInboxContext, type InboxState } from '@/context/WorkbenchInboxContext';
import { PendingVaultRequestsContext, type PendingVaultRequests } from '@/context/PendingVaultRequestsContext';
import { PendingDeviceRequestsContext, type PendingDeviceRequests } from '@/context/PendingDeviceRequestsContext';
import type { PendingDeviceRequest, VaultRequest } from '@/context/ApiContext';
import { isReviewableVaultRequest } from '@/lib/vaultPendingRequests';
import { WorkbenchProjectsContext, type WorkbenchProjectsTree } from '@/context/WorkbenchProjectsContext';
import { unreadByCategory } from '@/lib/notificationPreferences';
import { MacShowAppActionsContext } from '@/lib/macShowApp';
import { DesktopNotificationActionsContext } from '@/context/DesktopNotificationActionsContext';

import type { DesignTheme, FrameRoute } from '../frame';

import { owner, type WorkbenchFixtures } from './fixtures';
import { FixturesContext } from './fixturesContext';

/** Any member a frame does not set is a no-op: functions resolve to null, nothing throws. */
function inert<T extends object>(known: Partial<T>): T {
  return new Proxy(known, {
    get(target, key) {
      if (key in target) return target[key as keyof typeof target];
      return () => Promise.resolve(null);
    },
  }) as T;
}

function notificationActions(preference: WorkbenchFixtures['desktopNotifications']) {
  if (!preference) return undefined;
  let enabled = preference.enabled;
  return {
    get: async () => enabled,
    set: async (value: boolean) => {
      if (preference.failSave) throw new Error('Design notification preference save rejected');
      enabled = value;
      return enabled;
    },
    authorization: async () => preference.authorization,
  };
}

/** The Bots' Sessions, which the Inbox files under Bots rather than Sessions. */
const botSessionIds = (fixtures: WorkbenchFixtures) => new Set((fixtures.bots ?? []).map((bot) => bot.session_id));

function inboxValue(fixtures: WorkbenchFixtures): InboxState {
  const unreadBySession = fixtures.unreadBySession ?? {};
  const counts = Object.values(unreadBySession);
  const totalUnread = counts.reduce((sum, n) => sum + n, 0);
  return inert<InboxState>({
    inboxSessions: fixtures.inboxSessions ?? [],
    unreadBySession,
    unreadLoaded: !fixtures.inboxLoading,
    totalUnread,
    unreadByCategory: unreadByCategory(unreadBySession, botSessionIds(fixtures)),
    // Every notification switch on, as a new install has them.
    badgeTotal: totalUnread,
    unreadSessions: counts.filter((n) => n > 0).length,
    nextCursor: null,
    feedStatus: fixtures.inboxLoading ? 'pending' : fixtures.inboxFailed ? 'failed' : 'loaded',
    loading: fixtures.inboxLoading ?? false,
    loadingMore: false,
    activateFeed: () => () => {},
  });
}

/** The Vault requests waiting on the reader, as the frame's `/api/vault/requests` lists them: what the
 *  shell's own read would hold, for a sidebar or Inbox page a frame draws outside AppShell. */
function pendingVaultRequestsValue(fixtures: WorkbenchFixtures): PendingVaultRequests {
  const listed = (fixtures.api?.['/api/vault/requests'] as { requests?: VaultRequest[] } | undefined)?.requests ?? [];
  return { requests: listed.filter(isReviewableVaultRequest), refresh: () => {}, forget: () => {} };
}

function pendingDeviceRequestsValue(fixtures: WorkbenchFixtures): PendingDeviceRequests {
  const payload = fixtures.api?.['/api/devices/requests/pending'] as
    | { requests?: PendingDeviceRequest[]; current_device_id?: string | null }
    | undefined;
  const listed = payload?.requests ?? [];
  const currentDeviceId =
    payload?.current_device_id !== undefined
      ? payload.current_device_id
      : fixtures.nativeShell?.deviceOpenRequest
        ? (listed[0]?.device_id ?? null)
        : null;
  return { requests: listed, currentDeviceId, refresh: () => {}, forget: () => {} };
}

function statusValue(fixtures: WorkbenchFixtures) {
  const status: RuntimeStatus = fixtures.status ?? {};
  const readiness = fixtures.readiness ?? deriveReadinessFromStatus(status);
  return {
    status,
    health: true,
    readiness,
    refreshStatus: () => Promise.resolve(status),
    control: () => Promise.resolve(null),
    controlPending: fixtures.statusControlPending ?? null,
  };
}

function projectsValue(fixtures: WorkbenchFixtures): WorkbenchProjectsTree {
  const expanded = new Set(fixtures.expandedProjects ?? []);
  const loading = new Set(fixtures.sessionsLoading ?? []);
  const loadingMore = new Set(fixtures.sessionsLoadingMore ?? []);
  const more = new Set([...(fixtures.moreSessions ?? []), ...loadingMore]);
  return inert<WorkbenchProjectsTree>({
    projects: fixtures.projectsLoading ? null : fixtures.projects ?? [],
    projectsLoaded: !fixtures.projectsLoading,
    projectsError: null,
    activate: () => () => {},
    sessionsOf: (projectId: string) => ({
      sessions: loading.has(projectId) ? null : fixtures.sessionsByProject?.[projectId] ?? [],
      loading: loading.has(projectId),
      loadingMore: loadingMore.has(projectId),
      cursor: more.has(projectId) ? 'more' : null,
      error: false,
    }),
    expanded,
    isExpanded: (projectId: string) => expanded.has(projectId),
    toggleExpanded: () => {},
    loadMore: () => {},
    reloadSessions: () => {},
    creatingSession: () => false,
    isReorderingProjects: false,
    isSavingDefaultAgent: () => false,
  });
}

/** One of the frame's `inboxStates`: the Inbox context this shell builds for the frame, with that
 *  state's rows and counts, for a frame that stacks the Inbox before and after a change. */
export function InboxStateProvider({ state, children }: { state: string; children: ReactNode }) {
  const fixtures = useContext(FixturesContext);
  const value = useMemo(() => {
    const rows = fixtures.inboxStates?.[state];
    return inboxValue(rows ? { ...fixtures, ...rows } : fixtures);
  }, [fixtures, state]);
  return <WorkbenchInboxContext.Provider value={value}>{children}</WorkbenchInboxContext.Provider>;
}

// Nothing is docked or being dragged: the chat header's Show Page control reads these.
const dock = inert<DockValue>({ order: [], pins: [], isPinned: () => false, isDocked: () => false, pinFor: () => null });
const showPageDrag = inert<ShowPageDragValue>({ active: false });

/** The providers the Workbench surfaces read, served from fixtures. The API and Bots providers are the
 *  real ones, reading the frame's API fixtures through the network stub (`apiResponses`); the Bots
 *  provider publishes its roster to the real roster bridge the Inbox sorts by. */
const UNAVAILABLE: AskTurnOffState = { phase: 'unavailable' };

export function DesignShell({
  fixtures = {},
  route = '/',
  theme = 'light',
  children,
}: {
  fixtures?: WorkbenchFixtures;
  route?: FrameRoute;
  /** The frame's theme, for components that read it rather than the CSS (a canvas that paints its own colors). */
  theme?: DesignTheme;
  children: ReactNode;
}) {
  const { t, i18n } = useTranslation();
  useLayoutEffect(() => {
    if (fixtures.archiveRestoreUi === undefined) return;
    setArchiveRestoreUiEnabledForTests(fixtures.archiveRestoreUi);
    return () => setArchiveRestoreUiEnabledForTests(null);
  }, [fixtures.archiveRestoreUi]);
  const inbox = useMemo(() => inboxValue(fixtures), [fixtures]);
  const english = i18n.language.toLowerCase().startsWith('en');
  const initialToasts = useMemo(
    () => fixtures.toasts?.map((each) => ({ message: 'draft' in each ? each.draft[english ? 'en' : 'zh'] : t(each.key, each.values), type: each.type })),
    [english, fixtures, t],
  );
  const pendingVaultRequests = useMemo(() => pendingVaultRequestsValue(fixtures), [fixtures]);
  const pendingDeviceRequests = useMemo(() => pendingDeviceRequestsValue(fixtures), [fixtures]);
  const projects = useMemo(() => projectsValue(fixtures), [fixtures]);
  const status = useMemo(() => statusValue(fixtures), [fixtures]);
  const desktopNotifications = useMemo(() => notificationActions(fixtures.desktopNotifications), [fixtures.desktopNotifications]);
  const themeValue = useMemo(() => ({ mode: theme, resolvedTheme: theme, setMode: () => {}, cycleMode: () => {} }), [theme]);
  const authorization = useMemo(
    () => ({
      remote: false,
      instanceKind: fixtures.instanceKind ?? null,
      instanceRole: fixtures.instanceRole === undefined ? ('owner' as const) : fixtures.instanceRole,
      capabilities: fixtures.capabilities ?? owner,
      readerPrincipal: fixtures.readerPrincipal,
      topicList: fixtures.topicList === true,
      letters: fixtures.letters === true,
    }),
    [fixtures],
  );
  return (
    <MemoryRouter initialEntries={[route]}>
      <FixturesContext.Provider value={fixtures}>
      <MacShowAppActionsContext.Provider value={fixtures.desktopShowEntry ? { supported: true, install: async () => {}, status: async () => false } : undefined}>
      <DesktopNotificationActionsContext.Provider value={desktopNotifications}>
      <ToastProvider initial={initialToasts}>
        <ApiProvider>
          <InstanceAuthorizationContext.Provider value={authorization}>
          <AskTurnOffStateOverride.Provider value={fixtures.askTurnOff ?? UNAVAILABLE}>
            <UnsavedChangesContext.Provider value={{ setRegistration: () => {}, authorizeRouteAction: () => null }}>
              <WindowManagerContext.Provider value={inert<WindowManagerValue>({ windows: [], focusedId: null, gestureActive: false })}>
                <WorkbenchInboxContext.Provider value={inbox}>
                  <PendingVaultRequestsContext.Provider value={pendingVaultRequests}>
                  <PendingDeviceRequestsContext.Provider value={pendingDeviceRequests}>
                  <WorkbenchProjectsContext.Provider value={projects}>
                    <DockContext.Provider value={dock}>
                      <ShowPageDragContext.Provider value={showPageDrag}>
                        <BotRosterProvider>
                          <BotsProvider>
                            <StatusContext.Provider value={status}>
                              <ServiceReadinessContext.Provider value={status.readiness}>
                                <ThemeContext.Provider value={themeValue}>{children}</ThemeContext.Provider>
                              </ServiceReadinessContext.Provider>
                            </StatusContext.Provider>
                          </BotsProvider>
                        </BotRosterProvider>
                      </ShowPageDragContext.Provider>
                    </DockContext.Provider>
                  </WorkbenchProjectsContext.Provider>
                  </PendingDeviceRequestsContext.Provider>
                  </PendingVaultRequestsContext.Provider>
                </WorkbenchInboxContext.Provider>
              </WindowManagerContext.Provider>
            </UnsavedChangesContext.Provider>
          </AskTurnOffStateOverride.Provider>
          </InstanceAuthorizationContext.Provider>
        </ApiProvider>
      </ToastProvider>
      </DesktopNotificationActionsContext.Provider>
      </MacShowAppActionsContext.Provider>
      </FixturesContext.Provider>
    </MemoryRouter>
  );
}
