import { createRoot } from 'react-dom/client';
import { createHashRouter, RouterProvider } from 'react-router-dom';
import { ApiProvider, type WorkbenchProject, type WorkbenchSession } from '../../src/context/ApiContext';
import { BotRosterProvider } from '../../src/context/BotRosterProvider';
import { BotsProvider } from '../../src/context/BotsProvider';
import { WorkbenchProjectsProvider } from '../../src/context/WorkbenchProjectsProvider';
import { WorkbenchInboxContext } from '../../src/context/WorkbenchInboxContext';
import { InstanceAuthorizationContext } from '../../src/context/InstanceAuthorizationContext';
import { ToastContext } from '../../src/context/ToastContext';
import { WindowManagerContext, type WindowManagerValue } from '../../src/context/WindowManagerContext';
import { UnsavedChangesProvider } from '../../src/context/UnsavedChangesProvider';
import { WorkbenchSidebar } from '../../src/components/workbench/WorkbenchSidebar';
import { ProjectsPage } from '../../src/components/workbench/ProjectsPage';
import { OWNER_INSTANCE_CAPABILITIES } from '../../src/lib/sessionInfo';
import '../../src/i18n';
import '../../src/index.css';
import { loadDeferredParts } from '../../src/components/deferredParts';

const noop = () => {};

// Two projects at the same tree depth, so the rows the spec measures against
// each other are siblings in layout terms. The first is writable and the
// second is not: `canManageMetadata` is `can_manage_projects || project.can_chat`,
// so denying the instance the former and the project the latter produces the
// read-only row without touching any other permission. Titles are non-ASCII
// because that is what the reported screenshot shows, and Latin-only fixtures
// flatter both truncation and measurement.
const projects: WorkbenchProject[] = [
  {
    id: 'project-writable', scope_id: 'scope-writable', display_name: '可写项目',
    folder_path: '/fixture/可写项目', created_at: '2026-01-01T00:00:00Z', last_active_at: null,
    archived: false, capabilities: { can_chat: true, has_folder: true },
  },
  {
    id: 'project-readonly', scope_id: 'scope-readonly', display_name: '只读项目',
    folder_path: '/fixture/只读项目', created_at: '2026-01-02T00:00:00Z', last_active_at: null,
    archived: false, capabilities: { can_chat: false, has_folder: true },
  },
];

type Seed = { id: string; title: string; agent_status: WorkbenchSession['agent_status'] };

// Every status the dot maps, plus a second running session so the spec can hold
// one running row selected and another running row unselected at the same time.
const SEEDS: Record<string, Seed[]> = {
  'project-writable': [
    { id: 'writable-running', title: '实例描述字段：实现', agent_status: 'running' },
    { id: 'writable-idle', title: '修复组织成员 Model', agent_status: 'idle' },
    { id: 'writable-running-2', title: '第二个运行中的会话', agent_status: 'running' },
    { id: 'writable-failed', title: '失败的会话', agent_status: 'failed' },
  ],
  'project-readonly': [
    { id: 'readonly-running', title: '只读运行中的会话', agent_status: 'running' },
    { id: 'readonly-idle', title: '只读空闲会话', agent_status: 'idle' },
  ],
};

const session = (projectId: string, seed: Seed): WorkbenchSession => ({
  id: seed.id, title: seed.title, project_id: projectId,
  scope_id: projects.find((p) => p.id === projectId)?.scope_id,
  agent_backend: 'vibey',
  status: 'active', agent_status: seed.agent_status, pinned: false, visibility: 'foreground',
  created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z',
  last_active_at: '2026-01-01T00:00:00Z', metadata: {},
} as WorkbenchSession);

const toTopicRow = (row: WorkbenchSession) => {
  const project = projects.find((p) => p.id === row.project_id);
  const writable = project?.capabilities?.can_chat !== false;
  return {
    ...row,
    scope_id: row.scope_id ?? null,
    project_id: row.project_id ?? null,
    title: row.title ?? null,
    agent_id: null,
    agent_name: null,
    agent_backend: row.agent_backend ?? 'vibey',
    status: row.status,
    visibility: row.visibility ?? 'foreground',
    pinned: Boolean(row.pinned),
    agent_status: row.agent_status ?? 'idle',
    partner: null,
    sorted_at: row.last_active_at ?? row.created_at,
    sentence: null,
    capabilities: { can_chat: writable, can_move: writable, can_edit: writable },
    unread: 0,
  };
};

// One mutable store behind every read, because the product has one too. The
// provider re-reads a single row after a status event, so a fixture that only
// answered the list would hand that read an empty session and blank the row.
const rows = new Map<string, WorkbenchSession>(
  Object.entries(SEEDS).flatMap(([projectId, seeds]) =>
    seeds.map((seed) => [seed.id, session(projectId, seed)] as const),
  ),
);
const rowsOf = (projectId: string) => [...rows.values()].filter((row) => row.project_id === projectId);

const streams = new Set<EventTarget>();
class FixtureEvents extends EventTarget {
  readyState = 1;
  constructor() { super(); streams.add(this); }
  close() { streams.delete(this); this.readyState = 2; }
}
Object.defineProperty(window, 'EventSource', { value: FixtureEvents });

// The product's own live path: the spec flips a status through the SSE event the
// service emits, not through a prop, so what it measures is the same update the
// user gets while a session starts or stops working.
declare global {
  interface Window {
    setSessionStatus: (sessionId: string, agentStatus: WorkbenchSession['agent_status']) => void;
  }
}
window.setSessionStatus = (session_id, agent_status) => {
  const row = rows.get(session_id);
  if (row) rows.set(session_id, { ...row, agent_status });
  streams.forEach((stream) => stream.dispatchEvent(new MessageEvent('session.status', {
    data: JSON.stringify({ type: 'session.status', data: { session_id, agent_status } }),
  })));
};

// Hermetic transport: the real API client, provider and both session surfaces
// run here, but no request can reach a workstation Avibe service or user state.
window.fetch = async (input) => {
  const url = new URL(
    typeof input === 'string' ? input : input instanceof URL ? input.href : input.url,
    location.origin,
  );
  const reply = (data: unknown) => new Response(JSON.stringify(data), {
    status: 200, headers: { 'Content-Type': 'application/json' },
  });
  if (url.pathname === '/api/csrf-token') return reply({ csrf_token: 'fixture' });
  // The Workbench event transport is negotiated from /api/session before it
  // opens a stream. A local answer without `event_stream_transport` (an older
  // Runtime) selects EventSource, which is this fixture's event transport.
  if (url.pathname === '/api/session') return reply({ remote: false });
  if (url.pathname === '/api/config') return reply({ language: 'en' });
  if (url.pathname === '/api/bots') return reply({ ok: true, bots: [] });
  if (url.pathname === '/api/archived-chats') return reply({ total: 0, rows: [], next: null });
  if (url.pathname === '/api/topic-list') {
    const open: Record<string, { rows: ReturnType<typeof toTopicRow>[]; next: null; unread_rest: number }> = {};
    for (const entry of url.searchParams.getAll('open')) {
      const place = entry.split(':')[0];
      if (place && place !== 'root') {
        open[place] = { rows: rowsOf(place).map(toTopicRow), next: null, unread_rest: 0 };
      }
    }
    return reply({
      root: { rows: [], next: null, unread_rest: 0, total: 0, unread: 0 },
      projects: projects.map((p) => ({ ...p, total: rowsOf(p.id).length, unread: 0 })),
      open,
      unread_projects: {},
    });
  }
  if (url.pathname === '/api/topic-list/page') {
    const place = url.searchParams.get('place') ?? '';
    const list = place && place !== 'root' ? rowsOf(place).map(toTopicRow) : [];
    return reply({ rows: list, next: null, unread_rest: 0, total: list.length, unread: 0 });
  }
  if (url.pathname.startsWith('/api/topic-list/row/')) {
    const id = decodeURIComponent(url.pathname.slice('/api/topic-list/row/'.length));
    const found = rows.get(id);
    return found ? reply(toTopicRow(found)) : new Response('null', { status: 404 });
  }
  if (url.pathname === '/api/projects' || url.pathname === '/api/workbench/projects-bootstrap') {
    return reply({ projects, sessions: {} });
  }
  if (url.pathname === '/api/sessions') {
    return reply({ sessions: rowsOf(url.searchParams.get('project_id') ?? ''), next_before_id: null });
  }
  const row = rows.get(decodeURIComponent(url.pathname.replace('/api/sessions/', '')));
  if (row) return reply(row);
  return reply({});
};

export function Fixture() {
  return <InstanceAuthorizationContext.Provider value={{
    remote: false, instanceKind: null, instanceRole: 'owner',
    capabilities: { ...OWNER_INSTANCE_CAPABILITIES, can_manage_projects: false },
  }}><ToastContext.Provider value={{ showToast: noop }}><ApiProvider><UnsavedChangesProvider>
    <BotRosterProvider><BotsProvider>
    <WorkbenchProjectsProvider><WorkbenchInboxContext.Provider value={{
      inboxSessions: [], unreadBySession: {}, totalUnread: 0, unreadSessions: 0,
      badgeTotal: 0, nextCursor: null, feedStatus: 'loaded',
      loading: false, loadingMore: false, refresh: async () => {}, loadMore: async () => {},
      markRead: async () => true, markAllRead: noop, commitMarkAllRead: noop, activateFeed: () => noop,
    }}><WindowManagerContext.Provider value={{ focusedId: null, focusCanvas: noop, openApp: noop } as unknown as WindowManagerValue}>
      <div className="flex h-dvh overflow-hidden bg-background text-foreground">
        <aside className="hidden h-full w-64 shrink-0 border-r border-border md:flex" data-testid="desktop-tree"><WorkbenchSidebar /></aside>
        <main id="app-shell-scroll" className="min-h-0 min-w-0 flex-1 overflow-y-auto p-4 md:hidden" data-testid="mobile-tree"><ProjectsPage /></main>
      </div>
    </WindowManagerContext.Provider></WorkbenchInboxContext.Provider></WorkbenchProjectsProvider>
    </BotsProvider></BotRosterProvider>
  </UnsavedChangesProvider></ApiProvider></ToastContext.Provider></InstanceAuthorizationContext.Provider>;
}

// The app loads these with the chat page and the first-screen prefetch.
await loadDeferredParts();
createRoot(document.getElementById('root')!).render(
  <RouterProvider router={createHashRouter([{ path: '*', element: <Fixture /> }])} />,
);
