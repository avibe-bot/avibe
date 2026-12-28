/* @vitest-environment jsdom */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useParams } from 'react-router-dom';

import { ApiContext } from '@/context/apiContextInstance';
import type { ApiContextType } from '@/context/ApiContext';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import { UnsavedChangesContext } from '@/context/unsavedChangesContext';
import {
  WorkbenchProjectsActionsContext,
  WorkbenchProjectsContext,
  type WorkbenchProjectsActions,
  type WorkbenchProjectsTree,
} from '@/context/WorkbenchProjectsContext';
import { FINGER_HELD_ATTRIBUTE } from '@/lib/fingerHold';
import { OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';
import { TopicListContext, type TopicListStore } from '@/lib/topicList/useTopicList';
import { TopicUnreadContext } from '@/lib/topicList/useTopicUnread';
import type { TopicGroup, TopicPlace, TopicRowData, TopicUnread } from '@/lib/topicList/types';
import { WorkbenchSidebar } from '../WorkbenchSidebar';
import { SidebarTopics } from './SidebarTopics';
import { TOPIC_LONG_PRESS_MS } from './TopicRow';

vi.mock('@/context/WorkbenchInboxContext', () => ({
  useWorkbenchInbox: () => ({
    totalUnread: 0,
    badgeTotal: 0,
    unreadSessions: [],
    inboxSessions: [],
    loading: false,
    feedStatus: 'idle',
    refresh: vi.fn(),
    markRead: vi.fn(),
    unreadBySession: {},
  }),
}));
vi.mock('@/context/PendingVaultRequestsContext', () => ({
  usePendingVaultRequestsList: () => ({ requests: [] }),
}));
vi.mock('@/context/PendingDeviceRequestsContext', () => ({
  usePendingDeviceRequestsList: () => ({ requests: [] }),
}));
vi.mock('../bots/BotStrip', () => ({ BotStrip: () => null }));
vi.mock('../LazyNewProjectDialog', () => ({
  LazyNewProjectDialog: Object.assign(() => null, { preload: vi.fn().mockResolvedValue(undefined) }),
}));
vi.mock('../ProjectAgentsMdDialog', () => ({ ProjectAgentsMdDialog: () => null }));
vi.mock('../ProjectSettingsDialog', () => ({ ProjectSettingsDialog: () => null }));
vi.mock('../useChatPrefetch', () => ({ useChatPrefetch: () => {} }));
vi.mock('@/apps/useAppLaunch', () => ({ useAppLaunch: () => vi.fn() }));
vi.mock('../useSessionActions', () => ({
  useSessionActions: () => ({
    actions: [
      { id: 'rename', label: 'Rename', icon: () => null, onSelect: vi.fn() },
      { id: 'pin', label: 'Pin', icon: () => null, onSelect: vi.fn() },
      { id: 'archive', label: 'Archive', icon: () => null, onSelect: vi.fn() },
    ],
    archiveDialog: null,
  }),
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: Record<string, unknown>) =>
      key === 'archived.entry' ? `Archived ${opts?.count}` : key,
  }),
}));

const PROJ_OAK: WorkbenchProject = {
  id: 'proj_oak',
  scope_id: 'avibe::project::proj_oak',
  display_name: 'Oak',
  folder_path: '/workspace/oak',
  created_at: '2026-12-01T00:00:00Z',
  last_active_at: '2026-12-23T09:00:00Z',
  archived: false,
  capabilities: { can_chat: true, has_folder: true },
};

const PROJ_PINE: WorkbenchProject = {
  id: 'proj_pine',
  scope_id: 'avibe::project::proj_pine',
  display_name: 'Pine',
  folder_path: '/workspace/pine',
  created_at: '2026-12-01T00:00:00Z',
  last_active_at: '2026-12-23T08:00:00Z',
  archived: false,
  capabilities: { can_chat: true, has_folder: true },
};

function makeTopic(id: string, projectId: string | null, index = 0, overrides: Partial<TopicRowData> = {}): TopicRowData {
  return {
    id,
    scope_id: projectId ? `avibe::project::${projectId}` : null,
    project_id: projectId,
    title: `Desk Topic ${index}`,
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
    sentence: { text: `Should never render in sidebar ${index}`, message_id: `m_${id}`, at: '2026-12-23T09:00:00Z' },
    sorted_at: '2026-12-23T09:00:00Z',
    capabilities: { can_chat: true, can_move: true, can_edit: true },
    ...overrides,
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
    projects: [PROJ_OAK],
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

const UNSAVED_CHANGES_OK = {
  setRegistration: () => {},
  authorizeRouteAction: () => ({ runNavigation: (go: () => void) => go() }),
};

const ChatProbe = () => <div data-testid="chat-route">{useParams().sessionId}</div>;

describe('SidebarTopics (desktop sidebar)', () => {
  beforeEach(() => {
    window.localStorage.clear();
  });

  afterEach(() => {
    cleanup();
    window.localStorage.clear();
    vi.useRealTimers();
  });

  it('keeps WorkbenchSidebar identical to master when topic_list switch is off', () => {
    const actions = makeActions();
    const legacyTree = makeLegacyTree(actions);
    const topicActivate = vi.fn(() => () => {});
    const topicStore: TopicListStore = {
      projects: [PROJ_OAK],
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
      <UnsavedChangesContext.Provider value={UNSAVED_CHANGES_OK}>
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
              <MemoryRouter initialEntries={['/']}>
                <WorkbenchSidebar />
              </MemoryRouter>
            </TopicListContext.Provider>
          </WorkbenchProjectsActionsContext.Provider>
        </WorkbenchProjectsContext.Provider>
      </InstanceAuthorizationContext.Provider>
      </UnsavedChangesContext.Provider>,
    );

    expect(screen.getByText('workbench.projectsLabel')).toBeTruthy();
    expect(document.querySelector('[data-sidebar-topics]')).toBeNull();
    expect(topicActivate).not.toHaveBeenCalled();
    expect(legacyTree.activate).toHaveBeenCalledTimes(1);
  });

  it('draws one-line rows without sentence/time, enforces unread counts (open, closed, beyond), stays open, and activates selected row', () => {
    // This browser once folded the section; it cannot be folded any more, so that is not read.
    window.localStorage.setItem('avibe.sidebar.sections.v1', JSON.stringify({ projects: false }));
    const actions = makeActions();
    const legacyTree = makeLegacyTree(actions);
    const oakRows = Array.from({ length: 9 }, (_, i) => makeTopic(`oak_${i}`, PROJ_OAK.id, i));
    const pineRows = [makeTopic('pine_0', PROJ_PINE.id, 0)];
    const onOpenSearch = vi.fn();

    const groups: Record<string, TopicGroup> = {
      root: { rows: [], total: 0, hasMore: false, loading: false, loadingMore: false, error: false },
      [PROJ_OAK.id]: { rows: oakRows, total: 12, hasMore: true, loading: false, loadingMore: false, error: false },
      [PROJ_PINE.id]: { rows: pineRows, total: 1, hasMore: false, loading: false, loadingMore: false, error: false },
    };

    const topicStore: TopicListStore = {
      projects: [PROJ_OAK, PROJ_PINE],
      projectsLoaded: true,
      projectsError: null,
      group: (place) => groups[place ?? 'root'],
      isOpen: (id) => id === PROJ_OAK.id,
      toggle: vi.fn(),
      loadMore: vi.fn(),
      reload: vi.fn(),
      move: vi.fn().mockResolvedValue('moved'),
      activate: vi.fn(() => () => {}),
    };

    const unread = makeUnread({
      byId: { oak_0: 3 },
      byPlace: { [PROJ_OAK.id]: 9, [PROJ_PINE.id]: 4 },
      beyond: (place) => (place === PROJ_OAK.id ? 6 : 0),
      all: 13,
    });

    render(
      <UnsavedChangesContext.Provider value={UNSAVED_CHANGES_OK}>
      <InstanceAuthorizationContext.Provider
        value={{
          remote: false,
          instanceKind: null,
          instanceRole: 'owner',
          capabilities: OWNER_INSTANCE_CAPABILITIES,
          topicList: true,
        }}
      >
        <WorkbenchProjectsContext.Provider value={legacyTree}>
          <WorkbenchProjectsActionsContext.Provider value={actions}>
            <TopicListContext.Provider value={topicStore}>
              <TopicUnreadContext.Provider value={unread}>
                <MemoryRouter initialEntries={['/chat/oak_1']}>
                  <Routes>
                    <Route path="/chat/:sessionId" element={<><WorkbenchSidebar onOpenSearch={onOpenSearch} /><ChatProbe /></>} />
                  </Routes>
                </MemoryRouter>
              </TopicUnreadContext.Provider>
            </TopicListContext.Provider>
          </WorkbenchProjectsActionsContext.Provider>
        </WorkbenchProjectsContext.Provider>
      </InstanceAuthorizationContext.Provider>
      </UnsavedChangesContext.Provider>,
    );

    // Switch on: legacy tree is NOT activated; sidebar topics renders.
    expect(legacyTree.activate).not.toHaveBeenCalled();
    const section = document.querySelector('[data-sidebar-topics]') as HTMLElement;
    expect(section).toBeTruthy();

    // The heading has no unread count and is no control: search and ＋ are its only buttons.
    const heading = section.querySelector('[data-topics-heading]') as HTMLElement;
    expect(heading.querySelector('[data-unread-count]')).toBeNull();

    // First day: empty root draws nothing.
    expect(section.querySelector('[data-topic-root]')).toBeNull();

    // Open Project Oak: no count on Project row; 8 rows shown; no sentence rendered; oak_1 is selected.
    const oakGroup = section.querySelector(`[data-topic-group="${PROJ_OAK.id}"]`) as HTMLElement;
    const oakHeaderRow = oakGroup.firstElementChild as HTMLElement;
    expect(oakHeaderRow.querySelector('[data-unread-count]')).toBeNull();
    // Folder drag icon keeps pointer events so `.project-drag-icon` grab cursor stays active.
    expect(oakHeaderRow.querySelector('.project-drag-icon')?.getAttribute('class')).not.toContain('pointer-events-none');
    expect(oakGroup.querySelectorAll('[data-topic]').length).toBe(8);
    expect(screen.queryByText(/Should never render in sidebar/)).toBeNull();

    const selectedRow = oakGroup.querySelector('[data-topic="oak_1"]') as HTMLElement;
    expect(selectedRow.className).toContain('session-row-selected');

    const unreadRow = oakGroup.querySelector('[data-topic="oak_0"]') as HTMLElement;
    expect(unreadRow.querySelector('[data-unread-count]')?.textContent).toBe('3');

    // The end of a Project's topics: the old list's button, without a number.
    expect(within(oakGroup).getByRole('button', { name: 'workbench.sessionsLoadMore' }).textContent).toBe('workbench.sessionsLoadMore');

    // Closed Project Pine: count 4 on Project row; NOTHING below it.
    const pineGroup = section.querySelector(`[data-topic-group="${PROJ_PINE.id}"]`) as HTMLElement;
    expect(pineGroup.querySelector('[data-unread-count]')?.textContent).toBe('4');
    expect(pineGroup.querySelectorAll('[data-topic]').length).toBe(0);

    expect(within(heading).queryByRole('button', { name: /topics\.title/ })).toBeNull();
    expect(heading.querySelector('[aria-controls="workbench-topic-list"]')).toBeNull();
    expect(heading.querySelectorAll('button')).toHaveLength(2);

    fireEvent.click(within(heading).getByRole('button', { name: 'workbench.search.entry' }));
    expect(onOpenSearch).toHaveBeenCalledTimes(1);
  });

  it('supports right-click, ⋯ button, pin toggle, and touch long-press menu on sidebar rows', () => {
    vi.useFakeTimers();
    const actions = makeActions();
    const onTopicMenu = vi.fn();
    const topic = makeTopic('root_1', null, 0);

    const topicStore: TopicListStore = {
      projects: [],
      projectsLoaded: true,
      projectsError: null,
      group: (place) =>
        place === null
          ? { rows: [topic], total: 1, hasMore: false, loading: false, loadingMore: false, error: false }
          : { rows: [], total: 0, hasMore: false, loading: false, loadingMore: false, error: false },
      isOpen: () => false,
      toggle: vi.fn(),
      loadMore: vi.fn(),
      reload: vi.fn(),
      move: vi.fn().mockResolvedValue('moved'),
    };

    render(
      <UnsavedChangesContext.Provider value={UNSAVED_CHANGES_OK}>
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
            <TopicUnreadContext.Provider value={makeUnread({})}>
              <MemoryRouter initialEntries={['/']}>
                <SidebarTopics onTopicMenu={onTopicMenu} />
              </MemoryRouter>
            </TopicUnreadContext.Provider>
          </TopicListContext.Provider>
        </WorkbenchProjectsActionsContext.Provider>
      </InstanceAuthorizationContext.Provider>
      </UnsavedChangesContext.Provider>,
    );

    const row = document.querySelector('[data-topic="root_1"]') as HTMLElement;
    expect(row).toBeTruthy();

    // Right-click opens popover menu.
    fireEvent.contextMenu(row);
    expect(onTopicMenu).toHaveBeenLastCalledWith(topic, expect.any(HTMLElement), 'popover');

    // Clicking ⋯ opens popover menu (direct pin button is gone; pin lives in the menu).
    fireEvent.click(within(row).getByRole('button', { name: 'workbench.sessionActions' }));
    expect(onTopicMenu).toHaveBeenCalledTimes(2);
    expect(onTopicMenu).toHaveBeenLastCalledWith(topic, expect.any(HTMLElement), 'popover');
    expect(within(row).queryByRole('button', { name: 'workbench.sessionPin' })).toBeNull();

    // Touch long-press (iPad / no-hover) opens sheet menu; a trailing contextmenu must NOT open a second popover.
    const rowButton = row.querySelector('button') as HTMLButtonElement;
    fireEvent.pointerDown(rowButton, { pointerType: 'touch', clientX: 20, clientY: 20 });
    act(() => {
      vi.advanceTimersByTime(TOPIC_LONG_PRESS_MS);
    });
    expect(onTopicMenu).toHaveBeenCalledTimes(3);
    expect(onTopicMenu).toHaveBeenLastCalledWith(topic, row, 'sheet');
    expect(document.documentElement.hasAttribute(FINGER_HELD_ATTRIBUTE)).toBe(true);

    fireEvent.contextMenu(row);
    expect(onTopicMenu).toHaveBeenCalledTimes(3);

    // Next mouse press resets the touch long-press mark so mouse right-click and left-click work on first try!
    fireEvent.pointerDown(rowButton, { pointerType: 'mouse', button: 2 });
    fireEvent.contextMenu(row);
    expect(onTopicMenu).toHaveBeenCalledTimes(4);
    expect(onTopicMenu).toHaveBeenLastCalledWith(topic, expect.any(HTMLElement), 'popover');
  });

  it('keeps number and ⋯ mutually exclusive, draws pinned as a passive mark (not a button), and hides ⋯ on coarse pointers', () => {
    const actions = makeActions();
    const onTopicMenu = vi.fn();
    const pinnedTopic = makeTopic('pin_1', null, 0, { pinned: true });
    const topicStore: TopicListStore = {
      projects: [],
      projectsLoaded: true,
      projectsError: null,
      group: (place) =>
        place === null
          ? { rows: [pinnedTopic], total: 1, hasMore: false, loading: false, loadingMore: false, error: false }
          : { rows: [], total: 0, hasMore: false, loading: false, loadingMore: false, error: false },
      isOpen: () => false,
      toggle: vi.fn(),
      loadMore: vi.fn(),
      reload: vi.fn(),
      move: vi.fn().mockResolvedValue('moved'),
    };
    const unread = makeUnread({ byId: { pin_1: 3 } });

    const renderSidebar = (activeMenuSessionId: string | null) => (
      <UnsavedChangesContext.Provider value={UNSAVED_CHANGES_OK}>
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
                <MemoryRouter initialEntries={['/']}>
                  <SidebarTopics onTopicMenu={onTopicMenu} activeMenuSessionId={activeMenuSessionId} />
                </MemoryRouter>
              </TopicUnreadContext.Provider>
            </TopicListContext.Provider>
          </WorkbenchProjectsActionsContext.Provider>
        </InstanceAuthorizationContext.Provider>
      </UnsavedChangesContext.Provider>
    );

    // 1. Fine pointer at rest: passive pin mark (role="img", NOT a button), unread visible, ⋯ hidden at rest.
    const view = render(renderSidebar(null));
    const row = document.querySelector('[data-topic="pin_1"]') as HTMLElement;
    expect(row.className).toContain('pr-2');
    expect(within(row).getByRole('img', { name: 'workbench.sessionPinned' })).toBeTruthy();
    expect(within(row).queryByRole('button', { name: 'workbench.sessionPin' })).toBeNull();
    expect(within(row).queryByRole('button', { name: 'workbench.sessionUnpin' })).toBeNull();

    const restEnd = row.querySelector('[data-topic-rest-end]') as HTMLElement;
    const ellipsisBtn = within(row).getByRole('button', { name: 'workbench.sessionActions' });
    expect(restEnd.className).toContain('pointer-events-none');
    expect(restEnd.className).toContain('group-hover/sess:opacity-0');
    expect(restEnd.className).not.toContain(' opacity-0');
    expect(ellipsisBtn.className).toContain('opacity-0');
    expect(ellipsisBtn.className).toContain('group-hover/sess:opacity-100');
    expect(ellipsisBtn.className).not.toContain('bg-sidebar');
    // Row with resting pin/unread does NOT apply the title right-edge fade mask.
    expect(row.querySelector('.topic-row-title-hover-fade')).toBeNull();

    // 2. Menu open: ⋯ is visible (opacity-100) while rest marks (number + pin) are visually hidden (opacity-0)
    //    yet the unread count stays in the DOM for screen readers.
    view.rerender(renderSidebar('pin_1'));
    const restEndOpen = row.querySelector('[data-topic-rest-end]') as HTMLElement;
    const ellipsisOpen = within(row).getByRole('button', { name: 'workbench.sessionActions' });
    expect(restEndOpen.className.split(/\s+/)).toContain('opacity-0');
    expect(ellipsisOpen.className.split(/\s+/)).toContain('opacity-100');
    expect(restEndOpen.querySelector('[data-unread-count]')?.textContent).toBe('3');
    view.unmount();

    // Plain row (no pin, no unread) fades its title under ⋯ on fine-pointer hover/focus/open menu;
    // a solo context-edited row puts its badge inside [data-topic-rest-end] to yield to ⋯,
    // while a context-edited row with pin/unread keeps the badge visible outside [data-topic-rest-end].
    const plainTopic = makeTopic('plain_1', null, 1, { pinned: false });
    const editedSoloTopic = makeTopic('edited_solo', null, 2, { pinned: false, context_edited: true });
    const editedUnreadTopic = makeTopic('edited_unread', null, 3, { pinned: false, context_edited: true });
    const plainStore: TopicListStore = {
      ...topicStore,
      group: (place) =>
        place === null
          ? { rows: [plainTopic, editedSoloTopic, editedUnreadTopic], total: 3, hasMore: false, loading: false, loadingMore: false, error: false }
          : { rows: [], total: 0, hasMore: false, loading: false, loadingMore: false, error: false },
    };
    const plainView = render(
      <UnsavedChangesContext.Provider value={UNSAVED_CHANGES_OK}>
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
            <TopicListContext.Provider value={plainStore}>
              <TopicUnreadContext.Provider value={makeUnread({ byId: { edited_unread: 2 } })}>
                <MemoryRouter initialEntries={['/']}>
                  <SidebarTopics onTopicMenu={onTopicMenu} activeMenuSessionId="plain_1" />
                </MemoryRouter>
              </TopicUnreadContext.Provider>
            </TopicListContext.Provider>
          </WorkbenchProjectsActionsContext.Provider>
        </InstanceAuthorizationContext.Provider>
      </UnsavedChangesContext.Provider>,
    );
    const plainRow = document.querySelector('[data-topic="plain_1"]') as HTMLElement;
    const fadedTitle = plainRow.querySelector('.topic-row-title-hover-fade');
    expect(fadedTitle).toBeTruthy();
    expect(fadedTitle?.getAttribute('data-menu-open')).toBe('true');

    const editedSoloRow = document.querySelector('[data-topic="edited_solo"]') as HTMLElement;
    expect(editedSoloRow.querySelector('[data-topic-rest-end] [data-session-context-edited]')).toBeTruthy();
    expect(editedSoloRow.querySelector('.topic-row-title-hover-fade')).toBeNull();

    const editedUnreadRow = document.querySelector('[data-topic="edited_unread"]') as HTMLElement;
    expect(editedUnreadRow.querySelector('[data-session-context-edited]')).toBeTruthy();
    expect(editedUnreadRow.querySelector('[data-topic-rest-end] [data-session-context-edited]')).toBeNull();
    plainView.unmount();

    // 3. Coarse pointer (iPad / touch): no ⋯ button at all; unread count stays visible.
    const origMatchMedia = window.matchMedia;
    window.matchMedia = vi.fn().mockImplementation((query: string) => ({
      matches: query === '(pointer: coarse)' || query === '(hover: none)',
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    }));
    try {
      render(renderSidebar(null));
      const coarseRow = document.querySelector('[data-topic="pin_1"]') as HTMLElement;
      expect(within(coarseRow).queryByRole('button', { name: 'workbench.sessionActions' })).toBeNull();
      const coarseRestEnd = coarseRow.querySelector('[data-topic-rest-end]') as HTMLElement;
      expect(coarseRestEnd.querySelector('[data-unread-count]')?.textContent).toBe('3');
      expect(coarseRestEnd.className).not.toContain('group-hover/sess:opacity-0');
    } finally {
      window.matchMedia = origMatchMedia;
    }
  });

  it('wires TopicRowMenu, TopicPlusMenu, and per-Project + -> /chat/<new> inside WorkbenchSidebar, and places error below loaded list', () => {
    const actions = makeActions();
    const legacyTree = makeLegacyTree(actions);
    const oakRows = [makeTopic('oak_0', PROJ_OAK.id, 0)];

    const topicStore: TopicListStore = {
      projects: [PROJ_OAK, PROJ_PINE],
      projectsLoaded: false,
      projectsError: 'refresh failed',
      group: (place) => {
        if (place === PROJ_OAK.id) {
          return { rows: oakRows, total: 1, hasMore: false, loading: false, loadingMore: false, error: false };
        }
        if (place === PROJ_PINE.id) {
          return { rows: null, total: 5, hasMore: false, loading: false, loadingMore: false, error: true };
        }
        return { rows: [], total: 0, hasMore: false, loading: false, loadingMore: false, error: false };
      },
      isOpen: () => true,
      toggle: vi.fn(),
      loadMore: vi.fn(),
      reload: vi.fn(),
      move: vi.fn().mockResolvedValue('moved'),
      activate: vi.fn(() => () => {}),
    };

    const unread = makeUnread({ byPlace: { [PROJ_PINE.id]: 5 } });

    render(
      <UnsavedChangesContext.Provider value={UNSAVED_CHANGES_OK}>
        <InstanceAuthorizationContext.Provider
          value={{
            remote: false,
            instanceKind: null,
            instanceRole: 'owner',
            capabilities: OWNER_INSTANCE_CAPABILITIES,
            topicList: true,
          }}
        >
          <WorkbenchProjectsContext.Provider value={legacyTree}>
            <WorkbenchProjectsActionsContext.Provider value={actions}>
              <TopicListContext.Provider value={topicStore}>
                <ApiContext.Provider value={{
                  createSession: vi.fn(async (p) => ({ id: 'ses_new_oak', project_id: p.project_id ?? null, visibility: 'foreground', metadata: { opened_empty_by: 'local' } })),
                  discardEmptySession: vi.fn(async () => ({ ok: true, deleted: true })),
                } as unknown as ApiContextType}>
                <TopicUnreadContext.Provider value={unread}>
                  <MemoryRouter initialEntries={['/']}>
                    <Routes>
                      <Route path="/" element={<WorkbenchSidebar />} />
                      <Route path="/chat/:sessionId" element={<div data-testid="new-topic-page">new-topic</div>} />
                    </Routes>
                  </MemoryRouter>
                </TopicUnreadContext.Provider>
                </ApiContext.Provider>
              </TopicListContext.Provider>
            </WorkbenchProjectsActionsContext.Provider>
          </WorkbenchProjectsContext.Provider>
        </InstanceAuthorizationContext.Provider>
      </UnsavedChangesContext.Provider>,
    );

    const section = document.querySelector('[data-sidebar-topics]') as HTMLElement;

    // 1. Open Project Pine whose read failed (rows: null, error: true) keeps its unread total (5) on header.
    const pineGroup = section.querySelector(`[data-topic-group="${PROJ_PINE.id}"]`) as HTMLElement;
    expect(pineGroup.querySelector('[data-unread-count]')?.textContent).toBe('5');

    // 2. Refresh error stands BELOW the Project groups (never above loaded rows).
    const oakGroup = section.querySelector(`[data-topic-group="${PROJ_OAK.id}"]`) as HTMLElement;
    const errorBtn = within(section).getByRole('button', { name: 'workbench.projectsLoadError' });
    expect(oakGroup.compareDocumentPosition(errorBtn) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();

    // 3. Wired TopicRowMenu: clicking ⋯ on oak_0 opens the popover menu with Move to…
    const row = section.querySelector('[data-topic="oak_0"]') as HTMLElement;
    fireEvent.click(within(row).getByRole('button', { name: 'workbench.sessionActions' }));
    expect(screen.getByText('topics.menu.move')).toBeTruthy();

    // 4. Wired TopicPlusMenu in heading + per-Project + navigates to /topics/new.
    expect(section.querySelector('[data-topics-plus]')).toBeTruthy();
    fireEvent.click(within(oakGroup).getByRole('button', { name: 'topics.new.inProject' }));
    expect(screen.getByTestId('new-topic-page')).toBeTruthy();
  });

  it('draws running (mint ping) and failed (still red) state dots on the face in the sidebar', () => {
    const actions = makeActions();
    const runningTopic = makeTopic('run_1', null, 0, { agent_status: 'running' });
    const failedTopic = makeTopic('fail_1', null, 1, { agent_status: 'failed' });

    const topicStore: TopicListStore = {
      projects: [],
      projectsLoaded: true,
      projectsError: null,
      group: (place) =>
        place === null
          ? { rows: [runningTopic, failedTopic], total: 2, hasMore: false, loading: false, loadingMore: false, error: false }
          : { rows: [], total: 0, hasMore: false, loading: false, loadingMore: false, error: false },
      isOpen: () => false,
      toggle: vi.fn(),
      loadMore: vi.fn(),
      reload: vi.fn(),
      move: vi.fn().mockResolvedValue('moved'),
    };

    render(
      <UnsavedChangesContext.Provider value={UNSAVED_CHANGES_OK}>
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
              <TopicUnreadContext.Provider value={makeUnread({})}>
                <MemoryRouter initialEntries={['/']}>
                  <SidebarTopics />
                </MemoryRouter>
              </TopicUnreadContext.Provider>
            </TopicListContext.Provider>
          </WorkbenchProjectsActionsContext.Provider>
        </InstanceAuthorizationContext.Provider>
      </UnsavedChangesContext.Provider>,
    );

    const runRow = document.querySelector('[data-topic="run_1"]') as HTMLElement;
    const failRow = document.querySelector('[data-topic="fail_1"]') as HTMLElement;
    expect(runRow.querySelector('[data-topic-running]')).toBeTruthy();
    expect(runRow.querySelector('[data-topic-running] .animate-ping')).toBeTruthy();
    expect(within(runRow).getByText('workbench.sessionStatus.running')).toBeTruthy();
    expect(failRow.querySelector('[data-topic-failed]')).toBeTruthy();
    expect(failRow.querySelector('[data-topic-failed] .animate-ping')).toBeNull();
    expect(within(failRow).getByText('workbench.sessionStatus.failed')).toBeTruthy();
  });

  it('keeps the confirmed archived count across empty-list transitions during hanging and 500 re-reads in the sidebar', async () => {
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
        <UnsavedChangesContext.Provider value={UNSAVED_CHANGES_OK}>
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
                  <MemoryRouter initialEntries={['/']}>
                    <SidebarTopics />
                  </MemoryRouter>
                </TopicUnreadContext.Provider>
              </TopicListContext.Provider>
            </WorkbenchProjectsActionsContext.Provider>
          </InstanceAuthorizationContext.Provider>
        </UnsavedChangesContext.Provider>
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
