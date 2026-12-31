/** @vitest-environment jsdom */
import './ChatPage.duplicateKeyGuard';

import React, { Profiler, useEffect } from 'react';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useNavigate } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type {
  InboxSession,
  SessionRuntimeState,
  WorkbenchEventHandlers,
  WorkbenchMessage,
  WorkbenchProject,
  WorkbenchSession,
} from '../../context/ApiContext';
import { BotRosterContext } from '../../context/BotRosterContext';
import { NotificationPreferencesContext } from '../../context/NotificationPreferencesContext';
import { ToastContext } from '../../context/ToastContext';
import { UnsavedChangesContext } from '../../context/unsavedChangesContext';
import { useWorkbenchInbox } from '../../context/WorkbenchInboxContext';
import { WorkbenchInboxProvider } from '../../context/WorkbenchInboxProvider';
import { useWorkbenchProjectsTree, type WorkbenchProjectsTree } from '../../context/WorkbenchProjectsContext';
import { WorkbenchProjectsProvider } from '../../context/WorkbenchProjectsProvider';
import { DEFAULT_NOTIFICATION_PREFERENCES } from '../../lib/notificationPreferences';
import { clearLocalSnapshots, setLocalSnapshotPrincipal } from '../../lib/localSnapshots';

const renderCounts = vi.hoisted(() => ({
  headerBar: 0,
  activityStrip: 0,
  queueStrip: 0,
  pendingSendLine: 0,
}));

const apiEventSubscribers = vi.hoisted(() => new Set<WorkbenchEventHandlers>());

const mocks = vi.hoisted(() => ({
  api: {
    cancelSession: vi.fn(),
    connectWorkbenchEvents: vi.fn(),
    getCachedSessionDraft: vi.fn(),
    getInboxUnread: vi.fn(),
    getSession: vi.fn(),
    getSessionActivity: vi.fn(),
    getSessionActivityGroup: vi.fn(),
    getSessionBootstrap: vi.fn(),
    getTurnState: vi.fn(),
    getWorkbenchPrefs: vi.fn(),
    readTopicList: vi.fn(),
    readTopicPage: vi.fn(),
    listInbox: vi.fn(),
    listSessionMessages: vi.fn(),
    listSessionQueue: vi.fn(),
    listSessions: vi.fn(),
    markSessionRead: vi.fn(),
    markSessionUnread: vi.fn(),
    mutateConfig: vi.fn(),
    onSessionArchived: vi.fn(),
    probeShowPageAccess: vi.fn(),
    sendQueuedNow: vi.fn(),
    setSessionVisibility: vi.fn(),
    waitForAgentActivityConfigMutations: vi.fn(),
  },
}));

function instrumentMemoComponent<P extends object>(
  id: string,
  component: React.ComponentType<P>,
  onCommit: () => void,
): React.ComponentType<P> {
  const maybeMemo = component as unknown as {
    $$typeof?: symbol;
    type?: React.ComponentType<P>;
    compare?: ((prev: Readonly<P>, next: Readonly<P>) => boolean) | null;
  };
  if (maybeMemo && maybeMemo.$$typeof === Symbol.for('react.memo') && typeof maybeMemo.type === 'function') {
    const Inner = maybeMemo.type;
    const Tracked = (props: P) =>
      React.createElement(
        Profiler,
        { id, onRender: onCommit },
        React.createElement(Inner, props),
      );
    return React.memo(Tracked, maybeMemo.compare ?? undefined);
  }
  return (props: P) =>
    React.createElement(
      Profiler,
      { id, onRender: onCommit },
      React.createElement(component, props),
    );
}

vi.mock('./ChatHeaderAndCompose', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./ChatHeaderAndCompose')>();
  return {
    ...actual,
    ChatHeaderBar: instrumentMemoComponent('ChatHeaderBar', actual.ChatHeaderBar, () => {
      renderCounts.headerBar += 1;
    }),
  };
});

vi.mock('./ChatQueueAndActivity', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./ChatQueueAndActivity')>();
  return {
    ...actual,
    ActivityStrip: instrumentMemoComponent('ActivityStrip', actual.ActivityStrip, () => {
      renderCounts.activityStrip += 1;
    }),
    QueueStrip: instrumentMemoComponent('QueueStrip', actual.QueueStrip, () => {
      renderCounts.queueStrip += 1;
    }),
    PendingSendLine: instrumentMemoComponent('PendingSendLine', actual.PendingSendLine, () => {
      renderCounts.pendingSendLine += 1;
    }),
  };
});

vi.mock('react-i18next', () => {
  const stableT = (key: string) => key;
  const stableTranslation = { t: stableT };
  return {
    useTranslation: () => stableTranslation,
  };
});

vi.mock('../../context/ApiContext', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../context/ApiContext')>();
  return {
    ...actual,
    useApi: () => mocks.api,
  };
});

vi.mock('../../context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => ({
    instanceKind: 'personal',
    readerPrincipal: 'local',
    provisional: false,
    capabilities: {
      is_instance_owner: true,
      can_chat: true,
      can_manage_instance: false,
      can_use_show_pages: false,
      can_use_system: false,
      can_use_vault_secrets: false,
    },
  }),
}));

vi.mock('../../context/BotsContext', () => {
  const stableDisplayName = (b: { display_name?: string; handle: string }) => b.display_name || b.handle;
  const stableBotForSession = () => undefined;
  const stableOpenProfile = vi.fn();
  const stableSetHideDetails = vi.fn();
  const stableBotsState = {
    bots: [],
    listed: true,
    canManage: false,
    displayName: stableDisplayName,
    botForSession: stableBotForSession,
    openProfile: stableOpenProfile,
    setHideDetails: stableSetHideDetails,
  };
  return {
    useBots: () => stableBotsState,
  };
});

vi.mock('../../context/ComposerBridgeContext', () => ({
  useComposerInsertTarget: () => null,
  useRegisterComposerTarget: vi.fn(),
}));

vi.mock('../../context/WindowManagerContext', () => {
  const stableWindowManager = { focusedId: null, focusCanvas: vi.fn() };
  return {
    useWindowManager: () => stableWindowManager,
  };
});

vi.mock('../../context/DesktopWindowChromeContext', () => ({
  useDesktopWindowChrome: () => null,
}));

vi.mock('../../apps/useAppLaunch', () => {
  const stableLaunch = vi.fn();
  return { useAppLaunch: () => stableLaunch };
});

vi.mock('../../lib/useIsDesktop', () => ({
  isDesktopViewport: () => true,
  useIsDesktop: () => true,
}));

vi.mock('../../lib/useIosKeyboardInset', () => ({
  useIosKeyboardInset: vi.fn(),
}));

vi.mock('../../lib/useFileDrop', () => {
  const stableDrop = { dragging: false, handlers: {} };
  return {
    useFileDrop: () => stableDrop,
  };
});

vi.mock('../../lib/usePendingVaultRequests', () => {
  const stableRequests = { requests: [], refresh: vi.fn() };
  return {
    usePendingVaultRequests: () => stableRequests,
  };
});

vi.mock('../../lib/faviconBadge', () => ({ syncFaviconBadge: () => {} }));
vi.mock('../../lib/projectExpansionSnapshot', () => ({
  readExpandedProjects: () => Promise.resolve([]),
  rememberExpandedProjects: () => Promise.resolve(),
}));

vi.mock('./Composer', () => ({
  Composer: () => null,
}));

import { ChatPage } from './ChatPage';

const idleTurnState: SessionRuntimeState = {
  in_flight: false,
  foreground: 'idle',
  native_turn_started: false,
  pending_input_count: 0,
  background_activities: [],
  pending_activity_output_count: 0,
  connection: 'connected',
};

const makeProject = (id: string): WorkbenchProject => ({
  id,
  folder_path: `/tmp/${id}`,
  display_name: `Project ${id}`,
  description: null,
  scope_id: `scope_${id}`,
  created_at: '2026-12-11T00:00:00Z',
  updated_at: '2026-12-11T00:00:00Z',
  archived_at: null,
  last_active_at: '2026-12-11T00:00:00Z',
  capabilities: { can_chat: true },
});

const makeSession = (id: string, overrides: Partial<WorkbenchSession> = {}): WorkbenchSession => ({
  id,
  scope_id: 'scope_proj-1',
  project_id: 'proj-1',
  title: `Session ${id}`,
  status: 'active',
  agent_id: 'agent-1',
  agent_name: 'vibey',
  agent_display_name: 'Vibey',
  agent_backend: 'vibey',
  agent_variant: 'vibey',
  model: null,
  reasoning_effort: null,
  speed: null,
  workdir: '/tmp/work',
  native_session_id: 'native-1',
  agent_status: 'idle',
  pinned: false,
  metadata: {},
  created_at: '2026-12-11T00:00:00Z',
  updated_at: '2026-12-11T00:00:00Z',
  ...overrides,
});

const makeMessage = (sessionId: string, id: string, text: string, seq: number): WorkbenchMessage => ({
  id,
  scope_id: 'scope_proj-1',
  session_id: sessionId,
  platform: 'avibe',
  author: seq % 2 === 0 ? 'user' : 'agent',
  type: seq % 2 === 0 ? 'user' : 'result',
  source: seq % 2 === 0 ? 'user' : 'agent',
  author_id: null,
  author_name: seq % 2 === 0 ? null : 'Vibey',
  native_message_id: null,
  parent_native_message_id: null,
  text,
  content: {},
  metadata: {},
  created_at: new Date(Date.parse('2026-12-11T00:00:00Z') + seq * 1000).toISOString(),
  updated_at: new Date(Date.parse('2026-12-11T00:00:00Z') + seq * 1000).toISOString(),
  delivered_at: new Date(Date.parse('2026-12-11T00:00:00Z') + seq * 1000).toISOString(),
  read_at: null,
});

const makeInboxRow = (sessionId: string, previewText: string, unreadCount: number): InboxSession => ({
  session_id: sessionId,
  scope_id: 'scope_proj-1',
  project_id: 'proj-1',
  project_name: 'Project proj-1',
  platform: 'avibe',
  title: `Inbox ${sessionId}`,
  agent_status: 'idle',
  unread_count: unreadCount,
  last_activity_at: '2026-12-11T00:05:00Z',
  last_message_author: 'agent',
  preview_text: previewText,
  preview_at: '2026-12-11T00:05:00Z',
});

const settle = async () => {
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
    await Promise.resolve();
  });
};

describe('ChatPage cross-session & streaming re-render isolation', () => {
  const toastValue = { showToast: vi.fn() };
  const unsavedChangesValue = { setRegistration: () => {}, authorizeRouteAction: () => null };
  const notifPrefsValue = {
    preferences: DEFAULT_NOTIFICATION_PREFERENCES,
    loaded: true,
    setPreference: async () => true,
  };
  const botRosterValue = { roster: { sessionIds: new Set<string>(), known: true }, publish: () => {} };

  beforeEach(() => {
    renderCounts.headerBar = 0;
    renderCounts.activityStrip = 0;
    renderCounts.queueStrip = 0;
    renderCounts.pendingSendLine = 0;
    apiEventSubscribers.clear();
    setLocalSnapshotPrincipal('local');

    for (const name of ['ResizeObserver', 'IntersectionObserver']) {
      vi.stubGlobal(
        name,
        class {
          observe() {}
          unobserve() {}
          disconnect() {}
        },
      );
    }
    vi.stubGlobal('CSS', { escape: (value: string) => value });
    vi.spyOn(document, 'hasFocus').mockReturnValue(true);
    Element.prototype.scrollIntoView = vi.fn();
    vi.clearAllMocks();

    mocks.api.connectWorkbenchEvents.mockImplementation((handlers: WorkbenchEventHandlers) => {
      apiEventSubscribers.add(handlers);
      return () => {
        apiEventSubscribers.delete(handlers);
      };
    });
    mocks.api.cancelSession.mockResolvedValue({ ok: true });
    mocks.api.getCachedSessionDraft.mockReturnValue(null);
    mocks.api.getInboxUnread.mockResolvedValue({ unread_by_session: { ses_other: 1 } });
    mocks.api.getSession.mockImplementation((id: string) => Promise.resolve(makeSession(id)));
    mocks.api.getSessionActivity.mockResolvedValue({ groups: [] });
    mocks.api.getSessionActivityGroup.mockResolvedValue({});
    mocks.api.getTurnState.mockResolvedValue(idleTurnState);
    mocks.api.getWorkbenchPrefs.mockResolvedValue({ background_work_banner_enabled: true });
    const topicRows = [
      makeSession('ses_active'),
      makeSession('ses_other'),
      makeSession('ses_seeded', { title: 'Seeded from tree', agent_status: 'running' }),
    ].map((row) => ({
      ...row,
      partner: null,
      sentence: null,
      sorted_at: row.last_active_at ?? row.created_at,
      unread: 0,
      capabilities: { can_chat: true, can_move: true, can_edit: true },
    }));
    mocks.api.readTopicList.mockResolvedValue({
      projects: [makeProject('proj-1')],
      root: { rows: [], total: 0, next: null, unread: 0 },
      open: {
        'proj-1': {
          rows: topicRows,
          total: topicRows.length,
          next: null,
          unread: 0,
        },
      },
      unread_projects: {},
    });
    mocks.api.readTopicPage.mockResolvedValue({
      rows: topicRows,
      total: topicRows.length,
      next: null,
      unread: 0,
    });
    mocks.api.listInbox.mockResolvedValue({
      sessions: [
        makeInboxRow('ses_other', 'other initial preview', 1),
        makeInboxRow('ses_seeded', 'Latest live preview from inbox', 0),
      ],
      next_cursor: null,
      unread_by_session: { ses_other: 1 },
    });
    mocks.api.listSessionMessages.mockResolvedValue({ messages: [], next_before_id: null, next_after_id: null });
    mocks.api.listSessionQueue.mockResolvedValue({ queued: [] });
    mocks.api.listSessions.mockResolvedValue({
      sessions: [
        makeSession('ses_active'),
        makeSession('ses_other'),
        makeSession('ses_seeded', { title: 'Seeded from tree', agent_status: 'running' }),
      ],
      next_before_id: null,
    });
    mocks.api.markSessionRead.mockResolvedValue({ ok: true });
    mocks.api.mutateConfig.mockResolvedValue({ ui: {} });
    mocks.api.onSessionArchived.mockReturnValue(() => {});
    mocks.api.probeShowPageAccess.mockResolvedValue({ status: 'denied', access: null });
    mocks.api.sendQueuedNow.mockResolvedValue({ ok: true, status: 'accepted' });
    mocks.api.waitForAgentActivityConfigMutations.mockResolvedValue(undefined);
  });

  afterEach(async () => {
    cleanup();
    await clearLocalSnapshots();
    setLocalSnapshotPrincipal(null);
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('triggers 0 ChatPage commits on unrelated inbox/projects churn, still marks active session read, seeds via paintKnown, and triggers 0 header/activity/queue re-renders during streaming', async () => {
    let resolveSeededBootstrap!: (val: unknown) => void;
    const seededBootstrap = new Promise((resolve) => {
      resolveSeededBootstrap = resolve;
    });

    mocks.api.getSessionBootstrap.mockImplementation((id: string) => {
      if (id === 'ses_seeded') return seededBootstrap;
      return Promise.resolve({
        session: makeSession(id),
        capabilities: { can_chat: true },
        agents: [],
        default_agent_name: null,
        config: { ui: {} },
        messages: [makeMessage(id, 'm0', 'Initial prompt', 0)],
        next_before_id: null,
        turn_state: idleTurnState,
        queued: [],
        draft: { text: '' },
      });
    });

    let chatPageCommits = 0;
    let treeHandle: WorkbenchProjectsTree | null = null;

    // Simulates the always-mounted desktop sidebar keeping both the inbox feed
    // and projects tree active alongside ChatPage.
    const SidebarProvidersActivator = () => {
      useWorkbenchInbox();
      const tree = useWorkbenchProjectsTree();
      useEffect(() => {
        treeHandle = tree;
      }, [tree]);
      return null;
    };

    const NavToSeeded = () => {
      const navigate = useNavigate();
      return (
        <button type="button" onClick={() => navigate('/chat/ses_seeded')}>
          open seeded
        </button>
      );
    };

    render(
      <UnsavedChangesContext.Provider value={unsavedChangesValue}>
        <ToastContext.Provider value={toastValue}>
          <NotificationPreferencesContext.Provider value={notifPrefsValue}>
            <BotRosterContext.Provider value={botRosterValue}>
              <WorkbenchInboxProvider>
                <WorkbenchProjectsProvider>
                  <SidebarProvidersActivator />
                  <MemoryRouter initialEntries={['/chat/ses_active']}>
                    <Routes>
                      <Route
                        path="/chat/:sessionId"
                        element={
                          <>
                            <NavToSeeded />
                            <Profiler
                              id="ChatPage"
                              onRender={() => {
                                chatPageCommits += 1;
                              }}
                            >
                              <ChatPage />
                            </Profiler>
                          </>
                        }
                      />
                    </Routes>
                  </MemoryRouter>
                </WorkbenchProjectsProvider>
              </WorkbenchInboxProvider>
            </BotRosterContext.Provider>
          </NotificationPreferencesContext.Provider>
        </ToastContext.Provider>
      </UnsavedChangesContext.Provider>,
    );

    await waitFor(() => expect(screen.getByText('Initial prompt')).toBeTruthy());
    await settle();

    // Ensure the projects tree & inbox feed have finished bootstrapping too.
    expect(treeHandle?.projectsLoaded).toBe(true);

    const commitsAfterHydration = chatPageCommits;
    const headerAfterHydration = renderCounts.headerBar;
    const activityAfterHydration = renderCounts.activityStrip;
    const queueAfterHydration = renderCounts.queueStrip;
    const pendingSendAfterHydration = renderCounts.pendingSendLine;
    expect(headerAfterHydration).toBeGreaterThan(0);
    expect(activityAfterHydration).toBeGreaterThan(0);
    expect(queueAfterHydration).toBeGreaterThan(0);
    expect(pendingSendAfterHydration).toBeGreaterThan(0);

    // 1. Unrelated inbox.session.updated SSE churn (unread + preview on ses_other & ses_other_2):
    //    MUST trigger ZERO ChatPage commits!
    act(() => {
      for (const h of apiEventSubscribers) {
        h.onInboxSessionUpdated?.(makeInboxRow('ses_other', 'new message 1', 2));
        h.onInboxSessionUpdated?.(makeInboxRow('ses_other', 'new message 2', 3));
        h.onInboxSessionUpdated?.(makeInboxRow('ses_other_2', 'another session reply', 4));
      }
    });
    await settle();
    expect(chatPageCommits).toBe(commitsAfterHydration);

    // 2. Unrelated WorkbenchProjectsProvider churn (project expand, ses_other running/idle flips,
    //    unrelated title update): MUST trigger ZERO ChatPage commits!
    act(() => {
      treeHandle?.toggleExpanded('proj-1');
    });
    act(() => {
      for (const h of apiEventSubscribers) {
        h.onSessionStatus?.({ session_id: 'ses_other', agent_status: 'running' });
        h.onSessionStatus?.({ session_id: 'ses_other', agent_status: 'idle' });
        h.onSessionActivity?.({
          session_id: 'ses_other',
          scope_id: 'scope_proj-1',
          event: 'updated',
          title: 'Other renamed',
        });
      }
    });
    await settle();
    expect(chatPageCommits).toBe(commitsAfterHydration);

    // 3. Streaming message.new & message.updated chunks on ses_active:
    //    ChatPage DOES commit for the transcript, while ChatHeaderBar, ActivityStrip,
    //    QueueStrip, and PendingSendLine MUST do ZERO re-renders!
    const commitsBeforeStreaming = chatPageCommits;
    for (let i = 1; i <= 5; i += 1) {
      act(() => {
        for (const h of apiEventSubscribers) {
          h.onMessageNew?.(makeMessage('ses_active', `m-stream-${i}`, `Streamed chunk ${i}`, i));
        }
      });
    }
    act(() => {
      for (const h of apiEventSubscribers) {
        h.onMessageUpdated?.(makeMessage('ses_active', 'm-stream-5', 'Streamed chunk 5 final', 5));
      }
    });
    await settle();
    expect(screen.getByText('Streamed chunk 5 final')).toBeTruthy();
    expect(chatPageCommits).toBeGreaterThan(commitsBeforeStreaming);
    expect(renderCounts.headerBar).toBe(headerAfterHydration);
    expect(renderCounts.activityStrip).toBe(activityAfterHydration);
    expect(renderCounts.queueStrip).toBe(queueAfterHydration);
    expect(renderCounts.pendingSendLine).toBe(pendingSendAfterHydration);

    // 4. Unread increment on ses_active itself MUST still trigger markSessionRead('ses_active')!
    mocks.api.markSessionRead.mockClear();
    act(() => {
      for (const h of apiEventSubscribers) {
        h.onInboxSessionUpdated?.(makeInboxRow('ses_active', 'active reply arrived', 1));
      }
    });
    await waitFor(() => {
      expect(mocks.api.markSessionRead).toHaveBeenCalledWith('ses_active', undefined, { handleError: false });
    });

    // 5. Navigating to ses_seeded (known in WorkbenchProjectsProvider + inboxSessions) while
    //    its bootstrap is still pending MUST still paint the live list seed via paintKnown!
    fireEvent.click(screen.getByRole('button', { name: 'open seeded' }));
    await waitFor(() => {
      expect(screen.getByText('Seeded from tree')).toBeTruthy();
      expect(screen.getByText('Latest live preview from inbox')).toBeTruthy();
    });

    // Cleanly settle the deferred bootstrap before unmount.
    await act(async () => {
      resolveSeededBootstrap({
        session: makeSession('ses_seeded', { title: 'Seeded from tree' }),
        capabilities: { can_chat: true },
        agents: [],
        default_agent_name: null,
        config: { ui: {} },
        messages: [makeMessage('ses_seeded', 'm-seeded-live', 'Authoritative live row', 0)],
        next_before_id: null,
        turn_state: idleTurnState,
        queued: [],
        draft: { text: '' },
      });
    });
    await waitFor(() => expect(screen.getByText('Authoritative live row')).toBeTruthy());
  });

  it('Trap 2: leaves an already-open chat alone when marked unread until a new message arrives or the reader leaves and returns', async () => {
    mocks.api.markSessionRead.mockResolvedValue({ updated: 1, unread_counts: {}, unread_by_session: {}, marked_unread: [] });
    mocks.api.getSessionBootstrap.mockImplementation((id: string) =>
      Promise.resolve({
        session: makeSession(id),
        capabilities: { can_chat: true },
        agents: [],
        default_agent_name: null,
        config: { ui: {} },
        messages: [makeMessage(id, 'm0', 'Initial prompt', 0)],
        next_before_id: null,
        turn_state: idleTurnState,
        queued: [],
        draft: { text: '' },
      }),
    );

    const NavButtons = () => {
      const navigate = useNavigate();
      return (
        <>
          <button type="button" onClick={() => navigate('/chat/ses_active')}>open active</button>
          <button type="button" onClick={() => navigate('/inbox')}>open inbox</button>
        </>
      );
    };

    const hasFocusSpy = vi.spyOn(document, 'hasFocus').mockReturnValue(true);

    render(
      <UnsavedChangesContext.Provider value={unsavedChangesValue}>
        <ToastContext.Provider value={toastValue}>
          <NotificationPreferencesContext.Provider value={notifPrefsValue}>
            <BotRosterContext.Provider value={botRosterValue}>
              <WorkbenchInboxProvider>
                <WorkbenchProjectsProvider>
                  <MemoryRouter initialEntries={['/chat/ses_active']}>
                    <NavButtons />
                    <Routes>
                      <Route path="/chat/:sessionId" element={<ChatPage />} />
                      <Route path="/inbox" element={<div data-testid="inbox-route">Inbox</div>} />
                    </Routes>
                  </MemoryRouter>
                </WorkbenchProjectsProvider>
              </WorkbenchInboxProvider>
            </BotRosterContext.Provider>
          </NotificationPreferencesContext.Provider>
        </ToastContext.Provider>
      </UnsavedChangesContext.Provider>,
    );

    await waitFor(() => expect(screen.getByText('Initial prompt')).toBeTruthy());
    await settle();
    mocks.api.markSessionRead.mockClear();

    // 1. Marked while open -> blur -> focus: STILL marked, NO markSessionRead sent!
    act(() => {
      for (const h of apiEventSubscribers) {
        h.onInboxUnreadChanged?.({
          session_id: 'ses_active',
          unread_counts: {},
          unread_by_session: { ses_active: 1 },
          marked_unread: ['ses_active'],
        });
      }
    });
    await settle();
    expect(mocks.api.markSessionRead).not.toHaveBeenCalled();

    hasFocusSpy.mockReturnValue(false);
    act(() => {
      window.dispatchEvent(new Event('blur'));
    });
    await settle();
    hasFocusSpy.mockReturnValue(true);
    act(() => {
      window.dispatchEvent(new Event('focus'));
    });
    await settle();
    expect(mocks.api.markSessionRead).not.toHaveBeenCalled();

    // 2. Blur again -> a new agent reply arrives during the blur -> focus: reads and clears the mark!
    hasFocusSpy.mockReturnValue(false);
    act(() => {
      window.dispatchEvent(new Event('blur'));
    });
    await settle();
    act(() => {
      for (const h of apiEventSubscribers) {
        h.onMessageNew?.(makeMessage('ses_active', 'm-reply-blur', 'Reply while blurred', 1));
      }
    });
    await settle();
    expect(mocks.api.markSessionRead).not.toHaveBeenCalled();

    hasFocusSpy.mockReturnValue(true);
    act(() => {
      window.dispatchEvent(new Event('focus'));
    });
    await waitFor(() => {
      expect(mocks.api.markSessionRead).toHaveBeenCalledWith('ses_active', undefined, { handleError: false });
    });

    // Clear the mark on server, then mark unread again while open -> held again.
    mocks.api.markSessionRead.mockClear();
    act(() => {
      for (const h of apiEventSubscribers) {
        h.onInboxUnreadChanged?.({
          session_id: 'ses_active',
          unread_counts: {},
          unread_by_session: {},
          marked_unread: [],
        });
      }
    });
    await settle();
    act(() => {
      for (const h of apiEventSubscribers) {
        h.onInboxUnreadChanged?.({
          session_id: 'ses_active',
          unread_counts: {},
          unread_by_session: { ses_active: 1 },
          marked_unread: ['ses_active'],
        });
      }
    });
    await settle();
    expect(mocks.api.markSessionRead).not.toHaveBeenCalled();

    // 3. Clicking the already-open chat again (explicit same-chat reopen via navigate) clears the mark!
    fireEvent.click(screen.getByRole('button', { name: 'open active' }));
    await waitFor(() => {
      expect(mocks.api.markSessionRead).toHaveBeenCalledWith('ses_active', undefined, { handleError: false });
    });

    // Mark unread again, leave to Inbox, and open ses_active again -> also clears the mark!
    mocks.api.markSessionRead.mockClear();
    act(() => {
      for (const h of apiEventSubscribers) {
        h.onInboxUnreadChanged?.({
          session_id: 'ses_active',
          unread_counts: {},
          unread_by_session: {},
          marked_unread: [],
        });
      }
    });
    await settle();
    act(() => {
      for (const h of apiEventSubscribers) {
        h.onInboxUnreadChanged?.({
          session_id: 'ses_active',
          unread_counts: {},
          unread_by_session: { ses_active: 1 },
          marked_unread: ['ses_active'],
        });
      }
    });
    await settle();
    expect(mocks.api.markSessionRead).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: 'open inbox' }));
    await waitFor(() => expect(screen.getByTestId('inbox-route')).toBeTruthy());
    fireEvent.click(screen.getByRole('button', { name: 'open active' }));
    await waitFor(() => {
      expect(mocks.api.markSessionRead).toHaveBeenCalledWith('ses_active', undefined, { handleError: false });
    });
  });

  it('Trap 2 (opened blurred): a marked-unread chat opened for the first time while unfocused clears on focus', async () => {
    const hasFocusSpy = vi.spyOn(document, 'hasFocus').mockReturnValue(false);
    mocks.api.listInbox.mockResolvedValue({
      sessions: [makeInboxRow('ses_first_blur', 'Marked before open', 1)],
      next_cursor: null,
      unread_by_session: { ses_first_blur: 1 },
      marked_unread: ['ses_first_blur'],
    });
    mocks.api.getSessionBootstrap.mockImplementation((id: string) =>
      Promise.resolve({
        session: makeSession(id),
        capabilities: { can_chat: true },
        agents: [],
        default_agent_name: null,
        config: { ui: {} },
        messages: [makeMessage(id, 'm0', 'Marked before open', 0)],
        next_before_id: null,
        turn_state: idleTurnState,
        queued: [],
        draft: { text: '' },
      }),
    );

    render(
      <UnsavedChangesContext.Provider value={unsavedChangesValue}>
        <ToastContext.Provider value={toastValue}>
          <NotificationPreferencesContext.Provider value={notifPrefsValue}>
            <BotRosterContext.Provider value={botRosterValue}>
              <WorkbenchInboxProvider>
                <WorkbenchProjectsProvider>
                  <MemoryRouter initialEntries={['/chat/ses_first_blur']}>
                    <Routes>
                      <Route path="/chat/:sessionId" element={<ChatPage />} />
                    </Routes>
                  </MemoryRouter>
                </WorkbenchProjectsProvider>
              </WorkbenchInboxProvider>
            </BotRosterContext.Provider>
          </NotificationPreferencesContext.Provider>
        </ToastContext.Provider>
      </UnsavedChangesContext.Provider>,
    );

    await waitFor(() => expect(screen.getByText('Marked before open')).toBeTruthy());
    await settle();
    expect(mocks.api.markSessionRead).not.toHaveBeenCalled();

    // Window gains focus for the first time -> opens anew -> clears the mark!
    hasFocusSpy.mockReturnValue(true);
    act(() => {
      window.dispatchEvent(new Event('focus'));
    });
    await waitFor(() => {
      expect(mocks.api.markSessionRead).toHaveBeenCalledWith('ses_first_blur', undefined, { handleError: false });
    });
  });

  it('Trap 2 (hydration): clears a pre-existing mark when a marked-unread chat opens directly before initial unread hydration finishes', async () => {
    let resolveInitialInbox!: (val: unknown) => void;
    mocks.api.listInbox.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveInitialInbox = resolve;
        }),
    );
    mocks.api.getSessionBootstrap.mockImplementation((id: string) =>
      Promise.resolve({
        session: makeSession(id),
        capabilities: { can_chat: true },
        agents: [],
        default_agent_name: null,
        config: { ui: {} },
        messages: [makeMessage(id, 'm0', 'Direct open prompt', 0)],
        next_before_id: null,
        turn_state: idleTurnState,
        queued: [],
        draft: { text: '' },
      }),
    );

    render(
      <UnsavedChangesContext.Provider value={unsavedChangesValue}>
        <ToastContext.Provider value={toastValue}>
          <NotificationPreferencesContext.Provider value={notifPrefsValue}>
            <BotRosterContext.Provider value={botRosterValue}>
              <WorkbenchInboxProvider>
                <WorkbenchProjectsProvider>
                  <MemoryRouter initialEntries={['/chat/ses_marked_direct']}>
                    <Routes>
                      <Route path="/chat/:sessionId" element={<ChatPage />} />
                    </Routes>
                  </MemoryRouter>
                </WorkbenchProjectsProvider>
              </WorkbenchInboxProvider>
            </BotRosterContext.Provider>
          </NotificationPreferencesContext.Provider>
        </ToastContext.Provider>
      </UnsavedChangesContext.Provider>,
    );

    // Transcript finishes hydrating BEFORE the initial unread map arrives.
    await waitFor(() => expect(screen.getByText('Direct open prompt')).toBeTruthy());
    await settle();
    expect(mocks.api.markSessionRead).not.toHaveBeenCalled();

    // Initial unread snapshot arrives with ses_marked_direct already marked -> clears it!
    await act(async () => {
      resolveInitialInbox({
        sessions: [makeInboxRow('ses_marked_direct', 'Direct open prompt', 1)],
        next_cursor: null,
        unread_by_session: { ses_marked_direct: 1 },
        marked_unread: ['ses_marked_direct'],
      });
    });
    await waitFor(() => {
      expect(mocks.api.markSessionRead).toHaveBeenCalledWith('ses_marked_direct', undefined, { handleError: false });
    });
  });

  it('retries a previously refused markSessionRead when the reader explicitly reopens the chat, even if an earlier refusal lands late', async () => {
    let resolveFirstRead!: (value: unknown) => void;
    mocks.api.markSessionRead
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveFirstRead = resolve;
          }),
      )
      .mockResolvedValue({ updated: 1, unread_counts: {}, unread_by_session: {}, marked_unread: [] });

    mocks.api.listInbox.mockResolvedValue({
      sessions: [makeInboxRow('ses_refused', 'Initial prompt', 1)],
      next_cursor: null,
      unread_by_session: { ses_refused: 1 },
      marked_unread: [],
    });
    mocks.api.getSessionBootstrap.mockImplementation((id: string) =>
      Promise.resolve({
        session: makeSession(id),
        capabilities: { can_chat: true },
        agents: [],
        default_agent_name: null,
        config: { ui: {} },
        messages: [makeMessage(id, 'm0', 'Initial prompt', 0)],
        next_before_id: null,
        turn_state: idleTurnState,
        queued: [],
        draft: { text: '' },
      }),
    );

    const ReopenButton = () => {
      const navigate = useNavigate();
      return (
        <button type="button" onClick={() => navigate('/chat/ses_refused')}>
          reopen refused
        </button>
      );
    };

    render(
      <UnsavedChangesContext.Provider value={unsavedChangesValue}>
        <ToastContext.Provider value={toastValue}>
          <NotificationPreferencesContext.Provider value={notifPrefsValue}>
            <BotRosterContext.Provider value={botRosterValue}>
              <WorkbenchInboxProvider>
                <WorkbenchProjectsProvider>
                  <MemoryRouter initialEntries={['/chat/ses_refused']}>
                    <ReopenButton />
                    <Routes>
                      <Route path="/chat/:sessionId" element={<ChatPage />} />
                    </Routes>
                  </MemoryRouter>
                </WorkbenchProjectsProvider>
              </WorkbenchInboxProvider>
            </BotRosterContext.Provider>
          </NotificationPreferencesContext.Provider>
        </ToastContext.Provider>
      </UnsavedChangesContext.Provider>,
    );

    await waitFor(() => expect(mocks.api.markSessionRead).toHaveBeenCalledTimes(1));

    // Resolve first read as refused (`applied = false`, no `updated`/`unread_by_session`).
    await act(async () => {
      resolveFirstRead({ error: 'unavailable' });
    });
    await settle();
    // Stays refused while sitting still on the same visit (no retry loop).
    expect(mocks.api.markSessionRead).toHaveBeenCalledTimes(1);

    // Explicitly clicking the same chat again (`location.key` changes) clears refusedReadRef and retries!
    fireEvent.click(screen.getByRole('button', { name: 'reopen refused' }));
    await waitFor(() => expect(mocks.api.markSessionRead).toHaveBeenCalledTimes(2));

    // Also prove a late refusal from a prior attempt that resolves AFTER an empty-map reset +
    // new unread mark cannot poison the next explicit reopen.
    let resolveLateRefusal!: (value: unknown) => void;
    mocks.api.markSessionRead
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveLateRefusal = resolve;
          }),
      )
      .mockResolvedValue({ updated: 1, unread_counts: {}, unread_by_session: {}, marked_unread: [] });

    act(() => {
      for (const h of apiEventSubscribers) {
        h.onInboxUnreadChanged?.({
          session_id: 'ses_refused',
          unread_counts: {},
          unread_by_session: { ses_refused: 1 },
          marked_unread: [],
        });
      }
    });
    await waitFor(() => expect(mocks.api.markSessionRead).toHaveBeenCalledTimes(3));

    // Empty-map event clears count to 0, then late refusal resolves, then marked unread -> reopen MUST still read!
    act(() => {
      for (const h of apiEventSubscribers) {
        h.onInboxUnreadChanged?.({
          session_id: 'ses_refused',
          unread_counts: {},
          unread_by_session: {},
          marked_unread: [],
        });
      }
    });
    await settle();
    await act(async () => {
      resolveLateRefusal({ ok: true });
    });
    await settle();
    act(() => {
      for (const h of apiEventSubscribers) {
        h.onInboxUnreadChanged?.({
          session_id: 'ses_refused',
          unread_counts: {},
          unread_by_session: { ses_refused: 1 },
          marked_unread: ['ses_refused'],
        });
      }
    });
    await settle();
    fireEvent.click(screen.getByRole('button', { name: 'reopen refused' }));
    await waitFor(() => expect(mocks.api.markSessionRead).toHaveBeenCalledTimes(4));
  });

  it('reads a second same-count reply that arrives while an earlier markSessionRead is still in flight', async () => {
    let resolveFirstRead!: (value: unknown) => void;
    mocks.api.markSessionRead
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveFirstRead = resolve;
          }),
      )
      .mockResolvedValue({ updated: 1, unread_counts: {}, unread_by_session: {}, marked_unread: [] });

    mocks.api.listInbox.mockResolvedValue({
      sessions: [makeInboxRow('ses_two_replies', 'Reply 1', 1)],
      next_cursor: null,
      unread_by_session: { ses_two_replies: 1 },
      marked_unread: [],
    });
    mocks.api.getSessionBootstrap.mockImplementation((id: string) =>
      Promise.resolve({
        session: makeSession(id),
        capabilities: { can_chat: true },
        agents: [],
        default_agent_name: null,
        config: { ui: {} },
        messages: [makeMessage(id, 'm0', 'Reply 1', 0)],
        next_before_id: null,
        turn_state: idleTurnState,
        queued: [],
        draft: { text: '' },
      }),
    );

    render(
      <UnsavedChangesContext.Provider value={unsavedChangesValue}>
        <ToastContext.Provider value={toastValue}>
          <NotificationPreferencesContext.Provider value={notifPrefsValue}>
            <BotRosterContext.Provider value={botRosterValue}>
              <WorkbenchInboxProvider>
                <WorkbenchProjectsProvider>
                  <MemoryRouter initialEntries={['/chat/ses_two_replies']}>
                    <Routes>
                      <Route path="/chat/:sessionId" element={<ChatPage />} />
                    </Routes>
                  </MemoryRouter>
                </WorkbenchProjectsProvider>
              </WorkbenchInboxProvider>
            </BotRosterContext.Provider>
          </NotificationPreferencesContext.Provider>
        </ToastContext.Provider>
      </UnsavedChangesContext.Provider>,
    );

    await waitFor(() => expect(mocks.api.markSessionRead).toHaveBeenCalledTimes(1));

    // A second reply arrives while the first markSessionRead is still held back, keeping count = 1.
    act(() => {
      for (const h of apiEventSubscribers) {
        h.onMessageNew?.(makeMessage('ses_two_replies', 'm1', 'Reply 2', 1));
        h.onInboxSessionUpdated?.(makeInboxRow('ses_two_replies', 'Reply 2', 1));
      }
    });
    await settle();

    // First read finishes (applied) -> effect reruns once and sends exactly one second read.
    await act(async () => {
      resolveFirstRead({ updated: 1, unread_counts: {}, unread_by_session: {}, marked_unread: [] });
    });
    await waitFor(() => expect(mocks.api.markSessionRead).toHaveBeenCalledTimes(2));
    await settle();
    expect(mocks.api.markSessionRead).toHaveBeenCalledTimes(2);
  });

  it('does not loop markSessionRead when an applied read leaves count at 1 with no new reply', async () => {
    mocks.api.markSessionRead.mockResolvedValue({
      updated: 1,
      unread_counts: {},
      unread_by_session: { ses_stays_one: 1 },
      marked_unread: [],
    });
    mocks.api.listInbox.mockResolvedValue({
      sessions: [makeInboxRow('ses_stays_one', 'Only reply', 1)],
      next_cursor: null,
      unread_by_session: { ses_stays_one: 1 },
      marked_unread: [],
    });
    mocks.api.getSessionBootstrap.mockImplementation((id: string) =>
      Promise.resolve({
        session: makeSession(id),
        capabilities: { can_chat: true },
        agents: [],
        default_agent_name: null,
        config: { ui: {} },
        messages: [makeMessage(id, 'm0', 'Only reply', 0)],
        next_before_id: null,
        turn_state: idleTurnState,
        queued: [],
        draft: { text: '' },
      }),
    );

    render(
      <UnsavedChangesContext.Provider value={unsavedChangesValue}>
        <ToastContext.Provider value={toastValue}>
          <NotificationPreferencesContext.Provider value={notifPrefsValue}>
            <BotRosterContext.Provider value={botRosterValue}>
              <WorkbenchInboxProvider>
                <WorkbenchProjectsProvider>
                  <MemoryRouter initialEntries={['/chat/ses_stays_one']}>
                    <Routes>
                      <Route path="/chat/:sessionId" element={<ChatPage />} />
                    </Routes>
                  </MemoryRouter>
                </WorkbenchProjectsProvider>
              </WorkbenchInboxProvider>
            </BotRosterContext.Provider>
          </NotificationPreferencesContext.Provider>
        </ToastContext.Provider>
      </UnsavedChangesContext.Provider>,
    );

    await waitFor(() => expect(mocks.api.markSessionRead).toHaveBeenCalledTimes(1));
    await settle();
    expect(mocks.api.markSessionRead).toHaveBeenCalledTimes(1);
  });
});
