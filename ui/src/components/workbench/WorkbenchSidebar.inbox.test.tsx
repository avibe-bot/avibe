/* @vitest-environment jsdom */

import { useSyncExternalStore } from 'react';
import { createInstance } from 'i18next';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { RouteSurfaceActivityBoundary } from '../RouteSurfaceActivityBoundary';
import { settingsOverlayContinuationState } from '../../lib/settingsOverlay';
import type { TodoItem, VaultRequest } from '../../context/ApiContext';
import { PendingVaultRequestsContext } from '../../context/PendingVaultRequestsContext';
import { INERT_TODOS_CONTEXT, TodosContext } from './todo/TodosContext';
import { TodoStore } from './todo/todoStore';

const inbox = vi.hoisted(() => ({
  unreadLoaded: true,
  totalUnread: 0,
  badgeTotal: 0,
  unreadSessions: 0,
  inboxSessions: [] as unknown[],
  unreadBySession: {} as Record<string, number>,
  markRead: vi.fn(),
  markAllRead: vi.fn(),
  commitMarkAllRead: vi.fn(),
}));
const hookCalls = vi.hoisted(() => ({
  inbox: vi.fn(),
  tree: vi.fn(),
}));
const capabilities = vi.hoisted(() => ({
  is_instance_owner: true,
  can_read_instance: true,
  can_chat: true,
  can_manage_projects: true,
  // Project creation is `can_manage_projects && can_use_files`; both are named so
  // a case can withhold creation alone and still watch Search stay reachable.
  can_use_files: true,
  can_use_agents: true,
  can_use_skills: true,
  can_use_vault_secrets: true,
  can_manage_instance: true,
}));

vi.mock('../../context/WorkbenchInboxContext', () => ({
  useWorkbenchInbox: (options?: { feed?: boolean }) => {
    hookCalls.inbox(options);
    return inbox;
  },
}));
const capabilitiesSub = vi.hoisted(() => ({
  version: 0,
  listeners: new Set<() => void>(),
}));
const notifyCapabilities = () => {
  capabilitiesSub.version += 1;
  for (const listener of capabilitiesSub.listeners) listener();
};

vi.mock('../../context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => {
    useSyncExternalStore(
      (listener) => {
        capabilitiesSub.listeners.add(listener);
        return () => capabilitiesSub.listeners.delete(listener);
      },
      () => capabilitiesSub.version,
    );
    return { capabilities };
  },
}));
vi.mock('../../context/WorkbenchProjectsContext', () => ({
  useWorkbenchProjectsActions: () => ({
    renameProject: vi.fn(),
    archiveProject: vi.fn(),
    reorderProjects: vi.fn(),
    isReorderingProjects: false,
  }),
}));
vi.mock('../../lib/topicList/useTopicList', () => ({
  useTopicList: (options?: { active?: boolean }) => {
    hookCalls.tree(options);
    return {
      projects: [],
      projectsLoaded: true,
      projectsError: null,
      group: () => ({ rows: [], total: 0, hasMore: false, loading: false, loadingMore: false, error: false }),
      isOpen: () => false,
      toggle: vi.fn(),
      loadMore: vi.fn(),
      reload: vi.fn(),
      move: vi.fn(),
    };
  },
}));
vi.mock('../../lib/topicList/useTopicUnread', () => ({
  useTopicUnread: () => ({ of: () => 0, ofGroup: () => 0, beyond: () => 0 }),
}));
vi.mock('../../context/BotsContext', () => ({
  useBots: () => ({
    bots: [],
    loaded: true,
    listed: true,
    botForHandle: () => undefined,
    displayName: () => '',
  }),
}));
vi.mock('../../context/ApiContext', () => ({
  useApi: () => ({
    listArchivedChats: vi.fn().mockResolvedValue({ rows: [], total: 0, next: null }),
  }),
}));
vi.mock('../../context/WindowManagerContext', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../context/WindowManagerContext')>()), useWindowManager: () => ({ open: vi.fn() }) }));
vi.mock('../../context/useUnsavedChangesActionGuard', () => ({
  useUnsavedChangesActionGuard: () => (run: () => void) => run,
}));
// The dialog's own flow is covered elsewhere; here only its completion matters.
vi.mock('./NewProjectDialog', () => ({
  NewProjectDialog: ({ onCreated }: { onCreated: (project: { id: string }) => void }) => (
    <button type="button" onClick={() => onCreated({ id: 'proj_new' })}>
      finish new project
    </button>
  ),
}));

import en from '../../i18n/en.json';
import { LazyNewProjectDialog } from './LazyNewProjectDialog';
import { WorkbenchSidebar } from './WorkbenchSidebar';

// The dialog's code loads on demand; here it is already in, as after the idle prefetch.
beforeAll(async () => { await LazyNewProjectDialog.preload(); });

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'en',
  fallbackLng: 'en',
  resources: { en: { translation: en } },
  interpolation: { escapeValue: false },
});

const sidebarElement = (active = true, onOpenSearch?: () => void) => (
  <I18nextProvider i18n={i18n}>
    <MemoryRouter initialEntries={['/']}>
      <RouteSurfaceActivityBoundary active={active}>
        <WorkbenchSidebar onOpenSearch={onOpenSearch} />
      </RouteSurfaceActivityBoundary>
    </MemoryRouter>
  </I18nextProvider>
);
const renderSidebar = (active = true, onOpenSearch?: () => void) => render(sidebarElement(active, onOpenSearch));

const inboxIcon = () => screen.getByRole('link', { name: (name) => name.startsWith(en.workbench.nav.inbox) }).querySelector('svg')!;

beforeEach(() => {
  // Section open state is remembered per browser; every case starts from a fresh one.
  window.localStorage.clear();
  inbox.unreadLoaded = true;
  inbox.totalUnread = 0;
  inbox.badgeTotal = 0;
  inbox.unreadSessions = 0;
  inbox.inboxSessions = [];
  inbox.unreadBySession = {};
  hookCalls.inbox.mockClear();
  hookCalls.tree.mockClear();
  Object.assign(capabilities, {
    is_instance_owner: true,
    can_read_instance: true,
    can_chat: true,
    can_manage_projects: true,
    can_use_files: true,
    can_use_agents: true,
    can_use_skills: true,
    can_use_vault_secrets: true,
    can_manage_instance: true,
  });
});

afterEach(() => {
  cleanup();
  capabilitiesSub.listeners.clear();
  vi.clearAllMocks();
});

describe('Workbench sidebar inbox counter', () => {
  it('says nothing at all when nothing is unread', () => {
    renderSidebar();

    const link = screen.getByRole('link', { name: en.workbench.nav.inbox });
    // A zero badge is still a badge — an empty inbox draws no attention at all.
    // The entry is the brand row's icon (docs/plans/bots.md D5), so it holds no text.
    expect(link.textContent).toBe('');
    // Cyan is the unread read; at rest the icon is the capability rows' quiet
    // colour, brought to the foreground only on hover.
    expect(inboxIcon().getAttribute('class')).toMatch(/(^| )text-muted( |$)/);
    expect(inboxIcon().getAttribute('class')).toContain('group-hover:text-foreground');
    expect(inboxIcon().getAttribute('class')).not.toContain('text-cyan-ink');
  });

  it('shows the real unread count and colours the icon with it', () => {
    inbox.totalUnread = 7;
    inbox.badgeTotal = 7;
    inbox.unreadSessions = 3;
    inbox.unreadBySession = { ses_a: 4, ses_b: 3 };
    renderSidebar();

    const link = screen.getByRole('link', { name: en.workbench.inbox.navUnread.replace('{{count}}', '7') });
    expect(link.textContent).toBe('7');
    expect(inboxIcon().getAttribute('class')).toContain('text-cyan-ink');
  });

  it('caps the badge instead of widening the icon', () => {
    inbox.totalUnread = 150;
    inbox.badgeTotal = 150;
    renderSidebar();

    expect(screen.getByRole('link', { name: en.workbench.inbox.navUnread.replace('{{count}}', '150') }).textContent).toBe('99+');
  });

  it('counts only categories whose notifications are on', () => {
    // Bot replies are loud, two Session replies are muted (the provider's badgeTotal).
    inbox.totalUnread = 4;
    inbox.badgeTotal = 2;
    renderSidebar();

    const link = screen.getByRole('link', { name: en.workbench.inbox.navUnread.replace('{{count}}', '2') });
    expect(link.textContent).toBe('2');
    expect(inboxIcon().getAttribute('class')).toContain('text-cyan-ink');
  });

  // ui/design: inbox/approvals/desktop. A request blocks an Agent until answered, so it counts
  // whatever the notification switches, and the entry names both what is unread and what waits.
  it('counts the Vault requests waiting on the reader with unread', () => {
    inbox.totalUnread = 4;
    inbox.badgeTotal = 3;
    const waiting = [{ id: 'vrq_a' }, { id: 'vrq_b' }] as VaultRequest[];
    render(
      <PendingVaultRequestsContext.Provider value={{ requests: waiting, refresh: vi.fn(), forget: vi.fn() }}>
        {sidebarElement(true)}
      </PendingVaultRequestsContext.Provider>,
    );

    const name = en.workbench.inbox.navUnreadAndRequests.replace('{{count}}', '3')
      .replace('{{requests}}', en.workbench.inbox.pendingRequestCount_other.replace('{{count}}', '2'));
    expect(screen.getByRole('link', { name }).textContent).toBe('5');
    cleanup();

    // Nothing loud unread: the requests alone still raise the number.
    inbox.badgeTotal = 0;
    render(
      <PendingVaultRequestsContext.Provider value={{ requests: waiting, refresh: vi.fn(), forget: vi.fn() }}>
        {sidebarElement(true)}
      </PendingVaultRequestsContext.Provider>,
    );
    expect(screen.getByRole('link', { name: en.workbench.inbox.navRequests_other.replace('{{count}}', '2') }).textContent).toBe('2');
  });

  it('marks muted unread with a grey dot instead of a number', () => {
    inbox.totalUnread = 5;
    inbox.badgeTotal = 0;
    renderSidebar();

    const link = screen.getByRole('link', { name: en.workbench.inbox.navQuiet });
    // Unread is there to find, but asks for nothing: no number, no cyan.
    expect(link.textContent).toBe('');
    expect(link.querySelector('span[aria-hidden="true"].rounded-full')).toBeTruthy();
    expect(inboxIcon().getAttribute('class')).toContain('text-foreground');
  });

  it('keeps Search in the Topics header, reachable even when project creation is withheld', async () => {
    const user = userEvent.setup();
    const onOpenSearch = vi.fn();
    renderSidebar(true, onOpenSearch);

    expect(screen.getByText(en.topics.title)).toBeTruthy();

    act(() => {
      capabilities.can_use_files = false;
      notifyCapabilities();
    });
    await user.click(screen.getByRole('button', { name: en.workbench.search.entry }));
    expect(onOpenSearch).toHaveBeenCalledOnce();
  });

  it('withdraws feed and tree activation while the retained sidebar is hidden', () => {
    renderSidebar(false);

    expect(hookCalls.inbox).toHaveBeenCalledWith({ feed: false });
    expect(hookCalls.tree).toHaveBeenCalledWith({ active: false });
  });
});

// ui/design: inbox/todo-count/*
describe('Workbench sidebar count of urgent to-dos', () => {
  const todo = (id: string, over: Partial<TodoItem> = {}) => ({ id, message_id: id, session_id: 'ses_main', kind: 'message', at: '2027-01-02T01:00:00Z', hurry: null, answered_at: null, words: null, line: id, ...over }) as unknown as TodoItem;
  const some = (n: number) => Array.from({ length: n }, (_, i) => todo(`m${i}`, { hurry: 'urgent' }));
  const loaded = (todos: TodoItem[]) => {
    const store = new TodoStore();
    store.seed({ todos, todosStatus: 'loaded', todosLoadedOnce: true });
    return store;
  };
  const withTodos = (store: TodoStore) => render(
    <TodosContext.Provider value={{ ...INERT_TODOS_CONTEXT, store }}>{sidebarElement(true)}</TodosContext.Provider>,
  );
  const quiet = () => document.querySelector('[data-inbox-todo-count]')?.textContent ?? null;

  it('shows their number without colour once nothing is unread, and follows each change', () => {
    const store = loaded(some(6));
    withTodos(store);
    expect(screen.getByRole('link', { name: 'Inbox, 6 urgent to-dos' }).textContent).toBe('6');
    expect(quiet()).toBe('6');
    expect(inboxIcon().getAttribute('class')).toMatch(/(^| )text-muted( |$)/);

    // Struck elsewhere: the next answer of the server holds one.
    act(() => store.seed({ todos: some(1) }));
    expect(screen.getByRole('link', { name: 'Inbox, 1 urgent to-do' }).textContent).toBe('1');
    act(() => store.seed({ todos: [] }));
    expect(screen.getByRole('link', { name: 'Inbox' }).textContent).toBe('');
  });

  it('leaves out what is not urgent or is answered, and says all of them in the hover panel', async () => {
    const store = loaded([todo('a'), todo('b', { hurry: 'later' }), todo('e', { kind: 'ending' })]);
    withTodos(store);
    expect(quiet()).toBeNull();
    expect(screen.getByRole('link', { name: 'Inbox' }).textContent).toBe('');
    act(() => store.seed({ todos: [todo('u', { hurry: 'urgent' }), todo('said', { hurry: 'urgent', answered_at: '2027-01-02T02:00:00Z' }), todo('a'), todo('b', { hurry: 'later' })] }));
    expect(quiet()).toBe('1');
    await userEvent.hover(screen.getByRole('link', { name: 'Inbox, 1 urgent to-do' }));
    expect(await screen.findByText('0 unread · 0 total · 3 to-dos')).toBeTruthy();
  });

  it('stops at 99+', () => {
    withTodos(loaded(some(100)));
    expect(quiet()).toBe('99+');
  });

  it.each([
    ['something is unread', () => { inbox.totalUnread = 3; inbox.badgeTotal = 3; }, '3'],
    ['something is unread with its notifications off', () => { inbox.totalUnread = 3; }, ''],
    ['the unread counts have not answered', () => { inbox.unreadLoaded = false; }, ''],
    ['the reader has no to-do tab', () => { capabilities.can_manage_instance = false; }, ''],
  ])('keeps the to-dos off the icon while %s', (_why, set, text) => {
    set();
    withTodos(loaded(some(6)));
    expect(quiet()).toBeNull();
    expect(screen.getByRole('link', { name: (name) => name.startsWith('Inbox') }).textContent).toBe(text);
  });

  it('shows nothing before the to-dos have answered, and the requests that wait before the to-dos', () => {
    const store = new TodoStore();
    store.seed({ todos: some(6), todosStatus: 'loading', todosLoadedOnce: false });
    withTodos(store);
    expect(quiet()).toBeNull();
    cleanup();
    render(
      <PendingVaultRequestsContext.Provider value={{ requests: [{ id: 'vrq_a' }] as VaultRequest[], refresh: vi.fn(), forget: vi.fn() }}>
        <TodosContext.Provider value={{ ...INERT_TODOS_CONTEXT, store: loaded(some(6)) }}>{sidebarElement(true)}</TodosContext.Provider>
      </PendingVaultRequestsContext.Provider>,
    );
    expect(quiet()).toBeNull();
  });
});

describe('Workbench sidebar capability navigation', () => {
  it('can collapse and restore the four capability links in exact order', async () => {
    const user = userEvent.setup();
    const onOpenSearch = vi.fn();
    renderSidebar(true, onOpenSearch);
    const destinations = [
      en.nav.abilities.intelligence,
      en.nav.abilities.contacts,
      en.nav.abilities.skills,
      en.nav.abilities.vaults,
    ];

    const toggle = screen.getByRole('button', { name: en.nav.capabilities });
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    expect(screen.getByRole('link', { name: `${en.appShell.title} ${en.appShell.subtitle}` }).getAttribute('href')).toBe('/');
    expect(screen.getByRole('navigation').id).toBe(toggle.getAttribute('aria-controls'));
    const navLinks = Array.from(screen.getByRole('navigation').querySelectorAll('a'));
    expect(navLinks.map((a) => a.textContent)).toEqual(destinations);
    expect(navLinks.map((a) => a.getAttribute('href'))).toEqual(['/agents', '/contacts', '/skills', '/vaults']);

    await user.click(toggle);
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    for (const name of destinations) expect(screen.queryByRole('link', { name })).toBeNull();
    expect(screen.getByRole('link', { name: en.workbench.nav.inbox })).toBeTruthy();
    expect(screen.getByText(en.topics.title)).toBeTruthy();
    await user.click(screen.getByRole('button', { name: en.workbench.search.entry }));
    expect(onOpenSearch).toHaveBeenCalledOnce();
    expect(toggle.getAttribute('aria-expanded')).toBe('false');

    await user.click(toggle);
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    for (const name of destinations) expect(screen.getByRole('link', { name })).toBeTruthy();
  });

  it('lights Contacts on /harness and /contacts/:handle, Intelligence on /balance/:id, and keeps the background entry lit behind Settings', () => {
    const checkLit = (entry: Parameters<typeof MemoryRouter>[0]['initialEntries'], expectedHref: string) => {
      const view = render(
        <I18nextProvider i18n={i18n}>
          <MemoryRouter initialEntries={entry}>
            <RouteSurfaceActivityBoundary active>
              <WorkbenchSidebar />
            </RouteSurfaceActivityBoundary>
          </MemoryRouter>
        </I18nextProvider>,
      );
      const navLinks = Array.from(screen.getByRole('navigation').querySelectorAll('a'));
      const lit = navLinks.filter((a) => a.getAttribute('aria-current') === 'page').map((a) => a.getAttribute('href'));
      expect(lit).toEqual([expectedHref]);
      view.unmount();
    };

    checkLit(['/harness'], '/contacts');
    checkLit(['/contacts/main'], '/contacts');
    checkLit(['/balance/bal_relay'], '/agents');
    checkLit(
      [{
        pathname: '/settings/models',
        state: settingsOverlayContinuationState({
          pathname: '/agents',
          search: '',
          hash: '',
          state: null,
          key: 'k1',
        }),
      }],
      '/agents',
    );
  });

  it('preserves collapsed navigation across Settings suspension and reactivation', async () => {
    const user = userEvent.setup();
    const { rerender } = renderSidebar();
    await user.click(screen.getByRole('button', { name: en.nav.capabilities }));

    hookCalls.inbox.mockClear();
    rerender(sidebarElement(false));
    expect(hookCalls.inbox).toHaveBeenCalledWith({ feed: false });
    expect(hookCalls.inbox).not.toHaveBeenCalledWith(expect.objectContaining({ feed: true }));
    expect(hookCalls.tree).toHaveBeenLastCalledWith({ active: false });

    hookCalls.inbox.mockClear();
    rerender(sidebarElement(true));
    expect(hookCalls.inbox).toHaveBeenCalledWith({ feed: true });
    expect(hookCalls.tree).toHaveBeenLastCalledWith({ active: true });
    expect(screen.getByRole('button', { name: en.nav.capabilities }).getAttribute('aria-expanded')).toBe('false');
    expect(screen.queryByRole('link', { name: en.nav.abilities.intelligence })).toBeNull();
  });

  it('only restores destinations permitted by the current authorization (viewer sees Intelligence + Contacts)', async () => {
    const user = userEvent.setup();
    capabilities.is_instance_owner = false;
    capabilities.can_chat = false;
    capabilities.can_use_agents = false;
    capabilities.can_use_skills = false;
    capabilities.can_use_vault_secrets = false;
    capabilities.can_read_instance = true;
    renderSidebar();

    const toggle = screen.getByRole('button', { name: en.nav.capabilities });
    await user.click(toggle);
    await user.click(toggle);

    expect(screen.getByRole('link', { name: en.nav.abilities.intelligence })).toBeTruthy();
    expect(screen.getByRole('link', { name: en.nav.abilities.contacts })).toBeTruthy();
    expect(screen.queryByRole('link', { name: en.nav.abilities.skills })).toBeNull();
    expect(screen.queryByRole('link', { name: en.nav.abilities.vaults })).toBeNull();
  });

  it('omits the capability group when no destinations are permitted', () => {
    capabilities.is_instance_owner = false;
    capabilities.can_read_instance = false;
    capabilities.can_chat = false;
    capabilities.can_use_agents = false;
    capabilities.can_use_skills = false;
    capabilities.can_use_vault_secrets = false;
    renderSidebar();

    expect(screen.queryByRole('button', { name: en.nav.capabilities })).toBeNull();
    expect(screen.queryByRole('navigation')).toBeNull();
  });
});

describe('Workbench sidebar isolation', () => {
  it('remembers collapsed capabilities across a reload', async () => {
    const user = userEvent.setup();
    const first = renderSidebar();
    await user.click(screen.getByRole('button', { name: en.nav.capabilities }));
    first.unmount();

    renderSidebar();
    expect(screen.getByRole('button', { name: en.nav.capabilities }).getAttribute('aria-expanded')).toBe('false');
    expect(screen.queryByRole('link', { name: en.nav.abilities.intelligence })).toBeNull();
  });

  it('isolates Inbox hover popover state from WorkbenchSidebar project tree renders', () => {
    renderSidebar();
    const callsBeforeHover = hookCalls.tree.mock.calls.length;
    const inboxTrigger = screen.getByRole('link', { name: en.workbench.nav.inbox }).parentElement!;

    fireEvent.mouseEnter(inboxTrigger);
    expect(screen.getByRole('dialog', { name: en.workbench.inbox.title })).toBeTruthy();
    expect(hookCalls.tree.mock.calls.length).toBe(callsBeforeHover);
  });
});
