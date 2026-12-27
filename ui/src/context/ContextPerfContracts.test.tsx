/* @vitest-environment jsdom */

import { act, cleanup, render, screen } from '@testing-library/react';
import { useEffect, useLayoutEffect } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  ApiProvider,
  useApi,
  type InboxSession,
  type WorkbenchEventHandlers,
  type WorkbenchProject,
  type WorkbenchSession,
} from './ApiContext';
import { BotRosterContext } from './BotRosterContext';
import {
  BotsContext,
  useBots,
  type BotsState,
} from './BotsContext';
import { BotsProvider } from './BotsProvider';
import { InstanceAuthorizationContext } from './InstanceAuthorizationContext';
import { NotificationPreferencesContext } from './NotificationPreferencesContext';
import { useStatus } from './StatusContext';
import { StatusProvider } from './StatusProvider';
import { ToastContext } from './ToastContext';
import {
  WorkbenchInboxContext,
  useWorkbenchInbox,
  type InboxState,
} from './WorkbenchInboxContext';
import { WorkbenchInboxProvider } from './WorkbenchInboxProvider';
import {
  WorkbenchProjectsContext,
  useWorkbenchProjectsActions,
  useWorkbenchProjectsSnapshotGetter,
  useWorkbenchProjectsTree,
  type WorkbenchProjectsTree,
} from './WorkbenchProjectsContext';
import { WorkbenchProjectsProvider } from './WorkbenchProjectsProvider';
import { DEFAULT_NOTIFICATION_PREFERENCES } from '../lib/notificationPreferences';
import type { Bot } from '../lib/bots';

const mockedApiRef = vi.hoisted(() => ({ current: null as Record<string, unknown> | null }));
const apiFetchMock = vi.hoisted(() => vi.fn());

vi.mock('../lib/apiFetch', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../lib/apiFetch')>();
  return {
    ...actual,
    apiFetch: (...args: Parameters<typeof actual.apiFetch>) =>
      apiFetchMock.getMockImplementation() ? apiFetchMock(...args) : actual.apiFetch(...args),
  };
});

vi.mock('./ApiContext', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./ApiContext')>();
  return {
    ...actual,
    useApi: () => (mockedApiRef.current ? (mockedApiRef.current as unknown as ReturnType<typeof actual.useApi>) : actual.useApi()),
  };
});

vi.mock('../lib/workbenchEventSource', () => ({
  createWorkbenchEventSource: (url: string) => new EventSource(url),
}));

vi.mock('../lib/localSnapshots', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../lib/localSnapshots')>();
  return {
    ...actual,
    getLocalSnapshotPrincipal: () => null,
    readLocalSnapshot: () => null,
    subscribeLocalSnapshotPrincipal: () => () => {},
    writeLocalSnapshot: () => {},
    clearLocalSnapshots: () => Promise.resolve(),
    forgetLocalSnapshots: () => Promise.resolve(),
  };
});

vi.mock('../lib/projectSessionSnapshots', () => ({
  cachedProjectSessions: () => null,
  cachedSessionProjects: () => new Map(),
  forgetProjectSessions: () => {},
  forgetProjectSessionsListing: () => {},
  hydrateProjectSessionSnapshots: () => Promise.resolve(),
  rememberProjectSessions: () => {},
}));

vi.mock('../lib/projectExpansionSnapshot', () => ({
  readExpandedProjects: () => Promise.resolve(null),
  rememberExpandedProjects: () => {},
}));

vi.mock('../lib/faviconBadge', () => ({ syncFaviconBadge: () => {} }));
vi.mock('../lib/voiceVocabulary', () => ({ setVoiceVocabulary: () => {} }));

const makeProject = (id: string): WorkbenchProject => ({
  id,
  folder_path: `/tmp/${id}`,
  display_name: `Project ${id}`,
  description: null,
  scope_id: `scope_${id}`,
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z',
  archived_at: null,
});

const makeSession = (id: string, projectId: string): WorkbenchSession => ({
  id,
  scope_id: `scope_${projectId}`,
  project_id: projectId,
  platform: 'avibe',
  title: `Session ${id}`,
  agent_status: 'idle',
  pinned: false,
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z',
  last_activity_at: '2026-01-01T00:00:00Z',
});

const makeInboxRow = (sessionId: string, previewText: string, unreadCount: number): InboxSession => ({
  session_id: sessionId,
  scope_id: 'scope_p1',
  project_id: 'p1',
  project_name: 'Project p1',
  platform: 'avibe',
  title: `Session ${sessionId}`,
  agent_status: 'idle',
  unread_count: unreadCount,
  last_activity_at: '2026-01-01T00:00:00Z',
  preview_text: previewText,
  preview_at: '2026-01-01T00:00:00Z',
});

const makeBot = (handle: string, sessionId: string, builtin = false): Bot => ({
  handle,
  display_name: handle.toUpperCase(),
  avatar: null,
  role: null,
  agent_name: `agent_${handle}`,
  session_id: sessionId,
  builtin,
  hide_details: false,
  agent_status: 'idle',
});

const settle = async () => {
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
  });
};

class FakeEventSource {
  static instances: FakeEventSource[] = [];
  readonly url: string;
  private listeners = new Map<string, Set<(event: MessageEvent) => void>>();
  onerror: ((err: Event) => void) | null = null;
  readyState = 1;

  constructor(url: string) {
    this.url = url;
    FakeEventSource.instances.push(this);
  }

  addEventListener(type: string, listener: (event: MessageEvent) => void) {
    let set = this.listeners.get(type);
    if (!set) {
      set = new Set();
      this.listeners.set(type, set);
    }
    set.add(listener);
  }

  removeEventListener(type: string, listener: (event: MessageEvent) => void) {
    this.listeners.get(type)?.delete(listener);
  }

  emit(type: string, payload: unknown) {
    const event = { data: JSON.stringify(payload) } as MessageEvent;
    for (const listener of Array.from(this.listeners.get(type) ?? [])) {
      listener(event);
    }
  }

  close() {
    this.readyState = 2;
  }
}

afterEach(() => {
  cleanup();
  mockedApiRef.current = null;
  apiFetchMock.mockReset();
  FakeEventSource.instances = [];
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true });
});

describe('WorkbenchProjectsContext split, reconcile pagination, and agent_activity coalescing', () => {
  it('does not re-render useWorkbenchProjectsActions consumers on expand, session status, or title updates', async () => {
    const project = makeProject('p1');
    const session = makeSession('ses_1', 'p1');
    let handlers: WorkbenchEventHandlers | null = null;
    mockedApiRef.current = {
      getWorkbenchProjectsBootstrap: vi.fn().mockResolvedValue({
        projects: [project],
        sessions: { p1: { sessions: [session], next_before_id: null } },
      }),
      listSessions: vi.fn().mockResolvedValue({ sessions: [session], next_before_id: null }),
      getSession: vi.fn().mockResolvedValue(session),
      connectWorkbenchEvents: vi.fn((h: WorkbenchEventHandlers) => {
        handlers = h;
        return () => {};
      }),
    };

    let actionsRenders = 0;
    let treeHandle: WorkbenchProjectsTree | null = null;

    const ActionsConsumer = () => {
      actionsRenders += 1;
      useWorkbenchProjectsActions();
      return null;
    };

    const TreeConsumer = () => {
      const tree = useWorkbenchProjectsTree();
      useEffect(() => {
        treeHandle = tree;
      }, [tree]);
      const rows = tree.sessionsOf('p1').sessions ?? [];
      return <span data-testid="tree-state">{rows.map((r) => `${r.id}:${r.agent_status}:${r.title}`).join(',')}</span>;
    };

    render(
      <ToastContext.Provider value={{ showToast: () => undefined }}>
        <WorkbenchProjectsProvider>
          <ActionsConsumer />
          <TreeConsumer />
        </WorkbenchProjectsProvider>
      </ToastContext.Provider>,
    );
    await settle();

    expect(screen.getByTestId('tree-state').textContent).toBe('ses_1:idle:Session ses_1');
    const rendersAfterBoot = actionsRenders;

    act(() => {
      treeHandle?.toggleExpanded('p1');
    });
    act(() => {
      handlers?.onSessionStatus?.({ session_id: 'ses_1', agent_status: 'running' });
    });
    act(() => {
      handlers?.onSessionActivity?.({
        session_id: 'ses_1',
        scope_id: 'scope_p1',
        event: 'updated',
        title: 'Renamed title',
      });
    });
    await settle();

    expect(screen.getByTestId('tree-state').textContent).toBe('ses_1:running:Renamed title');
    expect(actionsRenders).toBe(rendersAfterBoot);
  });

  it('batches reconcileSessions up to 200 rows per request instead of limit 8', async () => {
    const project = makeProject('p1');
    const loaded80 = Array.from({ length: 80 }, (_, idx) => makeSession(`ses_${idx}`, 'p1'));
    let handlers: WorkbenchEventHandlers | null = null;
    const listSessions = vi.fn().mockResolvedValue({ sessions: loaded80, next_before_id: null });
    mockedApiRef.current = {
      getWorkbenchProjectsBootstrap: vi.fn().mockResolvedValue({
        projects: [project],
        sessions: { p1: { sessions: loaded80, next_before_id: null } },
      }),
      listSessions,
      connectWorkbenchEvents: vi.fn((h: WorkbenchEventHandlers) => {
        handlers = h;
        return () => {};
      }),
    };

    const Reader = () => {
      useWorkbenchProjectsTree();
      return null;
    };

    render(
      <ToastContext.Provider value={{ showToast: () => undefined }}>
        <WorkbenchProjectsProvider>
          <Reader />
        </WorkbenchProjectsProvider>
      </ToastContext.Provider>,
    );
    await settle();

    act(() => {
      handlers?.onSessionActivity?.({
        session_id: 'ses_0',
        scope_id: 'scope_p1',
        event: 'user_message',
      });
    });
    await settle();

    expect(listSessions).toHaveBeenCalledTimes(1);
    expect(listSessions).toHaveBeenCalledWith(expect.objectContaining({ projectId: 'p1', limit: 80 }));
  });

  it('coalesces bursty agent_activity events per project into a single reconciled fetch', async () => {
    vi.useFakeTimers();
    const project = makeProject('p1');
    const session = makeSession('ses_1', 'p1');
    let handlers: WorkbenchEventHandlers | null = null;
    const listSessions = vi.fn().mockResolvedValue({ sessions: [session], next_before_id: null });
    mockedApiRef.current = {
      getWorkbenchProjectsBootstrap: vi.fn().mockResolvedValue({
        projects: [project],
        sessions: { p1: { sessions: [session], next_before_id: null } },
      }),
      listSessions,
      connectWorkbenchEvents: vi.fn((h: WorkbenchEventHandlers) => {
        handlers = h;
        return () => {};
      }),
    };

    const Reader = () => {
      useWorkbenchProjectsTree();
      return null;
    };

    render(
      <ToastContext.Provider value={{ showToast: () => undefined }}>
        <WorkbenchProjectsProvider>
          <Reader />
        </WorkbenchProjectsProvider>
      </ToastContext.Provider>,
    );
    await settle();
    expect(listSessions).not.toHaveBeenCalled();

    for (let i = 0; i < 6; i += 1) {
      act(() => {
        handlers?.onSessionActivity?.({
          session_id: `ses_${i}`,
          scope_id: 'scope_p1',
          event: 'agent_activity',
        });
      });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(100);
      });
    }
    expect(listSessions).not.toHaveBeenCalled();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(450);
    });
    expect(listSessions).toHaveBeenCalledTimes(1);
  });

  it('does not leave an orphaned trailing agent_activity timer when reconcileSessions is already in flight', async () => {
    vi.useFakeTimers();
    const project = makeProject('p1');
    const session = makeSession('ses_1', 'p1');
    let handlers: WorkbenchEventHandlers | null = null;
    let resolveFirst!: (val: { sessions: WorkbenchSession[]; next_before_id: null }) => void;
    const firstRead = new Promise<{ sessions: WorkbenchSession[]; next_before_id: null }>((resolve) => {
      resolveFirst = resolve;
    });
    const listSessions = vi
      .fn()
      .mockReturnValueOnce(firstRead)
      .mockResolvedValueOnce({ sessions: [session], next_before_id: null });
    mockedApiRef.current = {
      getWorkbenchProjectsBootstrap: vi.fn().mockResolvedValue({
        projects: [project],
        sessions: { p1: { sessions: [session], next_before_id: null } },
      }),
      listSessions,
      connectWorkbenchEvents: vi.fn((h: WorkbenchEventHandlers) => {
        handlers = h;
        return () => {};
      }),
    };

    const Reader = () => {
      useWorkbenchProjectsTree();
      return null;
    };

    render(
      <ToastContext.Provider value={{ showToast: () => undefined }}>
        <WorkbenchProjectsProvider>
          <Reader />
        </WorkbenchProjectsProvider>
      </ToastContext.Provider>,
    );
    await settle();

    // Start an immediate reconcile, then emit agent_activity mid-flight.
    act(() => {
      handlers?.onSessionActivity?.({
        session_id: 'ses_1',
        scope_id: 'scope_p1',
        event: 'user_message',
      });
    });
    await settle();
    expect(listSessions).toHaveBeenCalledTimes(1);

    act(() => {
      handlers?.onSessionActivity?.({
        session_id: 'ses_1',
        scope_id: 'scope_p1',
        event: 'agent_activity',
      });
    });

    await act(async () => {
      resolveFirst({ sessions: [session], next_before_id: null });
      await firstRead;
    });
    await settle();
    expect(listSessions).toHaveBeenCalledTimes(2);

    // Advancing past debounce + max-wait must NOT fire an orphaned 3rd request.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_000);
    });
    expect(listSessions).toHaveBeenCalledTimes(2);
  });

  it('passes cache: false on fenced fetchSessions retry so stale idle cache never overwrites live running state', async () => {
    const project = makeProject('p1');
    const idleSession = makeSession('ses_1', 'p1');
    const runningSession: WorkbenchSession = { ...idleSession, agent_status: 'running' };
    let handlers: WorkbenchEventHandlers | null = null;
    let resolveInitial!: (val: { sessions: WorkbenchSession[]; next_before_id: null }) => void;
    const initialRead = new Promise<{ sessions: WorkbenchSession[]; next_before_id: null }>((resolve) => {
      resolveInitial = resolve;
    });
    const listSessions = vi
      .fn()
      .mockReturnValueOnce(initialRead)
      .mockResolvedValueOnce({ sessions: [runningSession], next_before_id: null });
    mockedApiRef.current = {
      getWorkbenchProjectsBootstrap: vi.fn().mockResolvedValue({
        projects: [project],
        sessions: { p1: { sessions: [idleSession], next_before_id: null } },
      }),
      listSessions,
      getSession: vi.fn().mockResolvedValue(runningSession),
      connectWorkbenchEvents: vi.fn((h: WorkbenchEventHandlers) => {
        handlers = h;
        return () => {};
      }),
    };

    let treeHandle: WorkbenchProjectsTree | null = null;
    const Reader = () => {
      const tree = useWorkbenchProjectsTree();
      useEffect(() => {
        treeHandle = tree;
      }, [tree]);
      const rows = tree.sessionsOf('p1').sessions ?? [];
      return <span data-testid="fenced-status">{rows.map((r) => `${r.id}:${r.agent_status}`).join(',')}</span>;
    };

    render(
      <ToastContext.Provider value={{ showToast: () => undefined }}>
        <WorkbenchProjectsProvider>
          <Reader />
        </WorkbenchProjectsProvider>
      </ToastContext.Provider>,
    );
    await settle();

    // reloadSessions('p1') starts fetchSessions; while in flight, session.status arrives and fences it.
    act(() => {
      treeHandle?.reloadSessions('p1');
    });
    await settle();
    expect(listSessions).toHaveBeenCalledTimes(1);

    act(() => {
      handlers?.onSessionStatus?.({ session_id: 'ses_1', agent_status: 'running' });
    });
    await act(async () => {
      resolveInitial({ sessions: [idleSession], next_before_id: null });
      await initialRead;
    });
    await settle();

    expect(listSessions).toHaveBeenCalledTimes(2);
    expect(listSessions).toHaveBeenLastCalledWith(
      expect.objectContaining({ projectId: 'p1', cache: false }),
    );
    expect(screen.getByTestId('fenced-status').textContent).toBe('ses_1:running');
  });

  it('keeps useWorkbenchProjectsActions compatible with direct WorkbenchProjectsContext.Provider mounts', () => {
    const mockRename = vi.fn();
    const mockTree = { renameProject: mockRename } as unknown as WorkbenchProjectsTree;
    let captured: ReturnType<typeof useWorkbenchProjectsActions> | null = null;
    const Probe = () => {
      captured = useWorkbenchProjectsActions();
      return null;
    };

    render(
      <WorkbenchProjectsContext.Provider value={mockTree}>
        <Probe />
      </WorkbenchProjectsContext.Provider>,
    );
    expect(captured?.renameProject).toBe(mockRename);
  });

  it('isolates useWorkbenchProjectsSnapshotGetter consumers from tree churn while returning the live snapshot on demand', async () => {
    const project = makeProject('p1');
    const session = makeSession('ses_1', 'p1');
    let handlers: WorkbenchEventHandlers | null = null;
    mockedApiRef.current = {
      getWorkbenchProjectsBootstrap: vi.fn().mockResolvedValue({
        projects: [project],
        sessions: { p1: { sessions: [session], next_before_id: null } },
      }),
      listSessions: vi.fn().mockResolvedValue({ sessions: [session], next_before_id: null }),
      getSession: vi.fn().mockResolvedValue(session),
      connectWorkbenchEvents: vi.fn((h: WorkbenchEventHandlers) => {
        handlers = h;
        return () => {};
      }),
    };

    let getterRenders = 0;
    const seenGetters = new Set<() => WorkbenchProjectsTree | null>();
    let getSnapshot!: () => WorkbenchProjectsTree | null;
    let treeHandle: WorkbenchProjectsTree | null = null;

    const ImperativeReader = () => {
      getterRenders += 1;
      const getter = useWorkbenchProjectsSnapshotGetter();
      seenGetters.add(getter);
      getSnapshot = getter;
      return null;
    };

    const TreeActivator = () => {
      const tree = useWorkbenchProjectsTree();
      useEffect(() => {
        treeHandle = tree;
      }, [tree]);
      const rows = tree.sessionsOf('p1').sessions ?? [];
      return <span data-testid="snapshot-tree-state">{rows.map((r) => `${r.id}:${r.agent_status}`).join(',')}</span>;
    };

    render(
      <ToastContext.Provider value={{ showToast: () => undefined }}>
        <WorkbenchProjectsProvider>
          <ImperativeReader />
          <TreeActivator />
        </WorkbenchProjectsProvider>
      </ToastContext.Provider>,
    );
    await settle();

    expect(screen.getByTestId('snapshot-tree-state').textContent).toBe('ses_1:idle');
    expect(getSnapshot()?.projects?.map((p) => p.id)).toEqual(['p1']);
    expect(getSnapshot()?.sessionsOf('p1').sessions?.[0]?.agent_status).toBe('idle');
    const rendersAfterBoot = getterRenders;

    act(() => {
      treeHandle?.toggleExpanded('p1');
    });
    act(() => {
      handlers?.onSessionStatus?.({ session_id: 'ses_1', agent_status: 'running' });
    });
    await settle();

    expect(screen.getByTestId('snapshot-tree-state').textContent).toBe('ses_1:running');
    expect(getterRenders).toBe(rendersAfterBoot);
    expect(seenGetters.size).toBe(1);
    expect(getSnapshot()?.isExpanded('p1')).toBe(true);
    expect(getSnapshot()?.sessionsOf('p1').sessions?.[0]?.agent_status).toBe('running');
  });

  it('supports direct WorkbenchProjectsContext.Provider fallback and outside-provider null for useWorkbenchProjectsSnapshotGetter', () => {
    const firstTree = { projects: [makeProject('p1')] } as unknown as WorkbenchProjectsTree;
    const secondTree = { projects: [makeProject('p2')] } as unknown as WorkbenchProjectsTree;
    let getSnapshot!: () => WorkbenchProjectsTree | null;

    const Probe = () => {
      getSnapshot = useWorkbenchProjectsSnapshotGetter();
      return null;
    };

    const { rerender, unmount } = render(
      <WorkbenchProjectsContext.Provider value={firstTree}>
        <Probe />
      </WorkbenchProjectsContext.Provider>,
    );
    expect(getSnapshot()).toBe(firstTree);

    rerender(
      <WorkbenchProjectsContext.Provider value={secondTree}>
        <Probe />
      </WorkbenchProjectsContext.Provider>,
    );
    expect(getSnapshot()).toBe(secondTree);
    unmount();

    render(<Probe />);
    expect(getSnapshot()).toBeNull();
  });
});

describe('WorkbenchInboxContext tracked useWorkbenchInbox isolation', () => {
  it('isolates AppShell totalUnread and ProjectsPage unreadBySession consumers from unrelated feed churn', async () => {
    let handlers: WorkbenchEventHandlers | null = null;
    mockedApiRef.current = {
      getInboxUnread: vi.fn().mockResolvedValue({ unread_by_session: { ses_a: 2, ses_b: 1 } }),
      listInbox: vi.fn().mockResolvedValue({
        sessions: [makeInboxRow('ses_a', 'hello', 2), makeInboxRow('ses_b', 'world', 1)],
        next_cursor: null,
        unread_by_session: { ses_a: 2, ses_b: 1 },
      }),
      connectWorkbenchEvents: vi.fn((h: WorkbenchEventHandlers) => {
        handlers = h;
        return () => {};
      }),
    };

    let shellRenders = 0;
    let unreadMapRenders = 0;

    const ShellUnreadConsumer = () => {
      shellRenders += 1;
      const { totalUnread } = useWorkbenchInbox({ feed: false });
      return <span data-testid="shell-total">{totalUnread}</span>;
    };

    const UnreadMapConsumer = () => {
      unreadMapRenders += 1;
      const { unreadBySession } = useWorkbenchInbox({ feed: false });
      return <span data-testid="unread-map">{unreadBySession.ses_a ?? 0}:{unreadBySession.ses_b ?? 0}</span>;
    };

    const ChatFeedConsumer = () => {
      const { inboxSessions } = useWorkbenchInbox({ feed: false });
      return <span data-testid="chat-preview">{inboxSessions.find((s) => s.session_id === 'ses_b')?.preview_text ?? ''}</span>;
    };

    const FeedActivator = () => {
      useWorkbenchInbox();
      return null;
    };

    render(
      <NotificationPreferencesContext.Provider
        value={{ preferences: DEFAULT_NOTIFICATION_PREFERENCES, loaded: true, setPreference: async () => true }}
      >
        <BotRosterContext.Provider value={{ roster: { sessionIds: new Set(), known: true }, publish: () => {} }}>
          <WorkbenchInboxProvider>
            <FeedActivator />
            <ShellUnreadConsumer />
            <UnreadMapConsumer />
            <ChatFeedConsumer />
          </WorkbenchInboxProvider>
        </BotRosterContext.Provider>
      </NotificationPreferencesContext.Provider>,
    );
    await settle();

    expect(screen.getByTestId('shell-total').textContent).toBe('3');
    expect(screen.getByTestId('unread-map').textContent).toBe('2:1');

    const shellAfterBoot = shellRenders;
    const unreadMapAfterBoot = unreadMapRenders;

    // Preview-only update on ses_b (same unread_count = 1, same totalUnread = 3):
    // ChatFeedConsumer updates, while ShellUnreadConsumer and UnreadMapConsumer do NOT re-render!
    act(() => {
      handlers?.onInboxSessionUpdated?.(makeInboxRow('ses_b', 'updated preview', 1));
    });
    await settle();

    expect(screen.getByTestId('chat-preview').textContent).toBe('updated preview');
    expect(shellRenders).toBe(shellAfterBoot);
    expect(unreadMapRenders).toBe(unreadMapAfterBoot);

    // Unread count increases on ses_b (1 -> 2, total 3 -> 4): both Shell and UnreadMap update.
    act(() => {
      handlers?.onInboxSessionUpdated?.(makeInboxRow('ses_b', 'second reply', 2));
    });
    await settle();

    expect(screen.getByTestId('shell-total').textContent).toBe('4');
    expect(screen.getByTestId('unread-map').textContent).toBe('2:2');
    expect(shellRenders).toBe(shellAfterBoot + 1);
    expect(unreadMapRenders).toBe(unreadMapAfterBoot + 1);
  });

  it('exposes real markRead and refresh handlers on Render 1 mount effects', async () => {
    const markSessionRead = vi.fn().mockResolvedValue({ ok: true });
    const listInbox = vi.fn().mockResolvedValue({
      sessions: [],
      next_cursor: null,
      unread_by_session: {},
    });
    mockedApiRef.current = {
      getInboxUnread: vi.fn().mockResolvedValue({ unread_by_session: { ses_mount: 2 } }),
      listInbox,
      markSessionRead,
      connectWorkbenchEvents: vi.fn(() => () => {}),
    };

    const MountMarkRead = () => {
      const { markRead } = useWorkbenchInbox({ feed: false });
      useLayoutEffect(() => {
        void markRead('ses_mount');
      }, [markRead]);
      return null;
    };

    render(
      <NotificationPreferencesContext.Provider
        value={{ preferences: DEFAULT_NOTIFICATION_PREFERENCES, loaded: true, setPreference: async () => true }}
      >
        <BotRosterContext.Provider value={{ roster: { sessionIds: new Set(), known: true }, publish: () => {} }}>
          <WorkbenchInboxProvider>
            <MountMarkRead />
          </WorkbenchInboxProvider>
        </BotRosterContext.Provider>
      </NotificationPreferencesContext.Provider>,
    );
    await settle();

    expect(markSessionRead).toHaveBeenCalledTimes(1);
    expect(markSessionRead).toHaveBeenCalledWith('ses_mount', undefined, { handleError: false });
  });

  it('prunes conditional property subscriptions and does not track post-commit reads in useWorkbenchInbox', async () => {
    let handlers: WorkbenchEventHandlers | null = null;
    mockedApiRef.current = {
      getInboxUnread: vi.fn().mockResolvedValue({ unread_by_session: { ses_a: 1 } }),
      listInbox: vi.fn().mockResolvedValue({
        sessions: [makeInboxRow('ses_a', 'v1', 1)],
        next_cursor: null,
        unread_by_session: { ses_a: 1 },
      }),
      connectWorkbenchEvents: vi.fn((h: WorkbenchEventHandlers) => {
        handlers = h;
        return () => {};
      }),
    };

    let renders = 0;
    let latestProxy: InboxState | null = null;
    const ConditionalConsumer = ({ showUnread }: { showUnread: boolean }) => {
      renders += 1;
      const inbox = useWorkbenchInbox({ feed: false });
      latestProxy = inbox;
      return <span data-testid="cond-inbox">{showUnread ? (inbox.unreadBySession.ses_a ?? 0) : 'hidden'}</span>;
    };

    const FeedActivator = () => {
      useWorkbenchInbox();
      return null;
    };

    const tree = (showUnread: boolean) => (
      <NotificationPreferencesContext.Provider
        value={{ preferences: DEFAULT_NOTIFICATION_PREFERENCES, loaded: true, setPreference: async () => true }}
      >
        <BotRosterContext.Provider value={{ roster: { sessionIds: new Set(), known: true }, publish: () => {} }}>
          <WorkbenchInboxProvider>
            <FeedActivator />
            <ConditionalConsumer showUnread={showUnread} />
          </WorkbenchInboxProvider>
        </BotRosterContext.Provider>
      </NotificationPreferencesContext.Provider>
    );

    const { rerender } = render(tree(true));
    await settle();
    expect(screen.getByTestId('cond-inbox').textContent).toBe('1');

    // Trigger an update while reading unreadBySession (must update).
    act(() => {
      handlers?.onInboxSessionUpdated?.(makeInboxRow('ses_a', 'v2', 2));
    });
    await settle();
    expect(screen.getByTestId('cond-inbox').textContent).toBe('2');

    // Stop reading unreadBySession in the conditional branch.
    rerender(tree(false));
    await settle();
    expect(screen.getByTestId('cond-inbox').textContent).toBe('hidden');
    const rendersWhileHidden = renders;

    // Post-commit read returns live data without re-subscribing render tracking.
    expect(latestProxy?.unreadBySession.ses_a).toBe(2);

    // Subsequent unreadBySession + preview changes must cause ZERO re-renders!
    act(() => {
      handlers?.onInboxSessionUpdated?.(makeInboxRow('ses_a', 'v3', 3));
    });
    act(() => {
      handlers?.onInboxSessionUpdated?.(makeInboxRow('ses_a', 'v4', 4));
    });
    await settle();

    expect(renders).toBe(rendersWhileHidden);
    expect(latestProxy?.unreadBySession.ses_a).toBe(4);
  });

  it('scopes unreadBySession subscriptions to unreadSessionId, switches cleanly, and allows unsubscribed post-commit inboxSessions reads', async () => {
    let handlers: WorkbenchEventHandlers | null = null;
    mockedApiRef.current = {
      getInboxUnread: vi.fn().mockResolvedValue({ unread_by_session: { ses_a: 1, ses_b: 2 } }),
      listInbox: vi.fn().mockResolvedValue({
        sessions: [makeInboxRow('ses_a', 'a-v1', 1), makeInboxRow('ses_b', 'b-v1', 2)],
        next_cursor: null,
        unread_by_session: { ses_a: 1, ses_b: 2 },
      }),
      connectWorkbenchEvents: vi.fn((h: WorkbenchEventHandlers) => {
        handlers = h;
        return () => {};
      }),
    };

    let renders = 0;
    let latestInbox: InboxState | null = null;
    const ScopedConsumer = ({ targetSessionId }: { targetSessionId: string | null }) => {
      renders += 1;
      const inbox = useWorkbenchInbox({ feed: false, unreadSessionId: targetSessionId });
      latestInbox = inbox;
      const count = targetSessionId ? (inbox.unreadBySession[targetSessionId] ?? 0) : -1;
      return <span data-testid="scoped-unread">{count}</span>;
    };

    const FeedActivator = () => {
      useWorkbenchInbox();
      return null;
    };

    const wrap = (targetSessionId: string | null) => (
      <NotificationPreferencesContext.Provider
        value={{ preferences: DEFAULT_NOTIFICATION_PREFERENCES, loaded: true, setPreference: async () => true }}
      >
        <BotRosterContext.Provider value={{ roster: { sessionIds: new Set(), known: true }, publish: () => {} }}>
          <WorkbenchInboxProvider>
            <FeedActivator />
            <ScopedConsumer targetSessionId={targetSessionId} />
          </WorkbenchInboxProvider>
        </BotRosterContext.Provider>
      </NotificationPreferencesContext.Provider>
    );

    const { rerender } = render(wrap('ses_a'));
    await settle();

    expect(screen.getByTestId('scoped-unread').textContent).toBe('1');
    const rendersAfterBoot = renders;

    // Unrelated session unread increment + preview churn: ZERO re-renders!
    act(() => {
      handlers?.onInboxSessionUpdated?.(makeInboxRow('ses_b', 'b-v2', 3));
      handlers?.onInboxSessionUpdated?.(makeInboxRow('ses_c', 'c-v1', 5));
    });
    await settle();
    expect(renders).toBe(rendersAfterBoot);

    // Post-commit read of inboxSessions sees the live rows without subscribing.
    expect(latestInbox?.inboxSessions.find((row) => row.session_id === 'ses_b')?.preview_text).toBe('b-v2');
    act(() => {
      handlers?.onInboxSessionUpdated?.(makeInboxRow('ses_b', 'b-v3', 4));
    });
    await settle();
    expect(renders).toBe(rendersAfterBoot);
    expect(latestInbox?.inboxSessions.find((row) => row.session_id === 'ses_b')?.preview_text).toBe('b-v3');

    // Watched session (ses_a) unread increment DOES re-render.
    act(() => {
      handlers?.onInboxSessionUpdated?.(makeInboxRow('ses_a', 'a-v2', 2));
    });
    await settle();
    expect(screen.getByTestId('scoped-unread').textContent).toBe('2');
    expect(renders).toBe(rendersAfterBoot + 1);

    // Switching unreadSessionId from ses_a to ses_b immediately sees ses_b's live count (4),
    // subscribes to ses_b, and ignores ses_a.
    rerender(wrap('ses_b'));
    await settle();
    expect(screen.getByTestId('scoped-unread').textContent).toBe('4');
    const rendersOnB = renders;

    act(() => {
      handlers?.onInboxSessionUpdated?.(makeInboxRow('ses_a', 'a-v3', 9));
    });
    await settle();
    expect(renders).toBe(rendersOnB);

    act(() => {
      handlers?.onInboxSessionUpdated?.(makeInboxRow('ses_b', 'b-v4', 6));
    });
    await settle();
    expect(screen.getByTestId('scoped-unread').textContent).toBe('6');
    expect(renders).toBe(rendersOnB + 1);

    // unreadSessionId: null disables unreadBySession subscription altogether.
    rerender(wrap(null));
    await settle();
    const rendersOnNull = renders;
    act(() => {
      handlers?.onInboxSessionUpdated?.(makeInboxRow('ses_b', 'b-v5', 7));
    });
    await settle();
    expect(renders).toBe(rendersOnNull);
  });

  it('supports direct WorkbenchInboxContext.Provider fallback for useWorkbenchInbox', () => {
    const mockInbox = {
      inboxSessions: [],
      unreadBySession: { ses_x: 5 },
      unreadLoaded: true,
      totalUnread: 5,
      unreadSessions: 1,
      badgeTotal: 5,
      nextCursor: null,
      feedStatus: 'loaded',
      loading: false,
      loadingMore: false,
      refresh: async () => undefined,
      loadMore: async () => undefined,
      markRead: async () => true,
      markAllRead: () => undefined,
      commitMarkAllRead: () => undefined,
      activateFeed: () => () => undefined,
    } as InboxState;

    const Probe = () => {
      const { badgeTotal, unreadBySession, markRead } = useWorkbenchInbox({ feed: false, unreadSessionId: 'ses_x' });
      return (
        <span data-testid="fallback">
          {badgeTotal}:{unreadBySession.ses_x ?? 0}:{typeof markRead}
        </span>
      );
    };

    render(
      <WorkbenchInboxContext.Provider value={mockInbox}>
        <Probe />
      </WorkbenchInboxContext.Provider>,
    );

    expect(screen.getByTestId('fallback').textContent).toBe('5:5:function');
  });
});

describe('BotsContext volatile status isolation', () => {
  it('does not re-render roster-only useBots consumers when statusBySession flips', async () => {
    const mainBot = makeBot('main', 'ses_main', true);
    const otherBot = makeBot('helper', 'ses_helper', false);
    let handlers: WorkbenchEventHandlers | null = null;
    mockedApiRef.current = {
      listBots: vi.fn().mockResolvedValue({ bots: [mainBot, otherBot], limit: { count: 2, max: 8 } }),
      getSession: vi.fn().mockResolvedValue(makeSession('ses_main', 'p1')),
      connectWorkbenchEvents: vi.fn((h: WorkbenchEventHandlers) => {
        handlers = h;
        return () => {};
      }),
    };

    let messageRowRenders = 0;
    let stripRenders = 0;

    const MessageRowLike = () => {
      messageRowRenders += 1;
      const { botForSession, displayName } = useBots();
      const bot = botForSession('ses_main');
      return <span data-testid="msg-bot">{bot ? displayName(bot) : 'none'}</span>;
    };

    const BotStripLike = () => {
      stripRenders += 1;
      const { statusBySession } = useBots();
      return <span data-testid="strip-status">{statusBySession.ses_main ?? 'unknown'}</span>;
    };

    render(
      <BotRosterContext.Provider value={{ roster: { sessionIds: new Set(), known: false }, publish: () => {} }}>
        <InstanceAuthorizationContext.Provider
          value={{
            remote: false,
            instanceKind: 'personal',
            instanceRole: null,
            capabilities: { is_instance_owner: true, can_read_instance: true, can_chat: true } as never,
          }}
        >
          <BotsProvider>
            <MessageRowLike />
            <BotStripLike />
          </BotsProvider>
        </InstanceAuthorizationContext.Provider>
      </BotRosterContext.Provider>,
    );
    await settle();

    expect(screen.getByTestId('msg-bot').textContent).toBe('MAIN');
    expect(screen.getByTestId('strip-status').textContent).toBe('idle');

    const msgAfterBoot = messageRowRenders;
    const stripAfterBoot = stripRenders;

    act(() => {
      handlers?.onSessionStatus?.({ session_id: 'ses_main', agent_status: 'running' });
    });
    await settle();

    expect(screen.getByTestId('strip-status').textContent).toBe('running');
    expect(messageRowRenders).toBe(msgAfterBoot);
    expect(stripRenders).toBe(stripAfterBoot + 1);
  });

  it('prunes conditional statusBySession subscription when a consumer stops reading it in useBots', async () => {
    const mainBot = makeBot('main', 'ses_main', true);
    let handlers: WorkbenchEventHandlers | null = null;
    mockedApiRef.current = {
      listBots: vi.fn().mockResolvedValue({ bots: [mainBot], limit: { count: 1, max: 8 } }),
      getSession: vi.fn().mockResolvedValue(makeSession('ses_main', 'p1')),
      connectWorkbenchEvents: vi.fn((h: WorkbenchEventHandlers) => {
        handlers = h;
        return () => {};
      }),
    };

    let renders = 0;
    let latestProxy: BotsState | null = null;
    const ConditionalBotConsumer = ({ showStatus }: { showStatus: boolean }) => {
      renders += 1;
      const bots = useBots();
      latestProxy = bots;
      return (
        <span data-testid="cond-bot">
          {showStatus ? (bots.statusBySession.ses_main ?? 'none') : bots.bots.length}
        </span>
      );
    };

    const tree = (showStatus: boolean) => (
      <BotRosterContext.Provider value={{ roster: { sessionIds: new Set(), known: false }, publish: () => {} }}>
        <InstanceAuthorizationContext.Provider
          value={{
            remote: false,
            instanceKind: 'personal',
            instanceRole: null,
            capabilities: { is_instance_owner: true, can_read_instance: true, can_chat: true } as never,
          }}
        >
          <BotsProvider>
            <ConditionalBotConsumer showStatus={showStatus} />
          </BotsProvider>
        </InstanceAuthorizationContext.Provider>
      </BotRosterContext.Provider>
    );

    const { rerender } = render(tree(true));
    await settle();
    expect(screen.getByTestId('cond-bot').textContent).toBe('idle');

    act(() => {
      handlers?.onSessionStatus?.({ session_id: 'ses_main', agent_status: 'running' });
    });
    await settle();
    expect(screen.getByTestId('cond-bot').textContent).toBe('running');

    // Stop reading statusBySession.
    rerender(tree(false));
    await settle();
    expect(screen.getByTestId('cond-bot').textContent).toBe('1');
    const rendersAfterHide = renders;

    // Post-commit read sees live value without subscribing future renders.
    expect(latestProxy?.statusBySession.ses_main).toBe('running');

    act(() => {
      handlers?.onSessionStatus?.({ session_id: 'ses_main', agent_status: 'idle' });
    });
    act(() => {
      handlers?.onSessionStatus?.({ session_id: 'ses_main', agent_status: 'running' });
    });
    await settle();

    expect(renders).toBe(rendersAfterHide);
    expect(latestProxy?.statusBySession.ses_main).toBe('running');
  });

  it('supports direct BotsContext.Provider fallback for useBots', () => {
    const mockBots = {
      statusBySession: { ses_main: 'running' },
    } as unknown as BotsState;

    const Probe = () => {
      const { statusBySession } = useBots();
      return <span data-testid="bots-fallback">{statusBySession.ses_main}</span>;
    };

    render(
      <BotsContext.Provider value={mockBots}>
        <Probe />
      </BotsContext.Provider>,
    );

    expect(screen.getByTestId('bots-fallback').textContent).toBe('running');
  });
});

describe('StatusProvider dedup and visibility-aware polling', () => {
  it('skips consumer re-renders on identical 30s polls and pauses polling while hidden', async () => {
    vi.useFakeTimers();
    let payload: Record<string, unknown> = { state: 'running', pid: 1234 };
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(
      async () => new Response(JSON.stringify(payload), { status: 200 }),
    );

    let renders = 0;
    const Consumer = () => {
      renders += 1;
      const { status } = useStatus();
      return <span data-testid="status-state">{status.state ?? 'unknown'}</span>;
    };

    render(
      <StatusProvider>
        <Consumer />
      </StatusProvider>,
    );
    await settle();
    expect(screen.getByTestId('status-state').textContent).toBe('running');
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const rendersAfterFirstPoll = renders;

    // Two identical 30s polls: fetch runs, consumer does NOT re-render.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000);
    });
    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(renders).toBe(rendersAfterFirstPoll);

    // Hide document: no polls fire for 120s.
    Object.defineProperty(document, 'visibilityState', { value: 'hidden', configurable: true });
    act(() => {
      document.dispatchEvent(new Event('visibilitychange'));
    });
    const callsWhileHidden = fetchMock.mock.calls.length;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(120_000);
    });
    expect(fetchMock).toHaveBeenCalledTimes(callsWhileHidden);

    // Return to visible with a changed status: refreshes once and re-renders consumer.
    payload = { state: 'stopped', pid: 1234 };
    Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true });
    act(() => {
      document.dispatchEvent(new Event('visibilitychange'));
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10);
    });
    expect(screen.getByTestId('status-state').textContent).toBe('stopped');
    expect(renders).toBeGreaterThan(rendersAfterFirstPoll);
  });
});

describe('ApiContext late-subscriber onConnected suppression and scoped cache invalidation', () => {
  it('does not synthesize onConnected when subscribing to an already-connected stream', async () => {
    vi.stubGlobal('EventSource', FakeEventSource as unknown as typeof EventSource);
    const onConnectedFirst = vi.fn();
    const onConnectedLate = vi.fn();
    const onStateLate = vi.fn();

    const First = () => {
      const api = useApi();
      useEffect(() => api.connectWorkbenchEvents({ onConnected: onConnectedFirst }), [api]);
      return null;
    };

    const Late = () => {
      const api = useApi();
      useEffect(
        () => api.connectWorkbenchEvents({ onConnected: onConnectedLate, onConnectionState: onStateLate }),
        [api],
      );
      return null;
    };

    const toastValue = { showToast: () => undefined };
    const { rerender } = render(
      <ToastContext.Provider value={toastValue}>
        <ApiProvider>
          <First />
        </ApiProvider>
      </ToastContext.Provider>,
    );
    await settle();

    // Initial SSE handshake + controller bridge up fires onConnected once on active subscribers.
    act(() => {
      FakeEventSource.instances[0].emit('connected', { sub_id: 1, interval_ms: 15_000 });
      FakeEventSource.instances[0].emit('workbench.events.bridge.status', {
        type: 'workbench.events.bridge.status',
        data: { connected: true },
      });
    });
    await settle();
    expect(onConnectedFirst).toHaveBeenCalledTimes(1);

    // Mounting a late subscriber while already connected reports connection state,
    // NOT a redundant synthetic stream-gap onConnected replay.
    rerender(
      <ToastContext.Provider value={toastValue}>
        <ApiProvider>
          <First />
          <Late />
        </ApiProvider>
      </ToastContext.Provider>,
    );
    await settle();
    expect(onStateLate).toHaveBeenCalledWith('connected');
    expect(onConnectedLate).toHaveBeenCalledTimes(0);

    // A genuine reconnect handshake DOES notify both subscribers.
    act(() => {
      FakeEventSource.instances[0].emit('connected', { sub_id: 2, interval_ms: 15_000 });
    });
    await settle();
    expect(onConnectedFirst).toHaveBeenCalledTimes(2);
    expect(onConnectedLate).toHaveBeenCalledTimes(1);
  });

  it('scopes message.updated/queue.updated to session and turn.*/session.status to session+projects while keeping inbox warm', async () => {
    vi.stubGlobal('EventSource', FakeEventSource as unknown as typeof EventSource);
    const fetchedUrls: string[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        fetchedUrls.push(url);
        if (url.startsWith('/api/inbox')) {
          return Response.json({ sessions: [], next_cursor: null, unread_by_session: {} });
        }
        if (url.startsWith('/api/workbench/projects-bootstrap')) {
          return Response.json({ projects: [], sessions: {} });
        }
        if (url.startsWith('/api/sessions?')) {
          return Response.json({ sessions: [], next_before_id: null });
        }
        return Response.json({ id: 'ses_1', agent_status: 'idle' });
      }),
    );

    let apiHandle!: ReturnType<typeof useApi>;
    const Harness = () => {
      const api = useApi();
      apiHandle = api;
      useEffect(() => api.connectWorkbenchEvents({}), [api]);
      return null;
    };

    render(
      <ToastContext.Provider value={{ showToast: () => undefined }}>
        <ApiProvider>
          <Harness />
        </ApiProvider>
      </ToastContext.Provider>,
    );
    await settle();

    // Seed read cache for session, session list, inbox, and projects-bootstrap.
    fetchedUrls.length = 0;
    await apiHandle.getSession('ses_1');
    await apiHandle.listSessions({ projectId: 'p1', status: 'active', limit: 8 });
    await apiHandle.listInbox({ platform: 'avibe', limit: 30 });
    await apiHandle.getWorkbenchProjectsBootstrap();
    expect(fetchedUrls).toHaveLength(4);

    // message.updated and queue.updated MUST only evict /api/sessions/ses_1,
    // keeping /api/sessions?*, /api/inbox, and /api/workbench/projects-bootstrap warm.
    const source = FakeEventSource.instances[0];
    act(() => {
      source.emit('message.updated', { type: 'message.updated', data: { id: 'm1', session_id: 'ses_1', text: 'chunk' } });
      source.emit('queue.updated', { type: 'queue.updated', data: { session_id: 'ses_1' } });
    });

    fetchedUrls.length = 0;
    await apiHandle.getSession('ses_1');
    await apiHandle.listSessions({ projectId: 'p1', status: 'active', limit: 8 });
    await apiHandle.listInbox({ platform: 'avibe', limit: 30 });
    await apiHandle.getWorkbenchProjectsBootstrap();
    expect(fetchedUrls).toEqual(['/api/sessions/ses_1']);

    // session.status / turn.start / turn.end MUST evict /api/sessions/ses_1, /api/sessions?*,
    // and /api/workbench/projects-bootstrap while keeping /api/inbox warm.
    act(() => {
      source.emit('turn.start', { type: 'turn.start', data: { session_id: 'ses_1' } });
      source.emit('turn.end', { type: 'turn.end', data: { session_id: 'ses_1' } });
      source.emit('session.status', { type: 'session.status', data: { session_id: 'ses_1', agent_status: 'running' } });
    });

    fetchedUrls.length = 0;
    await apiHandle.getSession('ses_1');
    await apiHandle.listSessions({ projectId: 'p1', status: 'active', limit: 8 });
    await apiHandle.listInbox({ platform: 'avibe', limit: 30 });
    await apiHandle.getWorkbenchProjectsBootstrap();
    expect(fetchedUrls).toHaveLength(3);
    expect(fetchedUrls.some((url) => url === '/api/sessions/ses_1')).toBe(true);
    expect(fetchedUrls.some((url) => url.startsWith('/api/sessions?'))).toBe(true);
    expect(fetchedUrls.some((url) => url.startsWith('/api/workbench/projects-bootstrap'))).toBe(true);
    expect(fetchedUrls.some((url) => url.startsWith('/api/inbox'))).toBe(false);

    // Global events (message.new) MUST still invalidate /api/inbox as well.
    act(() => {
      source.emit('message.new', { type: 'message.new', data: { id: 'm2', session_id: 'ses_1', text: 'done' } });
    });

    fetchedUrls.length = 0;
    await apiHandle.listInbox({ platform: 'avibe', limit: 30 });
    await apiHandle.getWorkbenchProjectsBootstrap();
    expect(fetchedUrls).toHaveLength(2);
    expect(fetchedUrls[0]).toContain('/api/inbox');
    expect(fetchedUrls[1]).toContain('/api/workbench/projects-bootstrap');
  });
});
