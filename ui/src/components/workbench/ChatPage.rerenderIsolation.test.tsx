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
import type { TurnActivityGroupWire } from '../../lib/agentActivity';

const renderCounts = vi.hoisted(() => ({
  chatPage: 0,
  headerBar: 0,
  activityStrip: 0,
  queueStrip: 0,
  pendingSendLine: 0,
  transcript: 0,
  activityChipsById: {} as Record<string, number>,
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
    getWorkbenchProjectsBootstrap: vi.fn(),
    listInbox: vi.fn(),
    listSessionMessages: vi.fn(),
    listSessionQueue: vi.fn(),
    listSessions: vi.fn(),
    markSessionRead: vi.fn(),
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

function instrumentMemoRender<P extends object>(
  component: React.ComponentType<P>,
  onRender: () => void,
): React.ComponentType<P> {
  const maybeMemo = component as unknown as {
    $$typeof?: symbol;
    type?: React.ComponentType<P>;
    compare?: ((prev: Readonly<P>, next: Readonly<P>) => boolean) | null;
  };
  if (maybeMemo && maybeMemo.$$typeof === Symbol.for('react.memo') && typeof maybeMemo.type === 'function') {
    const Inner = maybeMemo.type;
    const Tracked = (props: P) => {
      onRender();
      return React.createElement(Inner, props);
    };
    return React.memo(Tracked, maybeMemo.compare ?? undefined);
  }
  return (props: P) => {
    onRender();
    return React.createElement(component, props);
  };
}

vi.mock('./ChatTranscript', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./ChatTranscript')>();
  return {
    ...actual,
    Transcript: instrumentMemoRender(actual.Transcript, () => {
      renderCounts.transcript += 1;
    }),
  };
});

vi.mock('./AgentActivityGroup', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./AgentActivityGroup')>();
  const maybeMemo = actual.ActivityChip as unknown as {
    $$typeof?: symbol;
    type?: React.ComponentType<React.ComponentProps<typeof actual.ActivityChip>>;
    compare?: ((
      prev: Readonly<React.ComponentProps<typeof actual.ActivityChip>>,
      next: Readonly<React.ComponentProps<typeof actual.ActivityChip>>,
    ) => boolean) | null;
  };
  const InnerChip = maybeMemo?.$$typeof === Symbol.for('react.memo') && typeof maybeMemo.type === 'function'
    ? maybeMemo.type
    : actual.ActivityChip;
  const TrackedChip = (props: React.ComponentProps<typeof actual.ActivityChip>) =>
    React.createElement(
      Profiler,
      {
        id: `ActivityChip:${props.group.id}`,
        onRender: () => {
          renderCounts.activityChipsById[props.group.id] =
            (renderCounts.activityChipsById[props.group.id] ?? 0) + 1;
        },
      },
      React.createElement(InnerChip, props),
    );
  return {
    ...actual,
    ActivityChip: React.memo(TrackedChip, maybeMemo?.compare ?? undefined),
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
  useIosKeyboardInset: () => {
    renderCounts.chatPage += 1;
  },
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
vi.mock('../../lib/projectSessionSnapshots', () => ({
  cachedProjectSessions: () => null,
  cachedSessionProjects: () => [],
  forgetProjectSessions: () => {},
  forgetProjectSessionsListing: () => {},
  hydrateProjectSessionSnapshots: () => Promise.resolve(),
  rememberProjectSessions: () => {},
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
    renderCounts.chatPage = 0;
    renderCounts.headerBar = 0;
    renderCounts.activityStrip = 0;
    renderCounts.queueStrip = 0;
    renderCounts.pendingSendLine = 0;
    renderCounts.transcript = 0;
    renderCounts.activityChipsById = {};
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
    mocks.api.getWorkbenchProjectsBootstrap.mockResolvedValue({
      projects: [makeProject('proj-1')],
      sessions: {
        'proj-1': {
          sessions: [
            makeSession('ses_active'),
            makeSession('ses_other'),
            makeSession('ses_seeded', { title: 'Seeded from tree', agent_status: 'running' }),
          ],
          next_before_id: null,
        },
      },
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

  it('isolates live ActivityCard ticks from ChatPage/Transcript commits and keeps sibling ActivityChip memos stable across toggles', async () => {
    // Use an ordinary (non-`ses_*` Bot) session id so Bot "hide details" gating
    // does not suppress Agent Activity in this conversation.
    const activitySessionId = 'session-activity';
    const groupA: TurnActivityGroupWire = {
      id: 'grp-a',
      anchor_message_id: 'm1',
      anchor_position: 'before',
      open: false,
      status: 'done',
      steps: 2,
      duration_ms: 1200,
    };
    const groupB: TurnActivityGroupWire = {
      id: 'grp-b',
      anchor_message_id: 'm3',
      anchor_position: 'before',
      open: false,
      status: 'done',
      steps: 3,
      duration_ms: 2400,
    };
    mocks.api.getSessionBootstrap.mockResolvedValue({
      session: makeSession(activitySessionId),
      capabilities: { can_chat: true },
      agents: [],
      default_agent_name: null,
      config: { ui: { show_agent_activity: true } },
      messages: [
        makeMessage(activitySessionId, 'm0', 'First question', 0),
        makeMessage(activitySessionId, 'm1', 'First reply', 1),
        makeMessage(activitySessionId, 'm2', 'Second question', 2),
        makeMessage(activitySessionId, 'm3', 'Second reply', 3),
      ],
      next_before_id: null,
      turn_state: idleTurnState,
      queued: [],
      draft: { text: '' },
    });
    mocks.api.getSessionActivity.mockResolvedValue({ groups: [groupA, groupB] });
    mocks.api.getSessionActivityGroup.mockResolvedValue({
      ...groupA,
      rows: [
        {
          id: 'detail-a-1',
          kind: 'assistant',
          text: 'Chip A step detail',
          created_at: '2026-12-11T00:00:01Z',
        },
      ],
    });

    render(
      <UnsavedChangesContext.Provider value={unsavedChangesValue}>
        <ToastContext.Provider value={toastValue}>
          <NotificationPreferencesContext.Provider value={notifPrefsValue}>
            <BotRosterContext.Provider value={botRosterValue}>
              <WorkbenchInboxProvider>
                <WorkbenchProjectsProvider>
                  <MemoryRouter initialEntries={[`/chat/${activitySessionId}`]}>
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

    await waitFor(() => expect(screen.getAllByTitle('chat.agentActivity.expand')).toHaveLength(2));
    await settle();

    // 1. Expanding & lazy-loading chip A must keep sibling chip B at 0 extra renders
    //    because toggleActivityGroup and loadActivityDetail stay referentially stable.
    const chipBRendersBefore = renderCounts.activityChipsById['grp-b'] ?? 0;
    expect(chipBRendersBefore).toBeGreaterThan(0);

    const chips = screen.getAllByTitle('chat.agentActivity.expand');
    fireEvent.click(chips[0]);
    await waitFor(() => expect(screen.getByText('Chip A step detail')).toBeTruthy());
    await settle();
    expect(renderCounts.activityChipsById['grp-b']).toBe(chipBRendersBefore);

    // 2. Live activity rows after ActivityCard mounts must cause 0 ChatPage and
    //    0 Transcript renders while updating ActivityCard live via its store.
    const chatRendersBeforeCard = renderCounts.chatPage;
    const transcriptRendersBeforeCard = renderCounts.transcript;
    act(() => {
      for (const h of apiEventSubscribers) {
        h.onTurnStart?.({ session_id: activitySessionId });
        h.onMessageNew?.({
          ...makeMessage(activitySessionId, 'live-act-1', 'Live step 1', 10),
          author: 'agent',
          type: 'assistant',
          source: 'agent',
        });
      }
    });
    await waitFor(() => expect(screen.getByText('Live step 1')).toBeTruthy());
    await settle();

    const chatRendersWithCard = renderCounts.chatPage;
    const transcriptRendersWithCard = renderCounts.transcript;
    expect(chatRendersWithCard).toBeGreaterThan(chatRendersBeforeCard);
    expect(transcriptRendersWithCard).toBeGreaterThan(transcriptRendersBeforeCard);

    for (let i = 2; i <= 6; i += 1) {
      act(() => {
        for (const h of apiEventSubscribers) {
          h.onMessageNew?.({
            ...makeMessage(activitySessionId, `live-act-${i}`, `Live step ${i}`, 10 + i),
            author: 'agent',
            type: 'assistant',
            source: 'agent',
          });
        }
      });
    }
    await settle();

    expect(screen.getByText('Live step 6')).toBeTruthy();
    expect(renderCounts.chatPage).toBe(chatRendersWithCard);
    expect(renderCounts.transcript).toBe(transcriptRendersWithCard);
  });
});
