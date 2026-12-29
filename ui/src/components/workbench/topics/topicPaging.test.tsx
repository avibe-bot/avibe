/* @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { useEffect, useState, type ReactNode } from 'react';
import { MemoryRouter, useLocation, useNavigate } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { WorkbenchProject } from '@/context/ApiContext';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import { WorkbenchProjectsActionsContext, type WorkbenchProjectsActions } from '@/context/WorkbenchProjectsContext';
import { OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';
import { clearMobileProjectsListSnapshot } from '@/lib/mobileProjectsListMemory';
import type { TopicGroup, TopicPlace, TopicRowData } from '@/lib/topicList/types';
import { TopicUnreadContext } from '@/lib/topicList/useTopicUnread';
import { TopicListContext, type TopicListStore } from '@/lib/topicList/useTopicList';

import { SidebarTopics } from './SidebarTopics';
import { TopicsHome } from './TopicsHome';

// The end of a place in the one list is the end the list of Projects always had (the owner, 2026-12-25):
// 「加载更多」, eight more in place, and no other page.

vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));
vi.mock('@/context/WorkbenchInboxContext', () => ({ useWorkbenchInbox: () => ({ unreadBySession: {} }) }));
vi.mock('./NewTopicPicker', () => ({ NewTopicPicker: () => null }));
vi.mock('./TopicPlusMenu', () => ({ TopicPlusMenu: () => null }));
vi.mock('../useChatPrefetch', () => ({ useChatPrefetch: () => {} }));
vi.mock('@/apps/useAppLaunch', () => ({ useAppLaunch: () => vi.fn() }));
vi.mock('../ProjectAgentsMdDialog', () => ({ ProjectAgentsMdDialog: () => null }));
vi.mock('../ProjectSettingsDialog', () => ({ ProjectSettingsDialog: () => null }));
vi.mock('../useSessionActions', () => ({ useSessionActions: () => ({ actions: [], archiveDialog: null }) }));

const CEDAR = {
  id: 'proj_cedar', scope_id: 'avibe::project::proj_cedar', name: 'Cedar', display_name: 'Cedar', folder_path: null,
  capabilities: { can_chat: true, can_manage: true },
} as unknown as WorkbenchProject;

const topic = (place: TopicPlace, n: number): TopicRowData => ({
  id: `${place ?? 'root'}_${n}`, title: `${place ?? 'root'} ${n}`, project_id: place, partner: null, pinned: false,
  agent_status: 'idle', sentence: null, sorted_at: `2026-12-23T09:${String(59 - n).padStart(2, '0')}:00Z`,
  capabilities: { can_chat: true, can_move: true, can_edit: true },
}) as unknown as TopicRowData;
const range = (place: TopicPlace, from: number, to: number) => Array.from({ length: to - from }, (_, i) => topic(place, from + i));

const loaded = (place: TopicPlace, count: number, total: number): TopicGroup => ({
  rows: range(place, 0, count), total, hasMore: count < total, loading: false, loadingMore: false, error: false,
});

const loadMore = vi.fn();
type SetGroup = (place: TopicPlace, next: (group: TopicGroup) => TopicGroup) => void;
const probe = { setGroup: (() => {}) as SetGroup, path: '' };

function Store({ groups: first, children }: { groups: Record<string, TopicGroup>; children: ReactNode }) {
  const [groups, setGroups] = useState(first);
  const [open, setOpen] = useState(true);
  const setGroup: SetGroup = (place, next) => setGroups((current) => ({ ...current, [place ?? 'root']: next(current[place ?? 'root']) }));
  const { pathname } = useLocation();
  useEffect(() => { Object.assign(probe, { setGroup, path: pathname }); });
  const store: TopicListStore = {
    projects: [CEDAR], projectsLoaded: true, projectsError: null,
    group: (place) => groups[place ?? 'root'],
    isOpen: () => open,
    toggle: () => setOpen((value) => !value),
    loadMore: (place) => {
      loadMore(place);
      setGroup(place, (group) => ({ ...group, loadingMore: true }));
    },
    reload: vi.fn(),
    move: vi.fn().mockResolvedValue('moved'),
  };
  return <TopicListContext.Provider value={store}>{children}</TopicListContext.Provider>;
}

const mount = (surface: ReactNode, groups: Partial<Record<string, TopicGroup>>, at = '/projects') => render(
  <InstanceAuthorizationContext.Provider
    value={{ remote: false, instanceKind: null, instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES, topicList: true }}
  >
    <WorkbenchProjectsActionsContext.Provider value={{ isReorderingProjects: false } as unknown as WorkbenchProjectsActions}>
      <TopicUnreadContext.Provider value={{ of: () => 0, total: () => 9, beyond: () => 6, all: () => 9 }}>
        <MemoryRouter initialEntries={[at]}>
          <Store groups={{ root: loaded(null, 0, 0), [CEDAR.id]: loaded(CEDAR.id, 0, 0), ...groups }}>{surface}</Store>
        </MemoryRouter>
      </TopicUnreadContext.Provider>
    </WorkbenchProjectsActionsContext.Provider>
  </InstanceAuthorizationContext.Provider>,
);

const shown = (place: TopicPlace) => [...document.querySelectorAll('[data-topic]')]
  .map((row) => row.getAttribute('data-topic')!).filter((id) => id.startsWith(`${place ?? 'root'}_`));
/** What the server sends: thirty more rows at a time, or the few that are left. */
const answer = (place: TopicPlace, total: number) => act(() => probe.setGroup(place, (group) => {
  const count = Math.min(total, (group.rows?.length ?? 0) + 30);
  return { ...group, rows: range(place, 0, count), hasMore: count < total, loadingMore: false };
}));

beforeEach(() => {
  clearMobileProjectsListSnapshot();
  loadMore.mockClear();
});
afterEach(cleanup);

describe.each([
  ['phone', () => <TopicsHome />, 'projects.loadMore'],
  ['sidebar', () => <SidebarTopics onOpenSearch={() => {}} />, 'workbench.sessionsLoadMore'],
])('the end of a place in the one list: %s', (name, surface, label) => {
  const button = () => screen.getByRole('button', { name: label });

  it('brings the next eight in place, one read after the other, until there are no more', () => {
    mount(surface(), { [CEDAR.id]: loaded(CEDAR.id, 8, 45) });
    expect(shown(CEDAR.id)).toHaveLength(8);
    // The words alone: no number of topics, none of unread messages, and no way to another page.
    expect(button().textContent).toBe(label);
    expect(document.querySelector('a[href^="/topics/proj"]')).toBeNull();

    fireEvent.click(button());
    expect(loadMore).toHaveBeenCalledTimes(1);
    expect(loadMore).toHaveBeenCalledWith(CEDAR.id);
    // Two grey rows in its place while the server reads.
    expect(screen.queryByRole('button', { name: label })).toBeNull();
    answer(CEDAR.id, 45);
    expect(shown(CEDAR.id)).toEqual(range(CEDAR.id, 0, 16).map((row) => row.id));

    // These are here already.
    fireEvent.click(button());
    fireEvent.click(button());
    expect(shown(CEDAR.id)).toHaveLength(32);
    expect(loadMore).toHaveBeenCalledTimes(1);
    // Six of the next eight are; the other two come from the server.
    fireEvent.click(button());
    expect(loadMore).toHaveBeenCalledTimes(2);
    answer(CEDAR.id, 45);
    expect(shown(CEDAR.id)).toHaveLength(40);
    fireEvent.click(button());
    expect(shown(CEDAR.id)).toHaveLength(45);
    expect(screen.queryByRole('button', { name: label })).toBeNull();
  });

  it('does the same for the topics without a Project, from eight on', () => {
    mount(surface(), { root: loaded(null, 8, 20) });
    expect(shown(null)).toHaveLength(8);
    fireEvent.click(button());
    answer(null, 20);
    expect(shown(null)).toHaveLength(16);
    fireEvent.click(button());
    expect(shown(null)).toHaveLength(20);
    expect(screen.queryByRole('button', { name: label })).toBeNull();
    expect(probe.path).toBe('/projects');
  });

  it('shows them at once also while the list stands still under his finger, and nothing that came above', () => {
    mount(surface(), { [CEDAR.id]: loaded(CEDAR.id, 38, 45) });
    fireEvent.pointerDown(button(), { pointerType: 'mouse', button: 0 });
    act(() => probe.setGroup(CEDAR.id, (group) => ({ ...group, rows: [{ ...topic(CEDAR.id, 99) }, ...group.rows!] })));
    fireEvent.click(button());
    const now = shown(CEDAR.id);
    expect(now.slice(0, 8)).toEqual(range(CEDAR.id, 0, 8).map((row) => row.id));
    expect(now).toHaveLength(15);
    expect(now).not.toContain(`${CEDAR.id}_99`);
  });

  it(name === 'phone' ? 'starts anew when the Project was folded and is opened again' : 'keeps what he brought in when he folds the Project', () => {
    mount(surface(), { [CEDAR.id]: loaded(CEDAR.id, 38, 45) });
    fireEvent.click(button());
    expect(shown(CEDAR.id)).toHaveLength(16);
    const head = () => within(document.querySelector(`[data-topic-group="${CEDAR.id}"]`) as HTMLElement).getByRole('button', { name: /Cedar/, expanded: undefined });
    fireEvent.click(head());
    expect(shown(CEDAR.id)).toHaveLength(0);
    fireEvent.click(head());
    expect(shown(CEDAR.id)).toHaveLength(name === 'phone' ? 8 : 16);
  });

  it('keeps the button after a read that failed, and asks again at his next tap', () => {
    mount(surface(), { [CEDAR.id]: loaded(CEDAR.id, 8, 45) });
    fireEvent.click(button());
    act(() => probe.setGroup(CEDAR.id, (group) => ({ ...group, loadingMore: false })));
    expect(loadMore).toHaveBeenCalledTimes(1);
    fireEvent.click(button());
    expect(loadMore).toHaveBeenCalledTimes(2);
    answer(CEDAR.id, 45);
    expect(shown(CEDAR.id)).toHaveLength(16);
  });

  it('asks for the next page once a place that was still being read has its first rows', () => {
    mount(surface(), { [CEDAR.id]: { ...loaded(CEDAR.id, 8, 45), loading: true } });
    fireEvent.click(button());
    act(() => probe.setGroup(CEDAR.id, (group) => ({ ...group, loading: false, loadingMore: false })));
    expect(loadMore).toHaveBeenCalledTimes(2);
    answer(CEDAR.id, 45);
    expect(shown(CEDAR.id)).toHaveLength(16);
    expect(loadMore).toHaveBeenCalledTimes(2);
  });
});

it('goes down to the chat he has open in the sidebar, counts on from there, and stays that long', () => {
  let open!: (id: string) => void;
  const Opener = () => {
    const navigate = useNavigate();
    useEffect(() => { open = (id) => navigate(`/chat/${id}`); });
    return null;
  };
  mount(<><SidebarTopics onOpenSearch={() => {}} /><Opener /></>, { [CEDAR.id]: loaded(CEDAR.id, 38, 45) }, `/chat/${CEDAR.id}_30`);
  expect(shown(CEDAR.id)).toHaveLength(31);
  fireEvent.click(screen.getByRole('button', { name: 'workbench.sessionsLoadMore' }));
  expect(loadMore).toHaveBeenCalledTimes(1);
  answer(CEDAR.id, 45);
  expect(shown(CEDAR.id)).toHaveLength(39);
  act(() => open(`${CEDAR.id}_2`));
  expect(shown(CEDAR.id)).toHaveLength(39);
});
