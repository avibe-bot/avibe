import { useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from 'react';
import { MemoryRouter } from 'react-router-dom';
import { useTranslation } from 'react-i18next';

import { ApiProvider } from '@/context/ApiContext';
import { BotRosterProvider } from '@/context/BotRosterProvider';
import { BotsProvider } from '@/context/BotsProvider';
import { notePartnerSessions } from '@/lib/bots';
import { DockContext, type DockValue } from '@/context/DockContext';
import { ShowPageDragContext, type ShowPageDragValue } from '@/context/showPageDrag';
import { AskTurnOffStateOverride, type AskTurnOffState } from '@/lib/useAskTurnOff';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import { StatusContext, type RuntimeStatus } from '@/context/StatusContext';
import { deriveReadinessFromStatus, ServiceReadinessContext } from '@/lib/useServiceReadiness';
import { ThemeContext } from '@/context/ThemeContext';
import { ToastProvider } from '@/context/ToastProvider';
import { useToast } from '@/context/ToastContext';
import { NotificationPreferencesContext } from '@/context/NotificationPreferencesContext';
import { UnsavedChangesContext } from '@/context/unsavedChangesContext';
import { WindowManagerContext, type WindowManagerValue } from '@/context/WindowManagerContext';
import { WorkbenchInboxContext, type InboxState } from '@/context/WorkbenchInboxContext';
import { TodosContext, type TodosContextValue } from '@/components/workbench/todo/TodosContext';
import { TodoStore } from '@/components/workbench/todo/todoStore';
import {
  projectDisplayedFirstLetters,
  projectDisplayedUnread,
  startOrJoinMarkAllHold,
  type HeldMarkAll,
} from '@/lib/inboxMarkAllHold';
import {
  DEFAULT_NOTIFICATION_PREFERENCES,
  badgeTotal as loudUnread,
  unreadByCategory,
  type NotificationPreferences,
} from '@/lib/notificationPreferences';
import { PendingVaultRequestsContext, type PendingVaultRequests } from '@/context/PendingVaultRequestsContext';
import { PendingDeviceRequestsContext, type PendingDeviceRequests } from '@/context/PendingDeviceRequestsContext';
import type { PendingDeviceRequest, VaultRequest } from '@/context/ApiContext';
import { isReviewableVaultRequest } from '@/lib/vaultPendingRequests';
import { WorkbenchProjectsContext, type WorkbenchProjectsTree } from '@/context/WorkbenchProjectsContext';
import { seenChats } from '@/lib/seenChats';
import { ROOT, topicRowFrom, type TopicState } from '@/lib/topicList/state';
import type { TopicGroup, TopicPlace, TopicRowData, TopicUnread } from '@/lib/topicList/types';
import { countTopicUnread } from '@/lib/topicList/unread';
import {
  TopicListContext,
  TopicListSearchContext,
  type TopicListStore,
  type TopicSearchFn,
} from '@/lib/topicList/useTopicList';
import { TopicUnreadContext } from '@/lib/topicList/useTopicUnread';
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

function inboxValue(
  fixtures: WorkbenchFixtures,
  preferences: NotificationPreferences = DEFAULT_NOTIFICATION_PREFERENCES,
  held: HeldMarkAll | null = null,
  markAllRead?: () => void,
): InboxState {
  const baseUnread = fixtures.unreadBySession ?? {};
  const unreadBySession = held ? projectDisplayedUnread(baseUnread, held) : baseUnread;
  const baseSessions = fixtures.inboxSessions ?? [];
  const baseFirstLetters = fixtures.firstLetters ?? [];
  const firstLetters = held ? projectDisplayedFirstLetters(baseFirstLetters, held) : baseFirstLetters;
  const inboxSessions = held
    ? baseSessions.map((session) => {
        const count = unreadBySession[session.session_id] ?? 0;
        return { ...session, unread_count: count, unread: count > 0 };
      })
    : baseSessions;
  const counts = Object.values(unreadBySession);
  const totalUnread = counts.reduce((sum, n) => sum + n, 0) + firstLetters.length;
  const botSessionIds = new Set((fixtures.bots ?? []).map((b) => b.session_id));
  const badgeTotal = loudUnread(unreadByCategory(unreadBySession, botSessionIds), preferences) + firstLetters.length;
  return inert<InboxState>({
    inboxSessions,
    firstLetters,
    unreadBySession,
    categoryBySession: {},
    markedUnread: new Set(),
    unreadLoaded: !fixtures.inboxLoading,
    totalUnread,
    badgeTotal,
    unreadSessions: counts.filter((n) => n > 0).length + firstLetters.length,
    nextCursor: null,
    feedStatus: fixtures.inboxLoading ? 'pending' : fixtures.inboxFailed ? 'failed' : 'loaded',
    loading: fixtures.inboxLoading ?? false,
    loadingMore: false,
    ...(markAllRead ? { markAllRead } : {}),
    activateFeed: () => () => {},
  });
}

/** Provides notification preferences and the Inbox context (including shipped Mark all read + Undo hold
 *  projection via ToastProvider) inside DesignShell so Inbox frames hold no interactive logic. */
function DesignInboxShell({
  fixtures,
  children,
}: {
  fixtures: WorkbenchFixtures;
  children: ReactNode;
}) {
  const { t } = useTranslation();
  const { showToast } = useToast();
  const [prefs, setPrefs] = useState<NotificationPreferences>(() => ({
    ...DEFAULT_NOTIFICATION_PREFERENCES,
    ...fixtures.notificationPreferences,
  }));
  const [held, setHeld] = useState<HeldMarkAll | null>(null);

  const updatePrefs = useCallback(async (patch: Partial<NotificationPreferences>) => {
    setPrefs((prev) => ({ ...prev, ...patch }));
    return true;
  }, []);

  const markAllRead = useCallback(() => {
    const baseSessions = fixtures.inboxSessions ?? [];
    const baseUnread = fixtures.unreadBySession ?? {};
    const baseFirstLetters = fixtures.firstLetters ?? [];
    const previewIds = new Map(baseSessions.map((s) => [s.session_id, s.preview_message_id || undefined]));
    const next = startOrJoinMarkAllHold(
      held,
      (held?.token ?? 0) + 1,
      baseUnread,
      previewIds,
      undefined,
      undefined,
      baseFirstLetters.map((item) => item.letter),
    );
    if (!next) return;
    setHeld(next);
    showToast(
      t('workbench.inbox.allMarkedRead'),
      'success',
      {
        label: t('common.undo'),
        onClick: () => setHeld(null),
      },
      { durationMs: 6000 },
    );
  }, [fixtures.firstLetters, fixtures.inboxSessions, fixtures.unreadBySession, held, showToast, t]);

  const inbox = useMemo(
    () => inboxValue(fixtures, prefs, held, markAllRead),
    [fixtures, held, markAllRead, prefs],
  );
  const notifCtx = useMemo(
    () => ({ preferences: prefs, loaded: true, update: updatePrefs }),
    [prefs, updatePrefs],
  );

  return (
    <NotificationPreferencesContext.Provider value={notifCtx}>
      <WorkbenchInboxContext.Provider value={inbox}>
        {children}
      </WorkbenchInboxContext.Provider>
    </NotificationPreferencesContext.Provider>
  );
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
      sessions: loading.has(projectId) ? null : (fixtures.sessionsByProject?.[projectId] ?? []),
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

function useTopicListFixture(fixtures: WorkbenchFixtures): {
  list: TopicListStore;
  search: TopicSearchFn;
  unread: TopicUnread;
} {
  const spec = fixtures.topicList && typeof fixtures.topicList === 'object' ? fixtures.topicList : null;
  const initialOpen = useMemo(
    () => spec?.open ?? fixtures.expandedProjects ?? [],
    [fixtures.expandedProjects, spec?.open],
  );
  const initialOpenKey = initialOpen.join('\0');
  const [openOverride, setOpenOverride] = useState<{ key: string; set: Set<string> } | null>(null);
  const openSet = useMemo(
    () => (openOverride?.key === initialOpenKey ? openOverride.set : new Set(initialOpen)),
    [initialOpen, initialOpenKey, openOverride],
  );

  const toggle = useCallback(
    (projectId: string) => {
      setOpenOverride((prev) => {
        const base = prev?.key === initialOpenKey ? prev.set : new Set(initialOpen);
        const next = new Set(base);
        if (next.has(projectId)) next.delete(projectId);
        else next.add(projectId);
        return { key: initialOpenKey, set: next };
      });
    },
    [initialOpen, initialOpenKey],
  );

  return useMemo(() => {
    const projects = fixtures.projectsLoading ? null : (fixtures.projects ?? []);
    const rootRows = spec?.root ?? [];
    const rootTotal = Math.max(spec?.rootTotal ?? rootRows.length, rootRows.length);
    const byProject: Record<string, TopicRowData[]> = spec?.byProject
      ?? Object.fromEntries(
        Object.entries(fixtures.sessionsByProject ?? {}).map(([pid, rows]) => [
          pid,
          rows.map((row) => topicRowFrom(row)),
        ]),
      );
    const totalByProject = spec?.totalByProject ?? {};
    const loadingSet = new Set(fixtures.sessionsLoading ?? []);
    const loadingMoreSet = new Set(fixtures.sessionsLoadingMore ?? []);
    const moreSet = new Set([...(fixtures.moreSessions ?? []), ...loadingMoreSet]);
    const shared = new Set(spec?.sharedProjects ?? []);

    const groupOf = (place: TopicPlace): TopicGroup => {
      if (place === null) {
        return {
          rows: rootRows,
          total: rootTotal,
          hasMore: rootTotal > rootRows.length,
          loading: false,
          loadingMore: false,
          error: false,
        };
      }
      const rows = loadingSet.has(place) ? null : (byProject[place] ?? []);
      const total = Math.max(totalByProject[place] ?? rows?.length ?? 0, rows?.length ?? 0);
      return {
        rows,
        total,
        hasMore: total > (rows?.length ?? 0) || moreSet.has(place),
        loading: loadingSet.has(place),
        loadingMore: loadingMoreSet.has(place),
        error: false,
      };
    };

    const groups: TopicState['groups'] = {
      [ROOT]: {
        sessions: rootRows,
        total: rootTotal,
        cursor: rootTotal > rootRows.length ? 'more' : null,
        loading: false,
        loadingMore: false,
        error: false,
      },
    };
    const unreadPlaces: Record<string, TopicPlace> = { ...(spec?.unreadPlaces ?? {}) };
    for (const row of rootRows) unreadPlaces[row.id] = null;
    const projectIds = new Set<string>([
      ...(projects ?? []).map((p) => p.id),
      ...Object.keys(byProject),
    ]);
    for (const projectId of projectIds) {
      const rows = byProject[projectId] ?? [];
      const total = Math.max(totalByProject[projectId] ?? rows.length, rows.length);
      groups[projectId] = {
        sessions: rows,
        total,
        cursor: total > rows.length ? 'more' : null,
        loading: false,
        loadingMore: false,
        error: false,
      };
      for (const row of rows) unreadPlaces[row.id] = projectId;
    }
    const state: TopicState = {
      groups,
      unreadPlaces,
      readUnread: {},
      elsewhere: {},
      arriving: {},
      live: true,
    };

    const allRows: TopicRowData[] = [
      ...rootRows,
      ...Object.values(byProject).flat(),
    ];
    const search: TopicSearchFn = async ({ q = '', limit = 12, exclude } = {}) => {
      const needle = q.trim().toLowerCase();
      return allRows
        .filter((row) => row.id !== exclude)
        .filter((row) => !needle || (row.title ?? '').toLowerCase().includes(needle))
        .sort((a, b) => {
          const pin = Number(b.pinned) - Number(a.pinned);
          if (pin !== 0) return pin;
          if (a.sorted_at !== b.sorted_at) return a.sorted_at < b.sorted_at ? 1 : -1;
          return a.id < b.id ? 1 : a.id > b.id ? -1 : 0;
        })
        .slice(0, limit)
        .map((row) => ({
          id: row.id,
          title: row.title,
          pinned: row.pinned,
          sorted_at: row.sorted_at,
          partner: row.partner,
          agent_backend: row.partner ? null : row.agent_backend,
        }));
    };

    const list: TopicListStore = {
      projects,
      projectsLoaded: !fixtures.projectsLoading,
      projectsError: null,
      group: groupOf,
      isOpen: (projectId) => openSet.has(projectId),
      toggle,
      loadMore: () => undefined,
      reload: () => undefined,
      move: async (_sessionId, to, options) => {
        if (to !== null && shared.has(to) && !options?.confirmShared) return 'ask-shared';
        return 'moved';
      },
      search,
    };
    return { list, search, unread: countTopicUnread(state, fixtures.unreadBySession ?? {}) };
  }, [
    fixtures.moreSessions,
    fixtures.projects,
    fixtures.projectsLoading,
    fixtures.sessionsByProject,
    fixtures.sessionsLoading,
    fixtures.sessionsLoadingMore,
    fixtures.unreadBySession,
    openSet,
    spec,
    toggle,
  ]);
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
  // The rows read this store before they are drawn, as they read the map of an Inbox answer.
  useState(() => {
    seenChats.clear();
    seenChats.read(Object.fromEntries((fixtures.seenChats ?? []).map((id) => [id, '2026-11-01T08:00:00Z'])), Date.now());
  });
  const english = i18n.language.toLowerCase().startsWith('en');
  const initialToasts = useMemo(
    () => fixtures.toasts?.map((each) => ({ message: 'draft' in each ? each.draft[english ? 'en' : 'zh'] : t(each.key, each.values), type: each.type })),
    [english, fixtures, t],
  );
  const pendingVaultRequests = useMemo(() => pendingVaultRequestsValue(fixtures), [fixtures]);
  const pendingDeviceRequests = useMemo(() => pendingDeviceRequestsValue(fixtures), [fixtures]);
  const projects = useMemo(() => projectsValue(fixtures), [fixtures]);
  const { list: topicList, search: topicSearch, unread: topicUnread } = useTopicListFixture(fixtures);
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
      letters: fixtures.letters === true,
      reviseLatest: fixtures.reviseLatest === true,
    }),
    [fixtures],
  );
  const todosValue = useMemo<TodosContextValue>(() => {
    const store = new TodoStore();
    const spec = fixtures.todos;
    const canManage = Boolean(authorization.capabilities.can_manage_instance);
    if (spec) {
      store.seed({
        todos: spec.todos ?? [],
        struckToday: spec.struckToday ?? [],
        todosStatus: spec.todosStatus ?? (canManage ? 'loaded' : 'forbidden'),
        todosLoadedOnce: spec.todosLoadedOnce ?? ((spec.todosStatus ?? 'loaded') === 'loaded'),
        todosRefreshFailed: spec.todosRefreshFailed ?? false,
        keeps: spec.keeps ?? [],
        keepsStatus: spec.keepsStatus ?? 'loaded',
        keepsLoadedOnce: spec.keepsLoadedOnce ?? ((spec.keepsStatus ?? 'loaded') === 'loaded'),
        keepsRefreshFailed: spec.keepsRefreshFailed ?? false,
      });
    } else {
      store.seed({
        todos: [],
        struckToday: [],
        todosStatus: canManage ? 'loaded' : 'forbidden',
        todosLoadedOnce: canManage,
        keeps: [],
        keepsStatus: 'loaded',
        keepsLoadedOnce: true,
      });
    }
    return {
      store,
      canManageTodos: canManage,
      addTodo: (input) => store.addTodo(input),
      strikeTodo: (todo) => store.strikeTodo(todo),
      putBackTodo: (crossed) => store.putBackTodo(crossed),
      setTodoHurry: (todo, hurry) => store.setTodoHurry(todo, hurry),
      answerEnding: (input) => store.answerEnding(input),
      setKeep: (input) => store.setKeep(input),
      unkeepWithUndo: (keep) => {
        if (!keep.session_id) return;
        store.setKeep({
          sessionId: keep.session_id,
          messageId: keep.message_id,
          words: keep.words ? { text: keep.words.text, nth: keep.words.nth } : null,
          kept: false,
        });
      },
      refreshTodos: () => {},
      refreshKeeps: () => {},
    };
  }, [authorization.capabilities.can_manage_instance, fixtures.todos]);
  useEffect(() => () => notePartnerSessions([]), []);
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
                <DesignInboxShell fixtures={fixtures}>
                  <PendingVaultRequestsContext.Provider value={pendingVaultRequests}>
                  <PendingDeviceRequestsContext.Provider value={pendingDeviceRequests}>
                  <WorkbenchProjectsContext.Provider value={projects}>
                  <TopicListContext.Provider value={topicList}>
                  <TopicListSearchContext.Provider value={topicSearch}>
                  <TopicUnreadContext.Provider value={topicUnread}>
                    <DockContext.Provider value={dock}>
                      <ShowPageDragContext.Provider value={showPageDrag}>
                        <BotRosterProvider>
                          <BotsProvider>
                            <TodosContext.Provider value={todosValue}>
                              <StatusContext.Provider value={status}>
                                <ServiceReadinessContext.Provider value={status.readiness}>
                                  <ThemeContext.Provider value={themeValue}>{children}</ThemeContext.Provider>
                                </ServiceReadinessContext.Provider>
                              </StatusContext.Provider>
                            </TodosContext.Provider>
                          </BotsProvider>
                        </BotRosterProvider>
                      </ShowPageDragContext.Provider>
                    </DockContext.Provider>
                  </TopicUnreadContext.Provider>
                  </TopicListSearchContext.Provider>
                  </TopicListContext.Provider>
                  </WorkbenchProjectsContext.Provider>
                  </PendingDeviceRequestsContext.Provider>
                  </PendingVaultRequestsContext.Provider>
                </DesignInboxShell>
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
