// @vitest-environment jsdom
import 'fake-indexeddb/auto';
import React from 'react';
import { createMemoryRouter, RouterProvider } from 'react-router-dom';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.hoisted(() => {
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    value: vi.fn().mockReturnValue({
      matches: false,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    }),
  });
  if (typeof globalThis.EventSource === 'undefined') {
    class StubEventSource extends EventTarget {
      readyState = 1;
      close() {}
    }
    (globalThis as unknown as { EventSource: typeof StubEventSource }).EventSource = StubEventSource;
  }
});

import '@/i18n';
import i18n from '@/i18n';
import { ApiProvider } from '@/context/ApiContext';
import { ApiContext } from '@/context/apiContextInstance';
import type {
  ApiContextType,
  WorkbenchEventHandlers,
  WorkbenchProject,
  WorkbenchSession,
} from '@/context/ApiContext';
import { BotRosterProvider } from '@/context/BotRosterProvider';
import { BotsContext, type BotsState } from '@/context/BotsContext';
import { DockProvider } from '@/context/DockProvider';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import { NotificationPreferencesProvider } from '@/context/NotificationPreferencesProvider';
import { ToastProvider } from '@/context/ToastProvider';
import { UnsavedChangesProvider } from '@/context/UnsavedChangesProvider';
import { WindowManagerProvider } from '@/context/WindowManagerProvider';
import { WorkbenchInboxProvider } from '@/context/WorkbenchInboxProvider';
import { UNSCOPED_SESSIONS_KEY, useWorkbenchProjectsActions, useWorkbenchProjectsTree } from '@/context/WorkbenchProjectsContext';
import { WorkbenchProjectsProvider } from '@/context/WorkbenchProjectsProvider';
import { announceExperimentsChanged } from '@/lib/experimentsChanged';
import { clearLocalSnapshots, forgetLocalSnapshots, setLocalSnapshotPrincipal, writeLocalSnapshot } from '@/lib/localSnapshots';
import { readExpandedProjects, rememberExpandedProjects } from '@/lib/projectExpansionSnapshot';
import { tellTopicListSwitch } from '@/lib/topicList/switchStore';
import { ProjectsPage } from './ProjectsPage';
import { WorkbenchSidebar } from './WorkbenchSidebar';
import { ChatPage } from './ChatPage';
import { DeferredMentionEditor } from './deferredMentionEditor';
import { RedirectNewTopic } from './topics/RedirectNewTopic';
import { ComposerBridgeContext, type ComposeTarget } from '../../context/ComposerBridgeContext';
import { WorkbenchInboxContext, type InboxState } from '../../context/WorkbenchInboxContext';

const makeProject = (id: string, displayName: string): WorkbenchProject => ({
  id,
  scope_id: `avibe::project::${id}`,
  display_name: displayName,
  folder_path: `/tmp/${id}`,
  created_at: '2026-12-20T00:00:00Z',
  last_active_at: '2026-12-24T12:00:00Z',
  archived: false,
  default_agent: null,
  capabilities: { can_chat: true, has_folder: true },
});

const makeSession = (
  id: string,
  title: string,
  overrides: Partial<WorkbenchSession> = {},
): WorkbenchSession => ({
  id,
  scope_id: null,
  project_id: null,
  title,
  agent_id: 'agent_vibey',
  agent_name: 'vibey',
  agent_backend: 'vibey',
  agent_variant: 'vibey',
  model: 'model-alpha',
  reasoning_effort: 'medium',
  status: 'active',
  visibility: 'foreground',
  pinned: false,
  agent_status: 'idle',
  unread: 0,
  workdir: '/tmp/root',
  native_session_id: null,
  created_at: '2026-12-20T00:00:00Z',
  updated_at: '2026-12-24T12:00:00Z',
  last_active_at: '2026-12-24T12:00:00Z',
  metadata: {},
  ...overrides,
});

const FULL_CAPABILITIES = {
  can_chat: true,
  can_manage_projects: true,
  can_manage_instance: true,
  can_manage_workspace: true,
  can_manage_access_members: true,
  can_use_agents: true,
  can_use_skills: true,
  can_use_vault_secrets: true,
  can_use_files: true,
  can_use_apps: true,
  can_read_instance: true,
  is_instance_owner: true,
};

const VIEWER_CAPABILITIES = {
  ...FULL_CAPABILITIES,
  can_chat: false,
  can_manage_projects: false,
  can_manage_instance: false,
  can_manage_workspace: false,
  can_manage_access_members: false,
  is_instance_owner: false,
};

const EMPTY_BOTS: BotsState = {
  bots: [],
  listed: true,
  loading: false,
  error: null,
  canManage: false,
  refresh: async () => {},
  botForHandle: () => undefined,
  botForSession: () => undefined,
  displayName: (b) => b.handle,
};

function makeMockApi(options?: {
  projects?: WorkbenchProject[];
  projectSessions?: Record<string, WorkbenchSession[]>;
  unscopedPages?: Array<{ sessions: WorkbenchSession[]; next_before_id: string | null } | Error>;
  unreadBySession?: Record<string, number>;
}) {
  const handlers: WorkbenchEventHandlers[] = [];
  const projects = options?.projects ?? [makeProject('proj_alpha', '项目甲')];
  const projectSessions = options?.projectSessions ?? {
    proj_alpha: [
      makeSession('ses_proj_1', '项目里的对话', {
        project_id: 'proj_alpha',
        scope_id: 'avibe::project::proj_alpha',
      }),
    ],
  };
  let unscopedCalls = 0;
  const unscopedPages = options?.unscopedPages ?? [
    {
      sessions: [
        makeSession('sesfree0001', '散落的置顶会话', { pinned: true, unread: 3 }),
        makeSession('sesfree0002', '散落的普通会话'),
      ],
      next_before_id: 'sesfree0002',
    },
    {
      sessions: [makeSession('sesfree0003', '更早的散落会话')],
      next_before_id: null,
    },
  ];
  let unreadMap: Record<string, number> = { ...(options?.unreadBySession ?? { sesfree0001: 3, sesproj0001: 2 }) };

  const listSessions = vi.fn(
    async (params?: {
      projectId?: string;
      status?: 'active' | 'archived' | 'all';
      limit?: number;
      beforeId?: string;
      unscoped?: boolean;
      cache?: boolean;
    }) => {
      if (params?.unscoped) {
        if (params.beforeId) {
          const nextPage = unscopedPages[1] ?? { sessions: [], next_before_id: null };
          if (nextPage instanceof Error) throw nextPage;
          return nextPage;
        }
        const idx = Math.min(unscopedCalls, unscopedPages.length - 1);
        unscopedCalls += 1;
        const page = unscopedPages[idx];
        if (page instanceof Error) throw page;
        return page;
      }
      const rows = params?.projectId ? (projectSessions[params.projectId] ?? []) : [];
      return { sessions: rows, next_before_id: null };
    },
  );

  const updateSession = vi.fn(async (sessionId: string, patch: { title?: string; pinned?: boolean }) => {
    const base = makeSession(sessionId, patch.title ?? '散落的普通会话', {
      pinned: patch.pinned ?? false,
    });
    return base;
  });

  const archiveSession = vi.fn(async () => ({ ok: true }));
  const getArchivePreview = vi.fn(async () => ({ tasks: 0, watches: 0, runs: 0, queued: 0 }));

  const api = {
    listProjects: vi.fn(async () => ({ projects })),
    getWorkbenchProjectsBootstrap: vi.fn(async () => ({
      projects,
      sessions: Object.fromEntries(
        Object.entries(projectSessions).map(([pid, rows]) => [pid, { sessions: rows, next_before_id: null }]),
      ),
    })),
    listSessions,
    updateSession,
    archiveSession,
    getArchivePreview,
    listInbox: vi.fn(async () => ({
      sessions: [],
      next_before: null,
      unread_by_session: unreadMap,
    })),
    getInboxUnread: vi.fn(async () => ({ unread_by_session: unreadMap })),
    markSessionRead: vi.fn(async (sessionId: string) => {
      const next = { ...unreadMap };
      delete next[sessionId];
      unreadMap = next;
      return { ok: true, updated: 1, unread_by_session: unreadMap };
    }),
    getNotificationPreferences: vi.fn(async () => ({
      enabled: true,
      bots: true,
      sessions: true,
    })),
    listBots: vi.fn(async () => ({ bots: [] })),
    getTopicList: vi.fn(async () => ({
      projects,
      root: { rows: [], cursor: null, total: 0 },
      groups: {},
    })),
    connectWorkbenchEvents: vi.fn((h: WorkbenchEventHandlers) => {
      handlers.push(h);
      return () => {
        const idx = handlers.indexOf(h);
        if (idx >= 0) handlers.splice(idx, 1);
      };
    }),
    onSessionArchived: vi.fn(() => () => undefined),
    getVersionInfo: vi.fn(async () => ({ current: '3.0.0', latest: null, update_available: false })),
    listPendingVaultRequests: vi.fn(async () => ({ requests: [] })),
    listPendingDeviceRequests: vi.fn(async () => ({ requests: [] })),
    listVibeAgents: vi.fn(async () => ({ agents: [], default_agent_name: null })),
    getWorkbenchPrefs: vi.fn(async () => ({ fast_mode_default: false })),
    setFastModeDefault: vi.fn(async () => undefined),
    getConfig: vi.fn(async () => ({})),
    onConfigChanged: vi.fn(() => () => undefined),
    getDock: vi.fn(async () => ({ items: [], builtins: [] })),
    listInstalledApps: vi.fn(async () => ({ apps: [] })),
  } as unknown as ApiContextType;

  return {
    api,
    handlers,
    listSessions,
    updateSession,
    archiveSession,
    setUnreadMap: (next: Record<string, number>) => {
      unreadMap = next;
    },
    setUnscopedPages: (pages: Array<{ sessions: WorkbenchSession[]; next_before_id: string | null } | Error>) => {
      unscopedPages.length = 0;
      unscopedPages.push(...pages);
      unscopedCalls = 0;
    },
  };
}

function renderWithProviders(
  ui: React.ReactNode,
  api: ApiContextType,
  opts?: {
    capabilities?: typeof FULL_CAPABILITIES;
    topicList?: boolean;
    initialEntry?: string;
  },
) {
  const topicList = opts?.topicList ?? false;
  const router = createMemoryRouter(
    [
      {
        path: '*',
        element: (
          <InstanceAuthorizationContext.Provider
            value={{
              remote: false,
              instanceKind: 'local',
              instanceRole: opts?.capabilities === VIEWER_CAPABILITIES ? 'viewer' : 'owner',
              capabilities: opts?.capabilities ?? FULL_CAPABILITIES,
              readerPrincipal: 'local',
              topicList,
              reviseLatest: false,
              letters: false,
            }}
          >
            <UnsavedChangesProvider>
              <DockProvider>
                <WindowManagerProvider>{ui}</WindowManagerProvider>
              </DockProvider>
            </UnsavedChangesProvider>
          </InstanceAuthorizationContext.Provider>
        ),
      },
    ],
    { initialEntries: [opts?.initialEntry ?? '/projects'] },
  );
  return render(
    <ToastProvider>
      <ApiContext.Provider value={api}>
        <NotificationPreferencesProvider>
          <BotRosterProvider>
            <WorkbenchInboxProvider>
              <WorkbenchProjectsProvider>
                <BotsContext.Provider value={EMPTY_BOTS}>
                  <RouterProvider router={router} />
                </BotsContext.Provider>
              </WorkbenchProjectsProvider>
            </WorkbenchInboxProvider>
          </BotRosterProvider>
        </NotificationPreferencesProvider>
      </ApiContext.Provider>
    </ToastProvider>,
  );
}

describe('Legacy "Not in a Project" (不在项目里的会话) group when topic list is OFF', () => {
  beforeEach(async () => {
    vi.useRealTimers();
    tellTopicListSwitch(false);
    setLocalSnapshotPrincipal('local');
    await clearLocalSnapshots();
    await i18n.changeLanguage('zh');
  });

  afterEach(async () => {
    tellTopicListSwitch(false);
    cleanup();
    vi.restoreAllMocks();
    await clearLocalSnapshots();
  });

  it('renders behind the last Project on desktop sidebar without folder/group-menu/new-session, supports Load more, rename, pin, archive (no move), and aligns unread totals', async () => {
    const mock = makeMockApi();
    renderWithProviders(<WorkbenchSidebar />, mock.api);

    // Group appears behind Project 甲 once unscoped=1 lands.
    const group = await waitFor(() => {
      const el = document.querySelector('[data-unscoped-sessions-group]');
      expect(el).not.toBeNull();
      return el as HTMLElement;
    });
    expect(mock.listSessions).toHaveBeenCalledWith({ unscoped: true, limit: 8, cache: false });

    const listEl = document.getElementById('workbench-project-list')!;
    const projectHeader = within(listEl).getByText('项目甲');
    const unscopedHeader = within(group).getByRole('button', { name: '不在项目里的会话' });
    // Positioned behind the last Project in DOM order.
    expect(projectHeader.compareDocumentPosition(unscopedHeader) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();

    // No project-only controls on the group header (no ⋯, no +, no folder icon, no chevron).
    expect(within(group).queryByLabelText('项目操作')).toBeNull();
    expect(within(group).queryByLabelText('在该项目新建会话')).toBeNull();
    expect(group.querySelector('svg.lucide-folder, svg.lucide-folder-open')).toBeNull();
    expect(unscopedHeader.querySelector('svg.lucide-chevron-down')).toBeNull();
    expect(unscopedHeader.querySelector('svg.lucide-message-square')).not.toBeNull();

    // Folded by default; top Inbox badge includes standalone unread (3 + 2 = 5).
    expect(unscopedHeader.getAttribute('aria-expanded')).toBe('false');
    await waitFor(() => {
      expect(screen.getByLabelText(/5 条未读/)).toBeTruthy();
    });

    // Expanding shows rows, pin/unread marks, Load more; zero extra read needed for page 1.
    fireEvent.click(unscopedHeader);
    expect(unscopedHeader.getAttribute('aria-expanded')).toBe('true');
    await screen.findByText('散落的置顶会话');
    expect(screen.getByText('散落的普通会话')).toBeTruthy();
    expect(within(group).getByText('3')).toBeTruthy();

    // Load more pages with before_id='sesfree0002' and appends page 2.
    fireEvent.click(within(group).getByRole('button', { name: '加载更多' }));
    await waitFor(() => {
      expect(mock.listSessions).toHaveBeenCalledWith({
        unscoped: true,
        limit: 8,
        beforeId: 'sesfree0002',
        cache: false,
      });
    });
    await screen.findByText('更早的散落会话');

    // Open row ⋯ menu: Rename, Pin, Archive present; NO Move action.
    const rowTriggers = within(group).getAllByLabelText('会话操作');
    fireEvent.click(rowTriggers[1]);
    const rowMenu = await screen.findByRole('group', { name: '会话操作' });
    expect(within(rowMenu).getByText('重命名')).toBeTruthy();
    expect(within(rowMenu).getByText('置顶')).toBeTruthy();
    expect(within(rowMenu).getByText(/归档/)).toBeTruthy();
    expect(within(rowMenu).queryByText(/移到|移动/)).toBeNull();

    // Rename works on projectId=null.
    fireEvent.click(within(rowMenu).getByText('重命名'));
    const renameInput = within(group).getByRole('textbox') as HTMLInputElement;
    fireEvent.change(renameInput, { target: { value: '改名后的散落会话' } });
    fireEvent.keyDown(renameInput, { key: 'Enter' });
    await waitFor(() => {
      expect(mock.updateSession).toHaveBeenCalledWith('sesfree0002', { title: '改名后的散落会话' });
    });
    await screen.findByText('改名后的散落会话');

    // Archive drops the row immediately.
    const triggersAfterRename = within(group).getAllByLabelText('会话操作');
    fireEvent.click(triggersAfterRename[1]);
    fireEvent.click(await screen.findByText(/归档/));
    const confirmArchive = await screen.findByRole('button', { name: /永久归档|归档/ });
    fireEvent.click(confirmArchive);
    await waitFor(() => expect(mock.archiveSession).toHaveBeenCalledWith('sesfree0002'));
    await waitFor(() => expect(screen.queryByText('改名后的散落会话')).toBeNull());
  });

  it('renders on phone ProjectsPage behind the last Project with badge, folding, Load more, and remembers open state across remount', async () => {
    const mock = makeMockApi();
    const first = renderWithProviders(<ProjectsPage />, mock.api);

    const group = await waitFor(() => {
      const el = document.querySelector('[data-unscoped-sessions-group]');
      expect(el).not.toBeNull();
      return el as HTMLElement;
    });
    const toggleBtn = within(group).getByRole('button', { name: /不在项目里的会话/ });
    expect(toggleBtn.getAttribute('aria-expanded')).toBe('false');
    // Count badge shows 2+ because next_before_id is set.
    expect(within(group).getByText('2+')).toBeTruthy();
    expect(within(group).queryByLabelText('项目操作')).toBeNull();
    expect(group.querySelector('svg.lucide-folder, svg.lucide-folder-open')).toBeNull();
    expect(toggleBtn.querySelector('svg.lucide-chevron-down')).toBeNull();
    expect(toggleBtn.querySelector('svg.lucide-message-square')).not.toBeNull();

    // Open and persist expansion.
    fireEvent.click(toggleBtn);
    await screen.findByText('散落的置顶会话');
    await waitFor(async () => {
      expect(await readExpandedProjects()).toContain(UNSCOPED_SESSIONS_KEY);
    });

    // Remount remembers the open group without pruning UNSCOPED_SESSIONS_KEY,
    // and NEVER sends UNSCOPED_SESSIONS_KEY to getWorkbenchProjectsBootstrap.
    first.unmount();
    await rememberExpandedProjects([UNSCOPED_SESSIONS_KEY, 'proj_alpha']);
    const mock2 = makeMockApi();
    renderWithProviders(<ProjectsPage />, mock2.api);
    await waitFor(() => {
      const reopened = document.querySelector('[data-unscoped-sessions-group]');
      expect(reopened).not.toBeNull();
      const btn = within(reopened as HTMLElement).getByRole('button', { name: /不在项目里的会话/ });
      expect(btn.getAttribute('aria-expanded')).toBe('true');
    });
    await screen.findByText('散落的置顶会话');
    const bootstrapCalls = (mock2.api.getWorkbenchProjectsBootstrap as ReturnType<typeof vi.fn>).mock.calls;
    for (const [params] of bootstrapCalls) {
      expect(params?.projectIds ?? []).not.toContain(UNSCOPED_SESSIONS_KEY);
    }
  });

  it('hides the group completely when empty or unread, and keeps prior rows on a failed refresh', async () => {
    // 1. Empty answer -> group does not render.
    const emptyMock = makeMockApi({
      unscopedPages: [{ sessions: [], next_before_id: null }],
    });
    const r1 = renderWithProviders(<WorkbenchSidebar />, emptyMock.api);
    await waitFor(() => expect(emptyMock.listSessions).toHaveBeenCalledWith({ unscoped: true, limit: 8, cache: false }));
    expect(document.querySelector('[data-unscoped-sessions-group]')).toBeNull();
    r1.unmount();

    // 2. Failed initial read -> group does not render.
    const failInitMock = makeMockApi({
      unscopedPages: [new Error('network down')],
    });
    const r2 = renderWithProviders(<WorkbenchSidebar />, failInitMock.api);
    await waitFor(() => expect(failInitMock.listSessions).toHaveBeenCalledWith({ unscoped: true, limit: 8, cache: false }));
    expect(document.querySelector('[data-unscoped-sessions-group]')).toBeNull();
    r2.unmount();

    // 3. Initial load succeeds, subsequent refresh fails -> keeps prior rows intact!
    const keepRowsMock = makeMockApi({
      unscopedPages: [
        { sessions: [makeSession('ses_keep', '断网后还在的会话')], next_before_id: null },
        new Error('temporary 503'),
      ],
    });
    renderWithProviders(<WorkbenchSidebar />, keepRowsMock.api);
    const group = await waitFor(() => {
      const el = document.querySelector('[data-unscoped-sessions-group]');
      expect(el).not.toBeNull();
      return el as HTMLElement;
    });
    fireEvent.click(within(group).getByRole('button', { name: '不在项目里的会话' }));
    await screen.findByText('断网后还在的会话');

    // Trigger reconnect refresh that rejects -> row stays on screen.
    await act(async () => {
      keepRowsMock.handlers.forEach((h) => h.onConnected?.());
      await new Promise((r) => setTimeout(r, 200));
    });
    expect(keepRowsMock.listSessions).toHaveBeenCalledTimes(2);
    expect(screen.getByText('断网后还在的会话')).toBeTruthy();
  });

  it('runs zero unscoped reads when topic list is ON or when the reader is a viewer', async () => {
    // 1. Topic list ON -> zero unscoped=1 calls.
    tellTopicListSwitch(true);
    const onMock = makeMockApi();
    const r1 = renderWithProviders(<WorkbenchSidebar />, onMock.api, { topicList: true });
    await act(async () => {
      await new Promise((r) => setTimeout(r, 50));
      onMock.handlers.forEach((h) => {
        h.onSessionActivity?.({ session_id: 'ses_x', scope_id: null, event: 'created' });
        h.onInboxUnreadChanged?.({ session_id: 'ses_x', unread: 1 });
        h.onConnected?.();
      });
      announceExperimentsChanged();
      await new Promise((r) => setTimeout(r, 200));
    });
    expect(onMock.listSessions.mock.calls.filter(([p]) => p?.unscoped)).toHaveLength(0);
    expect(document.querySelector('[data-unscoped-sessions-group]')).toBeNull();
    r1.unmount();

    // 2. Viewer with topic list OFF -> zero unscoped=1 calls.
    tellTopicListSwitch(false);
    const viewerMock = makeMockApi();
    renderWithProviders(<WorkbenchSidebar />, viewerMock.api, { capabilities: VIEWER_CAPABILITIES });
    await act(async () => {
      await new Promise((r) => setTimeout(r, 50));
    });
    expect(viewerMock.listSessions.mock.calls.filter(([p]) => p?.unscoped)).toHaveLength(0);
    expect(document.querySelector('[data-unscoped-sessions-group]')).toBeNull();
  });

  it('gathers SSE triggers cleanly and ignores scoped created/restored, non-group archived, partner sessions, and unread events', async () => {
    const mock = makeMockApi({
      unscopedPages: [
        { sessions: [makeSession('sesu10001', '第一条')], next_before_id: null },
        { sessions: [makeSession('sesu10001', '第一条'), makeSession('sesu20002', '新来的')], next_before_id: null },
        { sessions: [makeSession('sesu20002', '新来的')], next_before_id: null },
      ],
    });
    renderWithProviders(<WorkbenchSidebar />, mock.api);
    const group = await waitFor(() => {
      const el = document.querySelector('[data-unscoped-sessions-group]');
      expect(el).not.toBeNull();
      return el as HTMLElement;
    });
    fireEvent.click(within(group).getByRole('button', { name: '不在项目里的会话' }));
    await screen.findByText('第一条');
    expect(mock.listSessions.mock.calls.filter(([p]) => p?.unscoped)).toHaveLength(1);

    // Point 4: scoped created/restored, archived outside group, partner session/topic,
    // and inbox.unread.changed MUST NOT trigger any unscoped=1 read.
    await act(async () => {
      mock.handlers.forEach((h) => {
        h.onSessionActivity?.({ session_id: 'sesproj0001', scope_id: 'avibe::project::proj_alpha', event: 'created' });
        h.onSessionActivity?.({ session_id: 'sesproj0002', scope_id: 'avibe::project::proj_alpha', event: 'restored' });
        h.onSessionActivity?.({ session_id: 'sesother0001', scope_id: null, event: 'archived' });
        h.onSessionActivity?.({ session_id: 'ses_main', scope_id: null, event: 'created' });
        h.onSessionActivity?.({ session_id: 'top12345', scope_id: null, event: 'created', visibility: 'topic' });
        h.onInboxUnreadChanged?.({ session_id: 'sesu10001', unread: 2 });
      });
      await new Promise((r) => setTimeout(r, 220));
    });
    expect(mock.listSessions.mock.calls.filter(([p]) => p?.unscoped)).toHaveLength(1);

    // Burst of valid triggers in the same tick -> coalesced into ONE unscoped=1 read.
    await act(async () => {
      mock.handlers.forEach((h) => {
        h.onSessionActivity?.({ session_id: 'sesu20002', scope_id: null, event: 'created' });
        h.onSessionActivity?.({ session_id: 'sesu20002', scope_id: null, event: 'restored' });
        h.onConnected?.();
      });
      announceExperimentsChanged();
      await new Promise((r) => setTimeout(r, 220));
    });
    expect(mock.listSessions.mock.calls.filter(([p]) => p?.unscoped)).toHaveLength(2);
    await screen.findByText('新来的');

    // Member session moves into a Project (non-null scope_id for sesu10001 currently in group) -> triggers refresh.
    await act(async () => {
      mock.handlers.forEach((h) => {
        h.onSessionActivity?.({
          session_id: 'sesu10001',
          scope_id: 'avibe::project::proj_alpha',
          event: 'updated',
        });
      });
      await new Promise((r) => setTimeout(r, 220));
    });
    expect(mock.listSessions.mock.calls.filter(([p]) => p?.unscoped)).toHaveLength(3);
    await waitFor(() => expect(screen.queryByText('第一条')).toBeNull());
    expect(screen.getByText('新来的')).toBeTruthy();
  });

  it('Point 1: ignores older server answers carrying Project rows without unread (no group, no cursor)', async () => {
    const legacyRow = { ...makeSession('ses_legacy_proj', '旧服务端返回的项目会话', { project_id: 'proj_alpha', scope_id: 'avibe::project::proj_alpha' }) };
    delete (legacyRow as Partial<WorkbenchSession>).unread;
    const mock = makeMockApi({
      unscopedPages: [{ sessions: [legacyRow], next_before_id: 'ses_legacy_proj' }],
    });
    renderWithProviders(<WorkbenchSidebar />, mock.api);
    await waitFor(() => expect(mock.listSessions).toHaveBeenCalledWith({ unscoped: true, limit: 8, cache: false }));
    await screen.findByText('项目甲');
    expect(document.querySelector('[data-unscoped-sessions-group]')).toBeNull();
  });

  it('Point 2: keeps actions consumers stable across unscoped reads, skips redundant state updates, and preserves cold-start snapshot paint', async () => {
    const storedProject = makeProject('proj_snap', '快照项目');
    await writeLocalSnapshot('projects:bootstrap', 1, { projects: [storedProject] });

    let resolveBootstrap!: (val: { projects: WorkbenchProject[]; sessions: Record<string, never> }) => void;
    const mock = makeMockApi({
      projects: [storedProject],
      unscopedPages: [
        { sessions: [makeSession('ses_stable', '稳定会话', { unread: 0 })], next_before_id: null },
        { sessions: [makeSession('ses_stable', '稳定会话', { unread: 0 })], next_before_id: null },
      ],
    });
    (mock.api.getWorkbenchProjectsBootstrap as ReturnType<typeof vi.fn>).mockImplementation(
      () => new Promise((resolve) => { resolveBootstrap = resolve; }),
    );

    let actionsRenders = 0;
    let treeRendersAfterFirstLoad = 0;
    let firstLoaded = false;

    const ActionsSpy = () => {
      actionsRenders += 1;
      useWorkbenchProjectsActions();
      return null;
    };

    const TreeSpy = () => {
      const tree = useWorkbenchProjectsTree();
      const { activateUnscoped } = tree;
      React.useEffect(() => activateUnscoped?.(), [activateUnscoped]);
      const rows = tree.sessionsOf(UNSCOPED_SESSIONS_KEY).sessions;
      if (firstLoaded) treeRendersAfterFirstLoad += 1;
      return (
        <div>
          <span data-testid="snap-projects">{(tree.projects ?? []).map((p) => p.display_name).join(',')}</span>
          <span data-testid="snap-unscoped">{(rows ?? []).map((r) => r.title).join(',')}</span>
        </div>
      );
    };

    renderWithProviders(
      <>
        <ActionsSpy />
        <TreeSpy />
      </>,
      mock.api,
    );

    // Cold-start stored snapshot paints even while bootstrap is still pending and unscoped lands!
    await waitFor(() => expect(screen.getByTestId('snap-projects').textContent).toBe('快照项目'));
    await waitFor(() => expect(screen.getByTestId('snap-unscoped').textContent).toBe('稳定会话'));
    expect(actionsRenders).toBe(1);

    // Identical re-read produces ZERO actions re-renders AND ZERO tree re-renders!
    firstLoaded = true;
    await act(async () => {
      mock.handlers.forEach((h) => h.onConnected?.());
      await new Promise((r) => setTimeout(r, 220));
    });
    expect(mock.listSessions.mock.calls.filter(([p]) => p?.unscoped)).toHaveLength(2);
    expect(actionsRenders).toBe(1);
    expect(treeRendersAfterFirstLoad).toBe(0);

    await act(async () => {
      resolveBootstrap({ projects: [storedProject], sessions: {} });
    });
  });

  it('Point 3: re-reads on re-activation (leaving and coming back) keeping loaded length and picking up new rows', async () => {
    const page1 = [
      makeSession('ses_a1', '第一页甲'),
      makeSession('ses_a2', '第一页乙'),
    ];
    const page2 = [makeSession('ses_a3', '第二页丙')];
    const refreshed = [
      makeSession('ses_a0', '离开期间新来的'),
      ...page1,
      ...page2,
    ];
    let refreshCount = 0;
    const mock = makeMockApi();
    mock.listSessions.mockImplementation(async (params) => {
      if (params?.unscoped) {
        if (params.beforeId === 'ses_a2') {
          return { sessions: page2, next_before_id: null };
        }
        refreshCount += 1;
        if (refreshCount === 1) return { sessions: page1, next_before_id: 'ses_a2' };
        return { sessions: refreshed, next_before_id: null };
      }
      return { sessions: [], next_before_id: null };
    });

    const Host = ({ show }: { show: boolean }) => (show ? <ProjectsPage /> : <div data-testid="away">away</div>);
    const { rerender } = render(
      <ToastProvider>
        <ApiContext.Provider value={mock.api}>
          <NotificationPreferencesProvider>
            <BotRosterProvider>
              <WorkbenchInboxProvider>
                <WorkbenchProjectsProvider>
                  <BotsContext.Provider value={EMPTY_BOTS}>
                    <RouterProvider
                      router={createMemoryRouter(
                        [
                          {
                            path: '*',
                            element: (
                              <InstanceAuthorizationContext.Provider
                                value={{
                                  remote: false,
                                  instanceKind: 'local',
                                  instanceRole: 'owner',
                                  capabilities: FULL_CAPABILITIES,
                                  readerPrincipal: 'local',
                                  topicList: false,
                                  reviseLatest: false,
                                  letters: false,
                                }}
                              >
                                <UnsavedChangesProvider>
                                  <DockProvider>
                                    <WindowManagerProvider>
                                      <Host show={true} />
                                    </WindowManagerProvider>
                                  </DockProvider>
                                </UnsavedChangesProvider>
                              </InstanceAuthorizationContext.Provider>
                            ),
                          },
                        ],
                        { initialEntries: ['/projects'] },
                      )}
                    />
                  </BotsContext.Provider>
                </WorkbenchProjectsProvider>
              </WorkbenchInboxProvider>
            </BotRosterProvider>
          </NotificationPreferencesProvider>
        </ApiContext.Provider>
      </ToastProvider>,
    );

    const group = await waitFor(() => {
      const el = document.querySelector('[data-unscoped-sessions-group]');
      expect(el).not.toBeNull();
      return el as HTMLElement;
    });
    fireEvent.click(within(group).getByRole('button', { name: /不在项目里的会话/ }));
    await screen.findByText('第一页甲');
    fireEvent.click(within(group).getByRole('button', { name: '加载更多' }));
    await screen.findByText('第二页丙');

    // Simulate leaving ProjectsPage (unmounting consumer) then coming back inside the same provider!
    const routerAway = createMemoryRouter(
      [
        {
          path: '*',
          element: (
            <InstanceAuthorizationContext.Provider
              value={{
                remote: false,
                instanceKind: 'local',
                instanceRole: 'owner',
                capabilities: FULL_CAPABILITIES,
                readerPrincipal: 'local',
                topicList: false,
                reviseLatest: false,
                letters: false,
              }}
            >
              <UnsavedChangesProvider>
                <DockProvider>
                  <WindowManagerProvider>
                    <Host show={false} />
                  </WindowManagerProvider>
                </DockProvider>
              </UnsavedChangesProvider>
            </InstanceAuthorizationContext.Provider>
          ),
        },
      ],
      { initialEntries: ['/chat/ses_a1'] },
    );
    const routerBack = createMemoryRouter(
      [
        {
          path: '*',
          element: (
            <InstanceAuthorizationContext.Provider
              value={{
                remote: false,
                instanceKind: 'local',
                instanceRole: 'owner',
                capabilities: FULL_CAPABILITIES,
                readerPrincipal: 'local',
                topicList: false,
                reviseLatest: false,
                letters: false,
              }}
            >
              <UnsavedChangesProvider>
                <DockProvider>
                  <WindowManagerProvider>
                    <Host show={true} />
                  </WindowManagerProvider>
                </DockProvider>
              </UnsavedChangesProvider>
            </InstanceAuthorizationContext.Provider>
          ),
        },
      ],
      { initialEntries: ['/projects'] },
    );

    rerender(
      <ToastProvider>
        <ApiContext.Provider value={mock.api}>
          <NotificationPreferencesProvider>
            <BotRosterProvider>
              <WorkbenchInboxProvider>
                <WorkbenchProjectsProvider>
                  <BotsContext.Provider value={EMPTY_BOTS}>
                    <RouterProvider router={routerAway} />
                  </BotsContext.Provider>
                </WorkbenchProjectsProvider>
              </WorkbenchInboxProvider>
            </BotRosterProvider>
          </NotificationPreferencesProvider>
        </ApiContext.Provider>
      </ToastProvider>,
    );
    await screen.findByTestId('away');

    rerender(
      <ToastProvider>
        <ApiContext.Provider value={mock.api}>
          <NotificationPreferencesProvider>
            <BotRosterProvider>
              <WorkbenchInboxProvider>
                <WorkbenchProjectsProvider>
                  <BotsContext.Provider value={EMPTY_BOTS}>
                    <RouterProvider router={routerBack} />
                  </BotsContext.Provider>
                </WorkbenchProjectsProvider>
              </WorkbenchInboxProvider>
            </BotRosterProvider>
          </NotificationPreferencesProvider>
        </ApiContext.Provider>
      </ToastProvider>,
    );

    await screen.findByText('离开期间新来的');
    expect(screen.getByText('第二页丙')).toBeTruthy();
    expect(refreshCount).toBe(2);
  });

  it('Point 5: a newer status patch while a read is in flight is not overwritten and triggers one follow-up read', async () => {
    let resolveInFlight!: (val: { sessions: WorkbenchSession[]; next_before_id: null }) => void;
    let calls = 0;
    const mock = makeMockApi();
    mock.listSessions.mockImplementation(async (params) => {
      if (!params?.unscoped) return { sessions: [], next_before_id: null };
      calls += 1;
      if (calls === 1) {
        return { sessions: [makeSession('sesdot0001', '状态测试', { agent_status: 'running' })], next_before_id: null };
      }
      if (calls === 2) {
        return new Promise((resolve) => {
          resolveInFlight = resolve;
        });
      }
      return { sessions: [makeSession('sesdot0001', '状态测试', { agent_status: 'idle' })], next_before_id: null };
    });

    renderWithProviders(<WorkbenchSidebar />, mock.api);
    const group = await waitFor(() => {
      const el = document.querySelector('[data-unscoped-sessions-group]');
      expect(el).not.toBeNull();
      return el as HTMLElement;
    });
    fireEvent.click(within(group).getByRole('button', { name: '不在项目里的会话' }));
    await screen.findByText('状态测试');
    expect(within(group).getByTitle('运行中')).toBeTruthy();

    // Start a re-read whose server response left BEFORE the session went idle.
    await act(async () => {
      mock.handlers.forEach((h) => h.onConnected?.());
      await new Promise((r) => setTimeout(r, 180));
    });
    expect(calls).toBe(2);

    // Newer SSE status='idle' arrives while read #2 is still in flight.
    act(() => {
      mock.handlers.forEach((h) => h.onSessionStatus?.({ session_id: 'sesdot0001', agent_status: 'idle' }));
    });
    await waitFor(() => expect(within(group).getByTitle('空闲')).toBeTruthy());

    // Now stale read #2 answers with agent_status: 'running' -> MUST NOT overwrite 'idle', AND triggers read #3!
    await act(async () => {
      resolveInFlight({
        sessions: [makeSession('sesdot0001', '状态测试', { agent_status: 'running' })],
        next_before_id: null,
      });
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(within(group).getByTitle('空闲')).toBeTruthy();
    expect(within(group).queryByTitle('运行中')).toBeNull();
    await waitFor(() => expect(calls).toBe(3));
    expect(within(group).getByTitle('空闲')).toBeTruthy();
  });

  it('Point 6: Load more pressed while a re-read is in flight remembers the wish and pages on right after it', async () => {
    let resolveReread!: (val: { sessions: WorkbenchSession[]; next_before_id: string | null }) => void;
    let unscopedRefreshCalls = 0;
    const mock = makeMockApi();
    mock.listSessions.mockImplementation(async (params) => {
      if (!params?.unscoped) return { sessions: [], next_before_id: null };
      if (params.beforeId) {
        return { sessions: [makeSession('ses_p2', '第二页补上来的')], next_before_id: null };
      }
      unscopedRefreshCalls += 1;
      if (unscopedRefreshCalls === 1) {
        return {
          sessions: [makeSession('ses_p1', '第一页')],
          next_before_id: 'ses_p1',
        };
      }
      return new Promise((resolve) => {
        resolveReread = resolve;
      });
    });

    renderWithProviders(<WorkbenchSidebar />, mock.api);
    const group = await waitFor(() => {
      const el = document.querySelector('[data-unscoped-sessions-group]');
      expect(el).not.toBeNull();
      return el as HTMLElement;
    });
    fireEvent.click(within(group).getByRole('button', { name: '不在项目里的会话' }));
    await screen.findByText('第一页');

    // Trigger re-read #2 and keep it in flight.
    await act(async () => {
      mock.handlers.forEach((h) => h.onConnected?.());
      await new Promise((r) => setTimeout(r, 180));
    });
    expect(unscopedRefreshCalls).toBe(2);

    // Press Load more while re-read #2 is in flight -> remembered, not dropped!
    fireEvent.click(within(group).getByRole('button', { name: '加载更多' }));

    // Resolve re-read #2 -> automatically pages on with fresh cursor and appends page 2!
    await act(async () => {
      resolveReread({
        sessions: [makeSession('ses_p1', '第一页')],
        next_before_id: 'ses_p1_fresh',
      });
      await Promise.resolve();
      await Promise.resolve();
    });

    await waitFor(() => {
      expect(mock.listSessions).toHaveBeenCalledWith({
        unscoped: true,
        limit: 8,
        beforeId: 'ses_p1_fresh',
        cache: false,
      });
    });
    await screen.findByText('第二页补上来的');
  });

  it('Point 1 (reverse order): a re-read starting while Load more is in flight carries the Load more wish so page 2 still arrives', async () => {
    let resolveFirstLoadMore!: (val: { sessions: WorkbenchSession[]; next_before_id: null }) => void;
    let resolveReread!: (val: { sessions: WorkbenchSession[]; next_before_id: string | null }) => void;
    let refreshCalls = 0;
    let loadMoreCalls = 0;
    const mock = makeMockApi();
    mock.listSessions.mockImplementation(async (params) => {
      if (!params?.unscoped) return { sessions: [], next_before_id: null };
      if (params.beforeId) {
        loadMoreCalls += 1;
        if (loadMoreCalls === 1) {
          return new Promise((resolve) => {
            resolveFirstLoadMore = resolve;
          });
        }
        return { sessions: [makeSession('ses_p2_after', '重读后补上的第二页')], next_before_id: null };
      }
      refreshCalls += 1;
      if (refreshCalls === 1) {
        return { sessions: [makeSession('ses_p1_rev', '首页条目')], next_before_id: 'ses_p1_rev' };
      }
      return new Promise((resolve) => {
        resolveReread = resolve;
      });
    });

    renderWithProviders(<WorkbenchSidebar />, mock.api);
    const group = await waitFor(() => {
      const el = document.querySelector('[data-unscoped-sessions-group]');
      expect(el).not.toBeNull();
      return el as HTMLElement;
    });
    fireEvent.click(within(group).getByRole('button', { name: '不在项目里的会话' }));
    await screen.findByText('首页条目');

    // User presses Load more first -> page 2 request #1 is in flight.
    fireEvent.click(within(group).getByRole('button', { name: '加载更多' }));
    await waitFor(() => expect(loadMoreCalls).toBe(1));

    // While page 2 request #1 is still out, an SSE event starts a re-read!
    await act(async () => {
      mock.handlers.forEach((h) => h.onConnected?.());
      await new Promise((r) => setTimeout(r, 180));
    });
    expect(refreshCalls).toBe(2);

    // Both settle (old superseded page 2 resolves first, then re-read resolves).
    await act(async () => {
      resolveFirstLoadMore({ sessions: [makeSession('ses_stale_p2', '过期第二页')], next_before_id: null });
      resolveReread({
        sessions: [makeSession('ses_p1_rev', '首页条目')],
        next_before_id: 'ses_p1_rev_fresh',
      });
      await Promise.resolve();
      await Promise.resolve();
    });

    // Follow-up Load more runs on the fresh cursor and renders page 2 cleanly!
    await waitFor(() => expect(loadMoreCalls).toBe(2));
    await screen.findByText('重读后补上的第二页');
    expect(screen.queryByText('过期第二页')).toBeNull();
  });

  it('Point 4 (status for unseen chat while read is out): marks the in-flight read for one more pass', async () => {
    let resolveInitial!: (val: { sessions: WorkbenchSession[]; next_before_id: null }) => void;
    let calls = 0;
    const mock = makeMockApi();
    mock.listSessions.mockImplementation(async (params) => {
      if (!params?.unscoped) return { sessions: [], next_before_id: null };
      calls += 1;
      if (calls === 1) {
        return new Promise((resolve) => {
          resolveInitial = resolve;
        });
      }
      return {
        sessions: [makeSession('sesnew0001', '刚出现的会话', { agent_status: 'idle' })],
        next_before_id: null,
      };
    });

    renderWithProviders(<WorkbenchSidebar />, mock.api);
    await waitFor(() => expect(calls).toBe(1));

    // Status arrives for a chat NOT YET in the rows while read #1 is in flight!
    act(() => {
      mock.handlers.forEach((h) => h.onSessionStatus?.({ session_id: 'sesnew0001', agent_status: 'idle' }));
    });

    // Stale read #1 answers with older 'running' -> skipped, triggers read #2 with 'idle'.
    await act(async () => {
      resolveInitial({
        sessions: [makeSession('sesnew0001', '刚出现的会话', { agent_status: 'running' })],
        next_before_id: null,
      });
      await Promise.resolve();
      await Promise.resolve();
    });

    await waitFor(() => expect(calls).toBe(2));
    const group = await waitFor(() => {
      const el = document.querySelector('[data-unscoped-sessions-group]');
      expect(el).not.toBeNull();
      return el as HTMLElement;
    });
    fireEvent.click(within(group).getByRole('button', { name: '不在项目里的会话' }));
    await screen.findByText('刚出现的会话');
    expect(within(group).getByTitle('空闲')).toBeTruthy();
    expect(within(group).queryByTitle('运行中')).toBeNull();
  });

  it('Codex P2: fences in-flight Load more against newer session status and drains a follow-up refresh covering both pages', async () => {
    let resolvePage2!: (val: { sessions: WorkbenchSession[]; next_before_id: null }) => void;
    let refreshCalls = 0;
    let loadMoreCalls = 0;
    const mock = makeMockApi();
    mock.listSessions.mockImplementation(async (params) => {
      if (!params?.unscoped) return { sessions: [], next_before_id: null };
      if (params.beforeId) {
        loadMoreCalls += 1;
        return new Promise((resolve) => {
          resolvePage2 = resolve;
        });
      }
      refreshCalls += 1;
      if (refreshCalls === 1) {
        return {
          sessions: [makeSession('sespg1001', '第一页条目')],
          next_before_id: 'sespg1001',
        };
      }
      // Follow-up refresh returns BOTH page 1 and page 2 with fresh 'running' status!
      return {
        sessions: [
          makeSession('sespg1001', '第一页条目'),
          makeSession('sespg2002', '第二页正在运行', { agent_status: 'running' }),
        ],
        next_before_id: null,
      };
    });

    renderWithProviders(<WorkbenchSidebar />, mock.api);
    const group = await waitFor(() => {
      const el = document.querySelector('[data-unscoped-sessions-group]');
      expect(el).not.toBeNull();
      return el as HTMLElement;
    });
    fireEvent.click(within(group).getByRole('button', { name: '不在项目里的会话' }));
    await screen.findByText('第一页条目');

    // Start Load more (page 2 in flight).
    fireEvent.click(within(group).getByRole('button', { name: '加载更多' }));
    await waitFor(() => expect(loadMoreCalls).toBe(1));

    // Newer SSE status='running' arrives for the page-2 session while Load more is out!
    act(() => {
      mock.handlers.forEach((h) => h.onSessionStatus?.({ session_id: 'sespg2002', agent_status: 'running' }));
    });

    // Stale page 2 answers with older agent_status='idle' -> MUST NOT paint stale 'idle',
    // and Load more's finally MUST drain the pending refresh covering both pages!
    await act(async () => {
      resolvePage2({
        sessions: [makeSession('sespg2002', '第二页正在运行', { agent_status: 'idle' })],
        next_before_id: null,
      });
      await Promise.resolve();
      await Promise.resolve();
    });

    await waitFor(() => expect(refreshCalls).toBe(2));
    await screen.findByText('第二页正在运行');
    expect(within(group).getByTitle('运行中')).toBeTruthy();
  });
});

describe('Root-chat creation errors through real ApiProvider + WorkbenchProjectsProvider + ChatPage + Composer', () => {
  const realFetch = globalThis.fetch;

  beforeEach(async () => {
    vi.useRealTimers();
    for (const name of ['ResizeObserver', 'IntersectionObserver']) {
      vi.stubGlobal(name, class {
        observe() {}
        unobserve() {}
        disconnect() {}
      });
    }
    if (!('isContentEditable' in HTMLElement.prototype)) {
      Object.defineProperty(HTMLElement.prototype, 'isContentEditable', {
        configurable: true,
        get(this: HTMLElement) {
          return this.closest('[contenteditable="true"]') !== null;
        },
      });
    }
    Range.prototype.getBoundingClientRect = () => new DOMRect();
    Range.prototype.getClientRects = () => ({ length: 0, item: () => null, [Symbol.iterator]: [][Symbol.iterator] }) as unknown as DOMRectList;
    // Match routePages.ts: preload MentionEditor so navigating /topics/new -> /chat/__new_* does not suspend inside startTransition.
    await DeferredMentionEditor.preload();
    tellTopicListSwitch(true);
    await forgetLocalSnapshots();
    setLocalSnapshotPrincipal('local');
    document.cookie = 'vibe_csrf_token=test-csrf';
    await i18n.changeLanguage('zh');
  });

  afterEach(async () => {
    cleanup();
    globalThis.fetch = realFetch;
    tellTopicListSwitch(false);
    await forgetLocalSnapshots();
    vi.restoreAllMocks();
  });

  it.each([
    {
      code: 'root_chat_workdir_unavailable',
      status: 403,
      message: '默认的工作文件夹用不了，对话没有开始。请看看它的权限和磁盘空间，或者在一个项目里开始。',
      fileName: 'brief.txt',
      words: '不在项目里发一段话',
    },
    {
      code: 'root_chat_default_agent_missing',
      status: 404,
      message: '还没有默认的 Agent，对话没有开始。请到 Agents 里设一个。',
      fileName: 'draft.md',
      words: '等默认 Agent 设好再发',
    },
  ])(
    'keeps words and staged file and displays exact server sentence for $code ($status)',
    async ({ code, status, message, fileName, words }) => {
      let createPosts = 0;
      globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
        const method = (init?.method ?? 'GET').toUpperCase();
        if (url.includes('/api/sessions') && method === 'POST') {
          createPosts += 1;
          return new Response(
            JSON.stringify({ ok: false, code, message, error: { code, message } }),
            { status, headers: { 'Content-Type': 'application/json' } },
          );
        }
        if (url.includes('/api/agents') || url.includes('/api/vibe-agents')) {
          return new Response(JSON.stringify({ agents: [], default_agent_name: null }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        if (url.includes('/api/projects') || url.includes('/api/workbench/projects-bootstrap')) {
          return new Response(JSON.stringify({ projects: [], sessions: {} }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        if (url.includes('/api/workbench/topic-list')) {
          return new Response(JSON.stringify({ projects: [], root: { rows: [], cursor: null, total: 0 }, groups: {} }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          });
        }
        return new Response(JSON.stringify({}), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }) as typeof fetch;

      const wrapProviders = (node: React.ReactNode) => (
        <InstanceAuthorizationContext.Provider
          value={{
            remote: false,
            instanceKind: 'local',
            instanceRole: 'owner',
            capabilities: FULL_CAPABILITIES,
            readerPrincipal: 'local',
            topicList: true,
            reviseLatest: false,
            letters: false,
          }}
        >
          <UnsavedChangesProvider>{node}</UnsavedChangesProvider>
        </InstanceAuthorizationContext.Provider>
      );

      const router = createMemoryRouter(
        [
          {
            path: '/',
            element: <div>Home</div>,
          },
          {
            path: '/projects',
            element: <div>Projects</div>,
          },
          {
            path: '/topics/new',
            element: wrapProviders(<RedirectNewTopic />),
          },
          {
            path: '/chat/:sessionId',
            element: wrapProviders(<ChatPage />),
          },
        ],
        { initialEntries: ['/projects', '/topics/new'], initialIndex: 1 },
      );

      const emptyInbox = { unreadBySession: {}, totalUnread: 0, inboxSessions: [], markSessionReadLocal: vi.fn(), seedSessionUnread: vi.fn() } as unknown as InboxState;
      let latestCompose: ComposeTarget | null = null;
      const bridge = {
        target: null,
        setTarget: vi.fn(),
        compose: null,
        setCompose: (next: ComposeTarget | null) => {
          latestCompose = next;
        },
      };
      render(
        <ToastProvider>
          <ApiProvider>
            <WindowManagerProvider>
              <WorkbenchProjectsProvider>
                <WorkbenchInboxContext.Provider value={emptyInbox}>
                  <BotsContext.Provider value={EMPTY_BOTS}>
                    <ComposerBridgeContext.Provider value={bridge}>
                      <RouterProvider router={router} />
                    </ComposerBridgeContext.Provider>
                  </BotsContext.Provider>
                </WorkbenchInboxContext.Provider>
              </WorkbenchProjectsProvider>
            </WindowManagerProvider>
          </ApiProvider>
        </ToastProvider>,
      );

      const box = await screen.findByRole('textbox');
      await waitFor(() => expect(box.getAttribute('aria-disabled')).not.toBe('true'));
      await waitFor(() => expect(latestCompose).not.toBeNull());
      await waitFor(() => expect(createPosts).toBe(1));

      act(() => {
        expect(latestCompose!.appendLine(words)).toBe(true);
      });
      await waitFor(() => expect(screen.getByRole('textbox').textContent ?? '').toContain(words));

      const fileInput = document.querySelector('input[type="file"]') as HTMLInputElement;
      expect(fileInput).not.toBeNull();
      fireEvent.change(fileInput, {
        target: { files: [new File(['payload'], fileName, { type: 'text/plain' })] },
      });
      await screen.findByText(fileName);

      fireEvent.click(screen.getByRole('button', { name: '发送' }));
      await waitFor(() => expect(createPosts).toBe(2));

      // Server's exact sentence is shown in the page alert (not generic createFailedText).
      const alert = await screen.findByRole('alert');
      expect(alert.textContent).toContain(message);
      // Still on the pending route (no real session created), and both the user's words AND staged file remain.
      expect(router.state.location.pathname).toMatch(/^\/chat\/__new_/);
      await waitFor(() => {
        const currentBox = screen.getByRole('textbox');
        const currentText =
          currentBox instanceof HTMLTextAreaElement || currentBox instanceof HTMLInputElement
            ? currentBox.value
            : currentBox.textContent ?? '';
        expect(currentText).toContain(words);
      });
      expect(screen.getByText(fileName)).toBeTruthy();
    },
  );
});
