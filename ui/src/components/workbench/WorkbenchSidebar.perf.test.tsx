/* @vitest-environment jsdom */

import { useSyncExternalStore } from 'react';
import { createInstance } from 'i18next';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { WorkbenchProject, WorkbenchSession } from '../../context/ApiContext';
import type { ProjectSessionsState } from '../../context/WorkbenchProjectsContext';

const counters = vi.hoisted(() => ({
  pinActionRendersBySession: new Map<string, number>(),
  totalPinActionRenders: 0,
  sidebarRenders: 0,
  useSessionActionsCalls: 0,
}));

const store = vi.hoisted(() => ({
  projects: [] as WorkbenchProject[],
  sessions: {} as Record<string, ProjectSessionsState>,
  expanded: new Set<string>(),
  unreadBySession: {} as Record<string, number>,
  loadMore: vi.fn(),
  reorderProjects: vi.fn().mockResolvedValue(undefined),
  lastOnReorder: null as null | ((order: string[], expected: string[]) => Promise<void>),
}));

const inboxSub = vi.hoisted(() => ({
  version: 0,
  listeners: new Set<() => void>(),
}));
const notifyInbox = () => {
  inboxSub.version += 1;
  for (const listener of inboxSub.listeners) listener();
};

vi.mock('../../context/WorkbenchInboxContext', () => ({
  useWorkbenchInbox: () => {
    useSyncExternalStore(
      (listener) => {
        inboxSub.listeners.add(listener);
        return () => inboxSub.listeners.delete(listener);
      },
      () => inboxSub.version,
    );
    return {
      totalUnread: Object.values(store.unreadBySession).reduce((a, b) => a + b, 0),
      badgeTotal: 0,
      unreadSessions: 0,
      inboxSessions: [],
      unreadBySession: store.unreadBySession,
      markRead: vi.fn(),
    };
  },
}));

const capabilities = vi.hoisted(() => ({
  can_chat: true,
  can_manage_projects: true,
  can_use_files: true,
  can_use_agents: true,
  can_use_skills: true,
  can_use_vault_secrets: true,
}));

vi.mock('../../context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => ({ capabilities }),
}));

const stableActions = vi.hoisted(() => ({
  renameSession: vi.fn(),
  forkSession: vi.fn(),
  setSessionPinned: vi.fn().mockResolvedValue(undefined),
  archiveSession: vi.fn(),
}));

const stableTreeFns = vi.hoisted(() => ({
  sessionsOf: (id: string): ProjectSessionsState =>
    store.sessions[id] ?? { sessions: null, loading: false, loadingMore: false, cursor: null, error: false },
  isExpanded: (id: string) => store.expanded.has(id),
  toggleExpanded: vi.fn(),
  loadMore: (id: string) => store.loadMore(id),
  creatingSession: () => false,
  createSessionForProject: vi.fn(),
  renameProject: vi.fn(),
  archiveProject: vi.fn(),
  reorderProjects: (order: string[], expected: string[]) => store.reorderProjects(order, expected),
}));

vi.mock('../../context/WorkbenchProjectsContext', () => ({
  useWorkbenchProjectsTree: () => {
    counters.sidebarRenders += 1;
    return {
      projects: store.projects,
      projectsError: null,
      ...stableTreeFns,
      isReorderingProjects: false,
    };
  },
  useWorkbenchProjectsActions: () => stableActions,
}));

vi.mock('../../context/WindowManagerContext', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../context/WindowManagerContext')>()),
  useWindowManager: () => ({ open: vi.fn() }),
}));

vi.mock('../../context/useUnsavedChangesActionGuard', () => ({
  useUnsavedChangesActionGuard: () => (run: () => void) => run,
}));

vi.mock('./useSessionActions', () => ({
  useSessionActions: () => {
    counters.useSessionActionsCalls += 1;
    return { actions: [], archiveDialog: null };
  },
}));

vi.mock('./SessionPinAction', () => ({
  SessionPinAction: ({ pinned, onToggle }: { pinned: boolean; onToggle: () => void }) => {
    counters.totalPinActionRenders += 1;
    return (
      <button type="button" data-testid="pin-action" data-pinned={String(pinned)} onClick={onToggle}>
        pin
      </button>
    );
  },
}));

vi.mock('./SortableProjectList', () => ({
  SortableProjectList: ({
    projects,
    onReorder,
    children,
  }: {
    projects: WorkbenchProject[];
    onReorder: (order: string[], expected: string[]) => Promise<void>;
    children: (project: WorkbenchProject, dragHandle: Record<string, never>) => React.ReactNode;
  }) => {
    store.lastOnReorder = onReorder;
    return <div data-testid="sortable-list">{projects.map((p) => children(p, {}))}</div>;
  },
}));

vi.mock('./ProjectSettingsDialog', () => ({ ProjectSettingsDialog: () => null }));
vi.mock('./ProjectAgentsMdDialog', () => ({ ProjectAgentsMdDialog: () => null }));
vi.mock('./bots/BotStrip', () => ({ BotStrip: () => null }));

import en from '../../i18n/en.json';
import { WorkbenchSidebar } from './WorkbenchSidebar';

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'en',
  fallbackLng: 'en',
  resources: { en: { translation: en } },
  interpolation: { escapeValue: false },
});

const makeProject = (idx: number): WorkbenchProject => ({
  id: `proj_${idx}`,
  scope_id: `avibe::project::proj_${idx}`,
  display_name: `Project ${idx}`,
  folder_path: `/tmp/proj_${idx}`,
  created_at: '2026-11-01T00:00:00Z',
  last_active_at: null,
  archived: false,
  capabilities: { can_chat: true, has_folder: true },
});

const makeSession = (projectId: string, idx: number): WorkbenchSession =>
  ({
    id: `${projectId}_ses_${idx}`,
    scope_id: `avibe::project::${projectId}`,
    project_id: projectId,
    title: `${projectId} Session ${idx}`,
    status: 'active',
    agent_status: 'idle',
    pinned: false,
    last_active_at: '2026-11-01T00:00:00Z',
    updated_at: '2026-11-01T00:00:00Z',
  }) as WorkbenchSession;

const renderSidebar = (initialEntry = '/') => (
  <I18nextProvider i18n={i18n}>
    <MemoryRouter initialEntries={[initialEntry]}>
      <WorkbenchSidebar />
    </MemoryRouter>
  </I18nextProvider>
);

beforeEach(() => {
  window.localStorage.clear();
  counters.pinActionRendersBySession.clear();
  counters.totalPinActionRenders = 0;
  counters.sidebarRenders = 0;
  counters.useSessionActionsCalls = 0;
  store.loadMore.mockClear();
  store.reorderProjects.mockClear();
  store.lastOnReorder = null;
  store.unreadBySession = {};

  // 180 projects; proj_0 has 240 sessions, proj_1 has 120 sessions.
  store.projects = Array.from({ length: 180 }, (_, i) => makeProject(i));
  store.sessions = {
    proj_0: {
      sessions: Array.from({ length: 240 }, (_, i) => makeSession('proj_0', i)),
      loading: false,
      loadingMore: false,
      cursor: 'srv_cursor_0',
      error: false,
    },
    proj_1: {
      sessions: Array.from({ length: 120 }, (_, i) => makeSession('proj_1', i)),
      loading: false,
      loadingMore: false,
      cursor: null,
      error: false,
    },
  };
  store.expanded = new Set(['proj_0', 'proj_1']);
});

afterEach(() => {
  cleanup();
  inboxSub.listeners.clear();
  vi.clearAllMocks();
});

describe('WorkbenchSidebar scale & render isolation', () => {
  it('progressively slices large projects and session lists without triggering useSessionActions on idle rows', () => {
    render(renderSidebar('/'));

    // 180 projects sliced to 60 initially; 240 + 120 sessions sliced to 30 + 30 = 60.
    expect(screen.getAllByTestId('pin-action')).toHaveLength(60);
    expect(screen.queryByText('Project 0')).toBeTruthy();
    expect(screen.queryByText('Project 59')).toBeTruthy();
    expect(screen.queryByText('Project 60')).toBeNull();
    expect(screen.queryByText('proj_0 Session 29')).toBeTruthy();
    expect(screen.queryByText('proj_0 Session 30')).toBeNull();

    // Idle rows never mount useSessionActions (60 rows → 0 hook subscriptions).
    expect(counters.useSessionActionsCalls).toBe(0);

    // Clicking local "Load more" in proj_0 reveals +30 cached sessions without a server fetch.
    const loadMoreButtons = screen.getAllByRole('button', { name: en.workbench.sessionsLoadMore });
    fireEvent.click(loadMoreButtons[0]);
    expect(screen.queryByText('proj_0 Session 59')).toBeTruthy();
    expect(screen.queryByText('proj_0 Session 60')).toBeNull();
    expect(store.loadMore).not.toHaveBeenCalled();
  });

  it('pins deep active sessions in view with a sticky high-water mark (zero snap-back)', () => {
    const view = render(renderSidebar('/chat/proj_0_ses_85'));

    // Active session at index 85 is immediately mounted.
    expect(screen.getByText('proj_0 Session 85')).toBeTruthy();

    // Navigating back to session 0 keeps the revealed high-water mark (no snap-back unmount).
    fireEvent.click(screen.getByText('proj_0 Session 0'));
    expect(screen.getByText('proj_0 Session 85')).toBeTruthy();
    view.unmount();
  });

  it('isolates unread ticks and active chat switches to O(1) session rows instead of all mounted rows', () => {
    const view = render(renderSidebar('/chat/proj_0_ses_1'));
    expect(counters.totalPinActionRenders).toBe(60);

    // 0. React.memo skips unrelated parent re-renders when props are unchanged.
    counters.sidebarRenders = 0;
    counters.totalPinActionRenders = 0;
    view.rerender(renderSidebar('/chat/proj_0_ses_1'));
    expect(counters.sidebarRenders).toBe(0);
    expect(counters.totalPinActionRenders).toBe(0);

    // 1. Unread tick on 1 session in proj_0 must re-render ONLY that 1 row (0 in proj_1, 0 siblings).
    counters.totalPinActionRenders = 0;
    act(() => {
      store.unreadBySession = { proj_0_ses_2: 3 };
      notifyInbox();
    });
    expect(counters.totalPinActionRenders).toBe(1);

    // 2. Switching active session from proj_0_ses_1 → proj_0_ses_2 re-renders ONLY those 2 rows (30× fewer than 60).
    counters.totalPinActionRenders = 0;
    fireEvent.click(screen.getByText('proj_0 Session 2'));
    expect(counters.totalPinActionRenders).toBe(2);
  });

  it('preserves full project ordering when drag-reordering within a progressively sliced project list', async () => {
    render(renderSidebar('/'));
    expect(store.lastOnReorder).not.toBeNull();

    const visibleIds = store.projects.slice(0, 60).map((p) => p.id);
    const reorderedVisible = [visibleIds[1], visibleIds[0], ...visibleIds.slice(2)];
    await store.lastOnReorder!(reorderedVisible, visibleIds);

    expect(store.reorderProjects).toHaveBeenCalledTimes(1);
    const [nextOrder, expectedOrder] = store.reorderProjects.mock.calls[0] as [string[], string[]];
    expect(nextOrder).toHaveLength(180);
    expect(expectedOrder).toHaveLength(180);
    expect(nextOrder[0]).toBe('proj_1');
    expect(nextOrder[1]).toBe('proj_0');
    expect(nextOrder[179]).toBe('proj_179');
  });

  it('keeps the project list IntersectionObserver attached across Projects collapse and expand toggles', () => {
    const observers: Array<{
      cb: IntersectionObserverCallback;
      root: Element | Document | null;
      observed: Element[];
      disconnected: boolean;
    }> = [];
    class MockIntersectionObserver {
      private record: (typeof observers)[number];
      constructor(cb: IntersectionObserverCallback, options?: IntersectionObserverInit) {
        this.record = { cb, root: options?.root ?? null, observed: [], disconnected: false };
        observers.push(this.record);
      }
      observe(el: Element) {
        this.record.observed.push(el);
      }
      unobserve() {}
      disconnect() {
        this.record.disconnected = true;
      }
      takeRecords() {
        return [];
      }
    }
    vi.stubGlobal('IntersectionObserver', MockIntersectionObserver);
    try {
      store.expanded = new Set();
      render(renderSidebar('/'));

      const toggle = screen.getByRole('button', { name: en.workbench.projectsLabel });
      // Collapse and re-expand the Projects section.
      fireEvent.click(toggle);
      expect(screen.queryByText('Project 0')).toBeNull();
      fireEvent.click(toggle);
      expect(screen.getByText('Project 0')).toBeTruthy();
      expect(screen.queryByText('Project 60')).toBeNull();

      // The project-list IntersectionObserver stayed attached to the mounted scroll container & sentinel.
      const active = observers.find((o) => !o.disconnected && o.observed.length > 0);
      expect(active).toBeTruthy();
      expect((active!.root as HTMLElement | null)?.id).toBe('workbench-project-list');

      // Triggering intersection loads the next batch of 60 projects automatically.
      act(() => {
        active!.cb([{ isIntersecting: true } as IntersectionObserverEntry], {} as IntersectionObserver);
      });
      expect(screen.getByText('Project 60')).toBeTruthy();
      expect(screen.getByText('Project 119')).toBeTruthy();
    } finally {
      vi.unstubAllGlobals();
    }
  });
});
