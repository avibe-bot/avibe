/* @vitest-environment jsdom */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { Link, MemoryRouter, Route, Routes } from 'react-router-dom';

import { ApiContext } from '@/context/apiContextInstance';
import type { ApiContextType, WorkbenchProject } from '@/context/ApiContext';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import {
  WorkbenchProjectsActionsContext,
  WorkbenchProjectsContext,
  type WorkbenchProjectsActions,
  type WorkbenchProjectsTree,
} from '@/context/WorkbenchProjectsContext';
import {
  clearMobileProjectsListSnapshot,
  forgetMobileProjectsListUnlessPreserved,
  readMobileProjectsListSnapshot,
  readTopicsPlaceScroll,
} from '@/lib/mobileProjectsListMemory';
import { OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';
import { TopicListContext, type TopicListStore } from '@/lib/topicList/useTopicList';
import { TopicUnreadContext } from '@/lib/topicList/useTopicUnread';
import type { TopicGroup, TopicPlace, TopicRowData, TopicUnread } from '@/lib/topicList/types';
import { ProjectsPage } from '../ProjectsPage';
import { TopicsPlacePage } from './TopicsPlacePage';

vi.mock('@/context/useUnsavedChangesActionGuard', () => ({
  useUnsavedChangesActionGuard: () => () => ({ runNavigation: (go: () => void) => go() }),
}));
vi.mock('@/context/WorkbenchInboxContext', () => ({
  useWorkbenchInbox: () => ({ unreadBySession: {} }),
}));
vi.mock('../NewProjectDialog', () => ({ NewProjectDialog: () => null }));
vi.mock('../bots/BotStrip', () => ({ BotStrip: () => <div data-testid="bot-strip" /> }));
vi.mock('../ProjectAgentsMdDialog', () => ({ ProjectAgentsMdDialog: () => null }));
vi.mock('../ProjectSettingsDialog', () => ({ ProjectSettingsDialog: () => null }));
vi.mock('../useSessionActions', () => ({ useSessionActions: () => ({ actions: [], archiveDialog: null }) }));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: Record<string, unknown>) => {
      if (key === 'topics.unreadCount') return `${opts?.count} unread`;
      if (key === 'archived.entry') return `Archived ${opts?.count}`;
      return key;
    },
  }),
}));

const PROJ_A: WorkbenchProject = {
  id: 'proj_cedar',
  scope_id: 'avibe::project::proj_cedar',
  display_name: 'Cedar',
  folder_path: '/workspace/cedar',
  created_at: '2026-12-01T00:00:00Z',
  last_active_at: '2026-12-23T09:00:00Z',
  archived: false,
  capabilities: { can_chat: true, has_folder: true },
};

const PROJ_B: WorkbenchProject = {
  id: 'proj_birch',
  scope_id: 'avibe::project::proj_birch',
  display_name: 'Birch',
  folder_path: '/workspace/birch',
  created_at: '2026-12-01T00:00:00Z',
  last_active_at: '2026-12-23T08:00:00Z',
  archived: false,
  capabilities: { can_chat: true, has_folder: true },
};

function makeTopic(id: string, projectId: string | null, index = 0): TopicRowData {
  return {
    id,
    scope_id: projectId ? `avibe::project::${projectId}` : null,
    project_id: projectId,
    title: `Topic ${index} (${id})`,
    agent_id: 'agent_vibey',
    agent_name: 'Vibey',
    agent_backend: 'vibey',
    agent_variant: null,
    model: null,
    reasoning_effort: null,
    status: 'active',
    pinned: false,
    agent_status: 'idle',
    workdir: projectId ? `/workspace/${projectId}` : null,
    native_session_id: `native_${id}`,
    created_at: '2026-12-20T00:00:00Z',
    updated_at: '2026-12-20T00:00:00Z',
    last_active_at: '2026-12-23T08:00:00Z',
    partner: null,
    sentence: { text: `Summary ${index}`, message_id: `m_${id}`, at: '2026-12-23T09:00:00Z' },
    sorted_at: '2026-12-23T09:00:00Z',
    capabilities: { can_chat: true, can_move: true, can_edit: true },
  };
}

function makeActions(): WorkbenchProjectsActions {
  return {
    createSessionForProject: vi.fn().mockResolvedValue(null),
    forkSession: vi.fn().mockResolvedValue(null),
    renameProject: vi.fn().mockResolvedValue(undefined),
    updateProjectDescription: vi.fn().mockResolvedValue(undefined),
    reorderProjects: vi.fn().mockResolvedValue(undefined),
    isReorderingProjects: false,
    setProjectDefaultAgent: vi.fn(),
    isSavingDefaultAgent: () => false,
    archiveProject: vi.fn().mockResolvedValue(undefined),
    renameSession: vi.fn().mockResolvedValue(undefined),
    setSessionPinned: vi.fn().mockResolvedValue(undefined),
    archiveSession: vi.fn().mockResolvedValue(undefined),
    createProject: vi.fn().mockResolvedValue(null),
  };
}

function makeLegacyTree(actions: WorkbenchProjectsActions): WorkbenchProjectsTree {
  return {
    ...actions,
    projects: [PROJ_A],
    projectsLoaded: true,
    projectsError: null,
    refreshProjects: vi.fn().mockResolvedValue(undefined),
    activate: vi.fn(() => () => {}),
    sessionsOf: () => ({ sessions: [], loading: false, loadingMore: false, cursor: null, error: false }),
    expanded: new Set(),
    isExpanded: () => false,
    toggleExpanded: vi.fn(),
    loadMore: vi.fn(),
    reloadSessions: vi.fn(),
    creatingSession: () => false,
  };
}

function makeUnread(counts: {
  byId?: Record<string, number>;
  byPlace?: Record<string, number>;
  beyond?: (place: TopicPlace, shownIds: readonly string[]) => number;
  all?: number;
}): TopicUnread {
  return {
    of: (id) => counts.byId?.[id] ?? 0,
    total: (place) => counts.byPlace?.[place ?? 'root'] ?? 0,
    beyond: (place, shownIds) => (counts.beyond ? counts.beyond(place, shownIds) : 0),
    all: () => counts.all ?? 0,
  };
}

describe('TopicsHome, TopicGroup, and TopicsPlacePage', () => {
  beforeEach(() => {
    clearMobileProjectsListSnapshot();
  });

  afterEach(() => {
    cleanup();
    clearMobileProjectsListSnapshot();
  });

  it('keeps ProjectsPage unchanged when topic_list switch is off (zero topic list activation)', () => {
    const actions = makeActions();
    const legacyTree = makeLegacyTree(actions);
    const topicActivate = vi.fn(() => () => {});
    const topicStore: TopicListStore = {
      projects: [PROJ_A],
      projectsLoaded: true,
      projectsError: null,
      group: () => ({ rows: [], total: 0, hasMore: false, loading: false, loadingMore: false, error: false }),
      isOpen: () => false,
      toggle: vi.fn(),
      loadMore: vi.fn(),
      reload: vi.fn(),
      move: vi.fn().mockResolvedValue('moved'),
      activate: topicActivate,
    };

    render(
      <InstanceAuthorizationContext.Provider
        value={{
          remote: false,
          instanceKind: null,
          instanceRole: 'owner',
          capabilities: OWNER_INSTANCE_CAPABILITIES,
          topicList: false,
        }}
      >
        <WorkbenchProjectsContext.Provider value={legacyTree}>
          <WorkbenchProjectsActionsContext.Provider value={actions}>
            <TopicListContext.Provider value={topicStore}>
              <MemoryRouter initialEntries={['/projects']}>
                <Routes>
                  <Route path="/projects" element={<ProjectsPage />} />
                </Routes>
              </MemoryRouter>
            </TopicListContext.Provider>
          </WorkbenchProjectsActionsContext.Provider>
        </WorkbenchProjectsContext.Provider>
      </InstanceAuthorizationContext.Provider>,
    );

    expect(screen.getByText('projects.title')).toBeTruthy();
    expect(document.querySelector('[data-topics-home]')).toBeNull();
    expect(topicActivate).not.toHaveBeenCalled();
    expect(legacyTree.activate).toHaveBeenCalledTimes(1);
  });

  it('enforces the unread rule across closed/open Projects, 8-row cap, root card, and All N page', () => {
    const actions = makeActions();
    const cedarRows = Array.from({ length: 10 }, (_, i) => makeTopic(`cedar_${i}`, PROJ_A.id, i));
    const birchRows = [makeTopic('birch_0', PROJ_B.id, 0)];
    const loadMore = vi.fn();
    const reload = vi.fn();

    const groups: Record<string, TopicGroup> = {
      root: { rows: [], total: 0, hasMore: false, loading: false, loadingMore: false, error: false },
      [PROJ_A.id]: { rows: cedarRows, total: 14, hasMore: true, loading: false, loadingMore: false, error: false },
      // Closed project still carries cached rows in store; UI must draw NOTHING below it.
      [PROJ_B.id]: { rows: birchRows, total: 1, hasMore: false, loading: false, loadingMore: false, error: false },
    };

    const topicStore: TopicListStore = {
      projects: [PROJ_A, PROJ_B],
      projectsLoaded: true,
      projectsError: null,
      group: (place) => groups[place ?? 'root'],
      isOpen: (id) => id === PROJ_A.id,
      toggle: vi.fn(),
      loadMore,
      reload,
      move: vi.fn().mockResolvedValue('moved'),
    };

    const unread = makeUnread({
      byId: { cedar_0: 2, birch_0: 5 },
      byPlace: { [PROJ_A.id]: 7, [PROJ_B.id]: 5 },
      beyond: (place, shownIds) => {
        if (place === PROJ_A.id) return shownIds.length === 8 ? 5 : 3;
        return 0;
      },
    });

    // Attach a fake scroller to verify scroll memory persists across /topics/:place.
    const scroller = document.createElement('div');
    scroller.id = 'app-shell-scroll';
    document.body.appendChild(scroller);

    try {
      render(
        <InstanceAuthorizationContext.Provider
          value={{
            remote: false,
            instanceKind: null,
            instanceRole: 'owner',
            capabilities: OWNER_INSTANCE_CAPABILITIES,
            topicList: true,
          }}
        >
          <WorkbenchProjectsActionsContext.Provider value={actions}>
            <TopicListContext.Provider value={topicStore}>
              <TopicUnreadContext.Provider value={unread}>
                <MemoryRouter initialEntries={['/projects']}>
                  <Routes>
                    <Route path="/projects" element={<><ProjectsPage /><Link to={`/topics/${PROJ_A.id}`}>kept address</Link></>} />
                    <Route path="/topics/:place" element={<TopicsPlacePage />} />
                    <Route path="/chat/:sessionId" element={<div data-testid="chat-view" />} />
                  </Routes>
                </MemoryRouter>
              </TopicUnreadContext.Provider>
            </TopicListContext.Provider>
          </WorkbenchProjectsActionsContext.Provider>
        </InstanceAuthorizationContext.Provider>,
      );

      // First day: root has 0 topics -> nothing drawn for root.
      expect(document.querySelector('[data-topic-root]')).toBeNull();
      expect(screen.getByText('topics.title')).toBeTruthy();

      // Open Project Cedar: NO unread number on header; 8 rows shown; no number at their end.
      const cedarCard = document.querySelector(`[data-topic-group="${PROJ_A.id}"]`) as HTMLElement;
      const cedarHeader = within(cedarCard).getByRole('button', { expanded: true });
      expect(cedarHeader.querySelector('[data-unread-count]')).toBeNull();
      // Folder drag icon keeps pointer events so `.project-drag-icon` grab cursor stays active.
      expect(cedarHeader.querySelector('.project-drag-icon')?.getAttribute('class')).not.toContain('pointer-events-none');
      expect(cedarCard.querySelectorAll('[data-topic]').length).toBe(8);
      expect(within(cedarCard).getByRole('button', { name: 'projects.loadMore' }).textContent).toBe('projects.loadMore');

      // Closed Project Birch: carries total(5) on header; NOTHING stands below it (even though cached rows exist).
      const birchCard = document.querySelector(`[data-topic-group="${PROJ_B.id}"]`) as HTMLElement;
      const birchHeader = within(birchCard).getByRole('button', { name: /Birch/, expanded: false });
      expect(birchHeader.querySelector('[data-unread-count]')?.textContent).toBe('5');
      expect(birchCard.querySelectorAll('[data-topic]').length).toBe(0);

      // Nothing in the list leads to a place's own page any more; its address still opens it.
      scroller.scrollTop = 240;
      fireEvent.scroll(scroller);
      fireEvent.click(screen.getByText('kept address'));
      forgetMobileProjectsListUnlessPreserved(`/topics/${PROJ_A.id}`);
      expect(readMobileProjectsListSnapshot().scrollTop).toBe(240);

      const page = document.querySelector('[data-topics-page]') as HTMLElement;
      expect(page).toBeTruthy();
      expect(within(page).getByText('Cedar')).toBeTruthy();
      // Shows all 10 loaded rows on the place page.
      expect(page.querySelectorAll('[data-topic]').length).toBe(10);

      // Load more button carries unread.beyond(proj_cedar, 10 ids) = 3 and calls loadMore.
      const loadMoreBtn = within(page).getByRole('button', { name: /projects\.loadMore/ });
      expect(loadMoreBtn.querySelector('[data-unread-count]')?.textContent).toBe('3');
      fireEvent.click(loadMoreBtn);
      expect(loadMore).toHaveBeenCalledWith(PROJ_A.id);

      // Scrolling on `/topics/:place` and opening a topic saves its own scroll position separately from `/projects`.
      scroller.scrollTop = 510;
      fireEvent.scroll(scroller);
      const firstPlaceRow = page.querySelector('[data-topic="cedar_0"]') as HTMLAnchorElement;
      fireEvent.click(firstPlaceRow);
      forgetMobileProjectsListUnlessPreserved('/chat/cedar_0');
      expect(readTopicsPlaceScroll(PROJ_A.id)).toBe(510);
      expect(readMobileProjectsListSnapshot().scrollTop).toBe(240);
    } finally {
      scroller.remove();
    }
  });

  it('retries the whole list with reload(null) when projectsError is set', () => {
    const actions = makeActions();
    const reload = vi.fn();
    const topicStore: TopicListStore = {
      projects: null,
      projectsLoaded: false,
      projectsError: 'network down',
      group: () => ({ rows: null, total: 0, hasMore: false, loading: false, loadingMore: false, error: false }),
      isOpen: () => false,
      toggle: vi.fn(),
      loadMore: vi.fn(),
      reload,
      move: vi.fn().mockResolvedValue('moved'),
    };

    render(
      <InstanceAuthorizationContext.Provider
        value={{
          remote: false,
          instanceKind: null,
          instanceRole: 'owner',
          capabilities: OWNER_INSTANCE_CAPABILITIES,
          topicList: true,
        }}
      >
        <WorkbenchProjectsActionsContext.Provider value={actions}>
          <TopicListContext.Provider value={topicStore}>
            <MemoryRouter initialEntries={['/projects']}>
              <Routes>
                <Route path="/projects" element={<ProjectsPage />} />
              </Routes>
            </MemoryRouter>
          </TopicListContext.Provider>
        </WorkbenchProjectsActionsContext.Provider>
      </InstanceAuthorizationContext.Provider>,
    );

    fireEvent.click(screen.getByRole('button', { name: 'projects.loadFailed' }));
    expect(reload).toHaveBeenCalledWith(null);
  });

  it('redirects /topics/:place to /projects when the switch is off', () => {
    const actions = makeActions();
    const legacyTree = makeLegacyTree(actions);
    const topicActivate = vi.fn(() => () => {});

    render(
      <InstanceAuthorizationContext.Provider
        value={{
          remote: false,
          instanceKind: null,
          instanceRole: 'owner',
          capabilities: OWNER_INSTANCE_CAPABILITIES,
          topicList: false,
        }}
      >
        <WorkbenchProjectsContext.Provider value={legacyTree}>
          <WorkbenchProjectsActionsContext.Provider value={actions}>
            <TopicListContext.Provider
              value={{
                projects: [],
                projectsLoaded: true,
                projectsError: null,
                group: () => ({ rows: [], total: 0, hasMore: false, loading: false, loadingMore: false, error: false }),
                isOpen: () => false,
                toggle: vi.fn(),
                loadMore: vi.fn(),
                reload: vi.fn(),
                move: vi.fn().mockResolvedValue('moved'),
                activate: topicActivate,
              }}
            >
              <MemoryRouter initialEntries={['/topics/proj_cedar']}>
                <Routes>
                  <Route path="/projects" element={<div data-testid="projects-landing" />} />
                  <Route path="/topics/:place" element={<TopicsPlacePage />} />
                </Routes>
              </MemoryRouter>
            </TopicListContext.Provider>
          </WorkbenchProjectsActionsContext.Provider>
        </WorkbenchProjectsContext.Provider>
      </InstanceAuthorizationContext.Provider>,
    );

    expect(screen.getByTestId('projects-landing')).toBeTruthy();
    expect(topicActivate).not.toHaveBeenCalled();
  });

  it('registers the active Project place with useTopicList({ place }) on /topics/:projectId', () => {
    const actions = makeActions();
    const unshow = vi.fn();
    const show = vi.fn(() => unshow);

    const view = render(
      <InstanceAuthorizationContext.Provider
        value={{
          remote: false,
          instanceKind: null,
          instanceRole: 'owner',
          capabilities: OWNER_INSTANCE_CAPABILITIES,
          topicList: true,
        }}
      >
        <WorkbenchProjectsActionsContext.Provider value={actions}>
          <TopicListContext.Provider
            value={{
              projects: [PROJ_A],
              projectsLoaded: true,
              projectsError: null,
              group: () => ({ rows: null, total: 0, hasMore: false, loading: true, loadingMore: false, error: false }),
              isOpen: () => false,
              toggle: vi.fn(),
              loadMore: vi.fn(),
              reload: vi.fn(),
              move: vi.fn().mockResolvedValue('moved'),
              show,
            }}
          >
            <MemoryRouter initialEntries={[`/topics/${PROJ_A.id}`]}>
              <Routes>
                <Route path="/topics/:place" element={<TopicsPlacePage />} />
              </Routes>
            </MemoryRouter>
          </TopicListContext.Provider>
        </WorkbenchProjectsActionsContext.Provider>
      </InstanceAuthorizationContext.Provider>,
    );

    expect(show).toHaveBeenCalledTimes(1);
    expect(show).toHaveBeenCalledWith(PROJ_A.id);
    view.unmount();
    expect(unshow).toHaveBeenCalledTimes(1);
  });

  it('shows a retry button calling reload(null) when the root group fails while projects succeeded', () => {
    const actions = makeActions();
    const reload = vi.fn();
    const topicStore: TopicListStore = {
      projects: [PROJ_A],
      projectsLoaded: true,
      projectsError: null,
      group: (place) =>
        place === null
          ? { rows: [], total: 0, hasMore: false, loading: false, loadingMore: false, error: true }
          : { rows: [], total: 0, hasMore: false, loading: false, loadingMore: false, error: false },
      isOpen: () => false,
      toggle: vi.fn(),
      loadMore: vi.fn(),
      reload,
      move: vi.fn().mockResolvedValue('moved'),
    };

    render(
      <InstanceAuthorizationContext.Provider
        value={{
          remote: false,
          instanceKind: null,
          instanceRole: 'owner',
          capabilities: OWNER_INSTANCE_CAPABILITIES,
          topicList: true,
        }}
      >
        <WorkbenchProjectsActionsContext.Provider value={actions}>
          <TopicListContext.Provider value={topicStore}>
            <MemoryRouter initialEntries={['/projects']}>
              <Routes>
                <Route path="/projects" element={<ProjectsPage />} />
              </Routes>
            </MemoryRouter>
          </TopicListContext.Provider>
        </WorkbenchProjectsActionsContext.Provider>
      </InstanceAuthorizationContext.Provider>,
    );

    fireEvent.click(screen.getByRole('button', { name: 'projects.loadFailed' }));
    expect(reload).toHaveBeenCalledWith(null);
  });

  it('pauses automatic IntersectionObserver pagination after a failed page read until Load more is clicked manually', () => {
    const actions = makeActions();
    const loadMore = vi.fn();
    let observeCb: ((entries: Array<{ isIntersecting: boolean }>) => void) | null = null;
    const OrigIO = window.IntersectionObserver;
    class FakeIO {
      constructor(cb: (entries: Array<{ isIntersecting: boolean }>) => void) {
        observeCb = cb;
      }
      observe() {
        observeCb?.([{ isIntersecting: true }]);
      }
      disconnect() {}
    }
    window.IntersectionObserver = FakeIO as unknown as typeof IntersectionObserver;

    try {
      const rows = [makeTopic('c1', PROJ_A.id, 1)];
      const makeView = (loadingMore: boolean) => (
        <InstanceAuthorizationContext.Provider
          value={{
            remote: false,
            instanceKind: null,
            instanceRole: 'owner',
            capabilities: OWNER_INSTANCE_CAPABILITIES,
            topicList: true,
          }}
        >
          <WorkbenchProjectsActionsContext.Provider value={actions}>
            <TopicListContext.Provider
              value={{
                projects: [PROJ_A],
                projectsLoaded: true,
                projectsError: null,
                group: () => ({ rows, total: 10, hasMore: true, loading: false, loadingMore, error: false }),
                isOpen: () => true,
                toggle: vi.fn(),
                loadMore,
                reload: vi.fn(),
                move: vi.fn().mockResolvedValue('moved'),
              }}
            >
              <MemoryRouter initialEntries={[`/topics/${PROJ_A.id}`]}>
                <Routes>
                  <Route path="/topics/:place" element={<TopicsPlacePage />} />
                </Routes>
              </MemoryRouter>
            </TopicListContext.Provider>
          </WorkbenchProjectsActionsContext.Provider>
        </InstanceAuthorizationContext.Provider>
      );

      // Initial render: sentinel intersects -> auto-triggers loadMore once.
      const view = render(makeView(false));
      expect(loadMore).toHaveBeenCalledTimes(1);

      // Request starts (`loadingMore: true`), then fails (`loadingMore: false` with same row count & `hasMore: true`).
      view.rerender(makeView(true));
      view.rerender(makeView(false));
      // Must NOT auto-retry in an unbounded loop even though sentinel is still visible.
      expect(loadMore).toHaveBeenCalledTimes(1);

      // Clicking Load more manually resumes and retries once.
      fireEvent.click(screen.getByRole('button', { name: /projects\.loadMore/ }));
      expect(loadMore).toHaveBeenCalledTimes(2);
    } finally {
      window.IntersectionObserver = OrigIO;
    }
  });

  it('surfaces projectsError with a whole-list reload(null) retry on /topics/:projectId', () => {
    const actions = makeActions();
    const reload = vi.fn();
    render(
      <InstanceAuthorizationContext.Provider
        value={{
          remote: false,
          instanceKind: null,
          instanceRole: 'owner',
          capabilities: OWNER_INSTANCE_CAPABILITIES,
          topicList: true,
        }}
      >
        <WorkbenchProjectsActionsContext.Provider value={actions}>
          <TopicListContext.Provider
            value={{
              projects: null,
              projectsLoaded: false,
              projectsError: 'network down',
              group: () => ({ rows: null, total: 0, hasMore: false, loading: false, loadingMore: false, error: false }),
              isOpen: () => false,
              toggle: vi.fn(),
              loadMore: vi.fn(),
              reload,
              move: vi.fn().mockResolvedValue('moved'),
            }}
          >
            <MemoryRouter initialEntries={[`/topics/${PROJ_A.id}`]}>
              <Routes>
                <Route path="/topics/:place" element={<TopicsPlacePage />} />
              </Routes>
            </MemoryRouter>
          </TopicListContext.Provider>
        </WorkbenchProjectsActionsContext.Provider>
      </InstanceAuthorizationContext.Provider>,
    );

    fireEvent.click(screen.getByRole('button', { name: 'projects.loadFailed' }));
    expect(reload).toHaveBeenCalledWith(null);
  });

  it('places refresh error below a cached list, keeps header unread when an open Project fails/loads, and avoids premature empty state', () => {
    const actions = makeActions();
    const reload = vi.fn();
    const unread = makeUnread({ byPlace: { [PROJ_A.id]: 7, [PROJ_B.id]: 0 } });

    const view = render(
      <InstanceAuthorizationContext.Provider
        value={{
          remote: false,
          instanceKind: null,
          instanceRole: 'owner',
          capabilities: OWNER_INSTANCE_CAPABILITIES,
          topicList: true,
        }}
      >
        <WorkbenchProjectsActionsContext.Provider value={actions}>
          <TopicListContext.Provider
            value={{
              projects: [PROJ_A, PROJ_B],
              projectsLoaded: false,
              projectsError: 'refresh failed',
              group: (place) => {
                if (place === PROJ_A.id) {
                  return { rows: null, total: 7, hasMore: false, loading: false, loadingMore: false, error: true };
                }
                if (place === PROJ_B.id) {
                  return { rows: null, total: 0, hasMore: false, loading: false, loadingMore: false, error: false };
                }
                return { rows: [], total: 0, hasMore: false, loading: false, loadingMore: false, error: false };
              },
              isOpen: () => true,
              toggle: vi.fn(),
              loadMore: vi.fn(),
              reload,
              move: vi.fn().mockResolvedValue('moved'),
            }}
          >
            <TopicUnreadContext.Provider value={unread}>
              <MemoryRouter initialEntries={['/projects']}>
                <Routes>
                  <Route path="/projects" element={<ProjectsPage />} />
                </Routes>
              </MemoryRouter>
            </TopicUnreadContext.Provider>
          </TopicListContext.Provider>
        </WorkbenchProjectsActionsContext.Provider>
      </InstanceAuthorizationContext.Provider>,
    );

    // 1. Open Project Cedar whose read failed (rows: null, error: true) STILL carries its total unread (7) on header!
    const cedarCard = document.querySelector(`[data-topic-group="${PROJ_A.id}"]`) as HTMLElement;
    const cedarHeader = within(cedarCard).getByRole('button', { name: /Cedar/, expanded: true });
    expect(cedarHeader.querySelector('[data-unread-count]')?.textContent).toBe('7');

    // 2. Open Project Birch with rows: null, loading: false, error: false draws a skeleton (not blank).
    const birchCard = document.querySelector(`[data-topic-group="${PROJ_B.id}"]`) as HTMLElement;
    expect(birchCard.querySelector('[role="status"]')).toBeTruthy();

    // 3. Cached-list refresh error sits AFTER the Project cards (never above the rows!).
    const home = document.querySelector('[data-topics-home]') as HTMLElement;
    const retryButtons = within(home).getAllByRole('button', { name: 'projects.loadFailed' });
    const listErrorBtn = retryButtons[retryButtons.length - 1];
    expect(cedarCard.compareDocumentPosition(listErrorBtn) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();

    // 4. With projects: [] and root still loading (rows: null), do NOT render projects.empty prematurely!
    view.rerender(
      <InstanceAuthorizationContext.Provider
        value={{
          remote: false,
          instanceKind: null,
          instanceRole: 'owner',
          capabilities: OWNER_INSTANCE_CAPABILITIES,
          topicList: true,
        }}
      >
        <WorkbenchProjectsActionsContext.Provider value={actions}>
          <TopicListContext.Provider
            value={{
              projects: [],
              projectsLoaded: true,
              projectsError: null,
              group: () => ({ rows: null, total: 0, hasMore: false, loading: true, loadingMore: false, error: false }),
              isOpen: () => false,
              toggle: vi.fn(),
              loadMore: vi.fn(),
              reload,
              move: vi.fn().mockResolvedValue('moved'),
            }}
          >
            <TopicUnreadContext.Provider value={unread}>
              <MemoryRouter initialEntries={['/projects']}>
                <Routes>
                  <Route path="/projects" element={<ProjectsPage />} />
                </Routes>
              </MemoryRouter>
            </TopicUnreadContext.Provider>
          </TopicListContext.Provider>
        </WorkbenchProjectsActionsContext.Provider>
      </InstanceAuthorizationContext.Provider>,
    );
    expect(screen.queryByText('projects.empty')).toBeNull();
  });

  it('passes #app-shell-scroll as TopicsPlacePage IntersectionObserver root only while the shell scrolls, else null', () => {
    const actions = makeActions();
    const observedOptions: IntersectionObserverInit[] = [];
    const OrigIO = window.IntersectionObserver;
    class FakeIO {
      constructor(_cb: IntersectionObserverCallback, options?: IntersectionObserverInit) {
        observedOptions.push(options ?? {});
      }
      observe() {}
      disconnect() {}
    }
    window.IntersectionObserver = FakeIO as unknown as typeof IntersectionObserver;

    const shell = document.createElement('main');
    shell.id = 'app-shell-scroll';
    document.body.appendChild(shell);

    const mountPlace = () =>
      render(
        <InstanceAuthorizationContext.Provider
          value={{
            remote: false,
            instanceKind: null,
            instanceRole: 'owner',
            capabilities: OWNER_INSTANCE_CAPABILITIES,
            topicList: true,
          }}
        >
          <WorkbenchProjectsActionsContext.Provider value={actions}>
            <TopicListContext.Provider
              value={{
                projects: [PROJ_A],
                projectsLoaded: true,
                projectsError: null,
                group: () => ({
                  rows: [makeTopic('c1', PROJ_A.id, 1)],
                  total: 40,
                  hasMore: true,
                  loading: false,
                  loadingMore: false,
                  error: false,
                }),
                isOpen: () => false,
                toggle: vi.fn(),
                loadMore: vi.fn(),
                reload: vi.fn(),
                move: vi.fn().mockResolvedValue('moved'),
              }}
            >
              <MemoryRouter initialEntries={[`/topics/${PROJ_A.id}`]}>
                <Routes>
                  <Route path="/topics/:place" element={<TopicsPlacePage />} />
                </Routes>
              </MemoryRouter>
            </TopicListContext.Provider>
          </WorkbenchProjectsActionsContext.Provider>
        </InstanceAuthorizationContext.Provider>,
      );

    try {
      shell.style.overflowY = 'visible';
      const desktop = mountPlace();
      expect(observedOptions.at(-1)).toEqual({ root: null, rootMargin: '200px 0px' });
      desktop.unmount();

      observedOptions.length = 0;
      shell.style.overflowY = 'auto';
      const phone = mountPlace();
      expect(observedOptions.at(-1)).toEqual({ root: shell, rootMargin: '200px 0px' });
      phone.unmount();
    } finally {
      shell.remove();
      window.IntersectionObserver = OrigIO;
    }
  });

  it('keeps the confirmed archived count across empty-list transitions during hanging and 500 re-reads', async () => {
    const actions = makeActions();
    let resolvePending: ((value: { items: []; total: number; has_more: boolean }) => void) | null = null;
    const pendingRead = new Promise<{ items: []; total: number; has_more: boolean }>((resolve) => {
      resolvePending = resolve;
    });
    const listArchivedChats = vi
      .fn()
      .mockResolvedValueOnce({ items: [], total: 3, has_more: false })
      .mockReturnValueOnce(pendingRead)
      .mockRejectedValueOnce(new Error('HTTP 500'));
    let onProjectsChanged: (() => void) | undefined;
    const api = {
      listArchivedChats,
      connectWorkbenchEvents: vi.fn((handlers?: { onProjectsChanged?: () => void }) => {
        onProjectsChanged = handlers?.onProjectsChanged;
        return () => {};
      }),
    } as unknown as ApiContextType;

    const makeStore = (rows: TopicRowData[]): TopicListStore => ({
      projects: [],
      projectsLoaded: true,
      projectsError: null,
      group: (place) =>
        place === null
          ? { rows, total: rows.length, hasMore: false, loading: false, loadingMore: false, error: false }
          : { rows: [], total: 0, hasMore: false, loading: false, loadingMore: false, error: false },
      isOpen: () => false,
      toggle: vi.fn(),
      loadMore: vi.fn(),
      reload: vi.fn(),
      move: vi.fn().mockResolvedValue('moved'),
    });

    const unread = makeUnread({});
    const tree = (rows: TopicRowData[]) => (
      <ApiContext.Provider value={api}>
        <InstanceAuthorizationContext.Provider
          value={{
            remote: false,
            instanceKind: null,
            instanceRole: 'owner',
            capabilities: OWNER_INSTANCE_CAPABILITIES,
            topicList: true,
          }}
        >
          <WorkbenchProjectsActionsContext.Provider value={actions}>
            <TopicListContext.Provider value={makeStore(rows)}>
              <TopicUnreadContext.Provider value={unread}>
                <MemoryRouter initialEntries={['/projects']}>
                  <Routes>
                    <Route path="/projects" element={<ProjectsPage />} />
                  </Routes>
                </MemoryRouter>
              </TopicUnreadContext.Provider>
            </TopicListContext.Provider>
          </WorkbenchProjectsActionsContext.Provider>
        </InstanceAuthorizationContext.Provider>
      </ApiContext.Provider>
    );

    const view = render(tree([makeTopic('only_1', null, 0)]));
    await waitFor(() => {
      expect(document.querySelector('[data-archived-entry]')?.textContent).toContain('Archived 3');
    });
    expect(listArchivedChats).toHaveBeenCalledTimes(1);

    // Last root topic ends -> hasVisibleList becomes false with no extra mount read.
    view.rerender(tree([]));
    expect(document.querySelector('[data-archived-entry]')?.textContent).toContain('Archived 3');
    expect(listArchivedChats).toHaveBeenCalledTimes(1);

    // Trigger SSE re-read while it hangs -> stays visible at 3, then updates to 4 when resolved.
    onProjectsChanged?.();
    expect(listArchivedChats).toHaveBeenCalledTimes(2);
    expect(document.querySelector('[data-archived-entry]')?.textContent).toContain('Archived 3');
    resolvePending!({ items: [], total: 4, has_more: false });
    await waitFor(() => {
      expect(document.querySelector('[data-archived-entry]')?.textContent).toContain('Archived 4');
    });

    // First topic arrives into the empty list -> stays visible at 4 with no extra mount read.
    view.rerender(tree([makeTopic('next_1', null, 0)]));
    expect(document.querySelector('[data-archived-entry]')?.textContent).toContain('Archived 4');
    expect(listArchivedChats).toHaveBeenCalledTimes(2);

    // Last topic ends again while the SSE re-read fails with 500 -> retains 4 instead of vanishing.
    view.rerender(tree([]));
    onProjectsChanged?.();
    expect(listArchivedChats).toHaveBeenCalledTimes(3);
    await Promise.resolve();
    expect(document.querySelector('[data-archived-entry]')?.textContent).toContain('Archived 4');

    // First topic arrives back -> still 4 with no extra mount read.
    view.rerender(tree([makeTopic('next_2', null, 0)]));
    expect(document.querySelector('[data-archived-entry]')?.textContent).toContain('Archived 4');
    expect(listArchivedChats).toHaveBeenCalledTimes(3);
  });
});
