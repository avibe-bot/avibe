// @vitest-environment jsdom
import 'fake-indexeddb/auto';

import { act, cleanup, render } from '@testing-library/react';
import { useEffect } from 'react';
import { afterEach, expect, it, vi } from 'vitest';

import { InstanceAuthorizationProvider } from '@/context/InstanceAuthorizationProvider';
import { useWorkbenchProjectsTree } from '@/context/WorkbenchProjectsContext';
import { WorkbenchProjectsProvider } from '@/context/WorkbenchProjectsProvider';

import { at, projectOf, sessionOf, topicServer } from '../__fixtures__/topicServer';
import { clearLocalSnapshots, forgetLocalSnapshots, readLocalSnapshot, setLocalSnapshotPrincipal, writeLocalSnapshot } from '../localSnapshots';
import { beginLocalStoreRead, recordLocalStorePage } from '../localStore';
import type { WorkbenchMessage, WorkbenchSession } from '@/context/ApiContext';
import { readExpandedProjects, rememberExpandedProjects } from '../projectExpansionSnapshot';
import type { TopicList } from './types';
import { useTopicList } from './useTopicList';

// Opening the app draws the list as this device last had it, whole and in one
// frame, and the server's answer replaces it. The risks: a frame with a part of the
// list, rows of the other list taken for rows of this one, and a list that outlives
// the reader or the authorization it was stored under.

const apiRef = { current: null as unknown };
vi.mock('@/context/ApiContext', async () => {
  const actual = await vi.importActual<typeof import('@/context/ApiContext')>('@/context/ApiContext');
  return { ...actual, useApi: () => apiRef.current };
});
vi.mock('@/context/ToastContext', () => ({ useToast: () => ({ showToast: vi.fn() }) }));
vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));

type Frame = { projects: string[]; live: boolean; open: string[]; root: string[] | null; a: string[] | null; words: (string | null)[]; totals: number[]; loading: boolean[] };

function open(server: ReturnType<typeof topicServer>, reader = 'local', on = true) {
  apiRef.current = {
    ...server.api,
    getSession: vi.fn(),
    getWorkbenchProjectsBootstrap: vi.fn(async () => ({ projects: server.server.projects.map(projectOf), sessions: {} })),
    listSessions: vi.fn(async () => ({ sessions: [], next_before_id: null })),
  };
  const page = { list: null as unknown as TopicList, frames: [] as Frame[] };
  const Probe = () => {
    const list = useTopicList();
    // Something reads the projects whichever list is on.
    useWorkbenchProjectsTree();
    const rows = (place: string | null) => list.group(place).rows;
    page.frames.push({
      projects: (list.projects ?? []).map((project) => project.id),
      live: list.projectsLoaded,
      open: (list.projects ?? []).map((project) => project.id).filter((id) => list.isOpen(id)),
      root: rows(null)?.map((row) => row.id) ?? null,
      a: rows('a')?.map((row) => row.id) ?? null,
      words: [...rows(null) ?? [], ...rows('a') ?? []].map((row) => row.sentence?.text ?? null),
      totals: [list.group(null).total, list.group('a').total],
      loading: [list.group(null).loading, list.group('a').loading],
    });
    useEffect(() => { page.list = list; });
    return null;
  };
  const app = (authorId: string | null, topicList = on) => (
    <WorkbenchProjectsProvider>
      {authorId === null ? null : (
        <InstanceAuthorizationProvider session={{ remote: false, instance_kind: null, topic_list: topicList, author_id: authorId || null }}>
          <Probe />
        </InstanceAuthorizationProvider>
      )}
    </WorkbenchProjectsProvider>
  );
  const view = render(app(reader));
  return Object.assign(page, {
    /** Another reader, or null for nobody: signed out. */
    as: (other: string | null, topicList?: boolean) => view.rerender(app(other, topicList)),
  });
}

const settle = (ms = 100) => act(async () => { await new Promise((resolve) => setTimeout(resolve, ms)); });
const drawn = (frame: Frame) => frame.projects.length > 0 || frame.root !== null || frame.a !== null;

function fullServer() {
  const server = topicServer({ projects: ['a', 'b'] });
  server.put('r1', { at: at(9) });
  for (let index = 1; index <= 12; index += 1) server.put(`a${index + 10}`, { place: 'a', at: at(index) });
  server.answer('r1', 20, 'said at the root');
  server.answer('a22', 21, 'said in a');
  return server;
}

/** A visit that leaves ``a`` open, and everything stored. */
async function visit(server = fullServer()) {
  const page = open(server);
  await settle();
  act(() => page.list.toggle('a'));
  await settle();
  // Hiding the page stores what is waiting.
  vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden');
  act(() => { document.dispatchEvent(new Event('visibilitychange')); });
  vi.restoreAllMocks();
  await settle();
  cleanup();
  await act(async () => { setLocalSnapshotPrincipal(null); });
  return server;
}

afterEach(async () => {
  cleanup();
  vi.restoreAllMocks();
  setLocalSnapshotPrincipal(null);
  await clearLocalSnapshots();
});

it('draws the whole stored list in its first frame, and then the answer', async () => {
  const server = await visit();
  server.server.holding = true;
  server.put('new', { place: 'a', at: at(300) });
  const page = open(server);
  await settle();
  const first = page.frames.find(drawn)!;
  expect(first).toMatchObject({ projects: ['a', 'b'], live: false, open: ['a'], root: ['r1'], totals: [1, 12], loading: [false, false] });
  expect(first.a).toEqual(['a22', 'a21', 'a20', 'a19', 'a18', 'a17', 'a16', 'a15']);
  expect(first.words.slice(0, 2)).toEqual(['said at the root', 'said in a']);
  // Painted rows have no page after them to read on from.
  act(() => page.list.loadMore('a'));
  await settle();
  expect(server.asked().at(-1)).toBe('page a:8');

  act(() => { for (const request of server.requests) request.release(); });
  await settle();
  expect(page.frames.at(-1)).toMatchObject({ live: true, open: ['a'], totals: [1, 13] });
  expect(page.frames.at(-1)!.a![0]).toBe('new');
});

it('draws the root at the height the answer has, however far it was paged', async () => {
  const server = fullServer();
  for (let index = 2; index <= 12; index += 1) server.put(`r${index + 10}`, { at: at(index) });
  const page = open(server);
  await settle();
  act(() => page.list.loadMore(null));
  await settle(1_200);
  expect(page.frames.at(-1)!.root).toHaveLength(12);
  cleanup();
  await act(async () => { setLocalSnapshotPrincipal(null); });
  server.server.holding = true;
  const again = open(server);
  await settle();
  act(() => { for (const request of server.requests) request.release(); });
  await settle();
  expect(again.frames.at(-1)!.live).toBe(true);
  expect(new Set(again.frames.filter(drawn).map((frame) => frame.root!.length))).toEqual(new Set([8]));
});

it('draws topics in no project when there is no project at all', async () => {
  const server = topicServer({ projects: [] });
  server.put('r1', { at: at(9) });
  await visit(server);
  server.server.holding = true;
  const page = open(server);
  await settle();
  expect(page.frames.find(drawn)).toMatchObject({ projects: [], live: false, root: ['r1'] });
  expect(page.list.projects).toEqual([]);
});

it('stores the list as it stands, not as it was read', async () => {
  const server = fullServer();
  const page = open(server);
  await settle();
  act(() => page.list.toggle('a'));
  await settle();
  act(server.answer('a15', 90, 'said later'));
  await settle(1_200);
  cleanup();
  await act(async () => { setLocalSnapshotPrincipal(null); });
  server.server.holding = true;
  const again = open(server);
  await settle();
  expect(again.frames.find(drawn)).toMatchObject({ words: ['said at the root', 'said later', 'said in a', null, null, null, null, null, null] });
});

it('takes nothing from the records of the list before it, and leaves them alone', async () => {
  const old = { projects: [projectOf('old')] };
  const oldPage = { sessions: [sessionOf(topicServer({ projects: [] }).put('old-row', { place: 'a' }))], next_before_id: null };
  setLocalSnapshotPrincipal('local');
  await writeLocalSnapshot('projects:bootstrap', 1, old);
  await writeLocalSnapshot('projects:sessions:a', 1, oldPage);
  await rememberExpandedProjects(['a']);
  setLocalSnapshotPrincipal(null);

  const server = fullServer();
  server.server.holding = true;
  const page = open(server);
  await settle();
  expect(page.frames.some(drawn)).toBe(false);
  act(() => { for (const request of server.requests) request.release(); });
  await settle(1_200);
  // Which Projects are open is the same record for both lists.
  expect(page.frames.at(-1)!.open).toEqual(['a']);
  expect(await readLocalSnapshot('projects:bootstrap', 1, (value) => value)).toEqual(old);
  expect(await readLocalSnapshot('projects:sessions:a', 1, (value) => value)).toEqual(oldPage);
});

it.each([
  ['a row without a time of its own', (list: Stored) => { delete (list.pages.a.rows[0] as Partial<Row>).sorted_at; }],
  ['a row without its rights', (list: Stored) => { delete (list.pages.root.rows[0] as Partial<Row>).capabilities; }],
])('draws nothing of a stored list with %s', async (_what, spoil) => {
  const server = await visit();
  setLocalSnapshotPrincipal('local');
  const stored = (await readLocalSnapshot('topics:list', 1, (value) => value as Stored))!;
  spoil(stored);
  await writeLocalSnapshot('topics:list', 1, stored);
  setLocalSnapshotPrincipal(null);
  server.server.holding = true;
  const page = open(server);
  await settle();
  expect(page.frames.some(drawn)).toBe(false);
});
type Row = { sorted_at: string; capabilities: unknown };
type Stored = { pages: Record<string, { rows: Row[] }> };

it('of one reader is never drawn for another, nor kept on the page when the reader turns out to be another', async () => {
  const server = await visit();
  server.server.holding = true;
  const page = open(server);
  await settle();
  expect(page.frames.at(-1)!.a).toHaveLength(8);
  page.frames.length = 0;
  page.as('remote:someone-else');
  await settle();
  expect(page.frames.at(-1)).toMatchObject({ projects: [], root: null, a: null });
});

it('asked for one reader is not shown to another who is named before it lands', async () => {
  const server = fullServer();
  server.server.holding = true;
  const page = open(server, 'remote:first');
  await settle();
  page.as('remote:second');
  await settle();
  const [first] = server.requests;
  act(() => first.release());
  await settle();
  expect(page.frames.some(drawn)).toBe(false);
  act(() => { for (const request of server.requests.slice(1)) request.release(); });
  await settle();
  expect(page.frames.at(-1)).toMatchObject({ projects: ['a', 'b'], live: true });
});

it('of one reader goes at once when another is named: projects, what was open, and what is asked for', async () => {
  const server = fullServer();
  const page = open(server, 'remote:first');
  await settle();
  act(() => page.list.toggle('a'));
  await settle();
  server.server.holding = true;
  server.requests.length = 0;
  page.frames.length = 0;
  page.as('remote:second');
  await settle();
  expect(page.list.projects).toBeNull();
  expect(page.frames.at(-1)).toMatchObject({ projects: [], open: [], root: null, a: null });
  expect(server.asked()).toEqual(['list root:8']);
});

it.each([
  ['after a sign-out', async (page: ReturnType<typeof open>) => { page.as(null); await settle(); page.as('remote:second'); }],
  ['named while the switch was off, which then turns on', async (page: ReturnType<typeof open>) => {
    page.as('remote:first', false);
    await settle();
    apiRef.current = Object.assign(apiRef.current as object, { getWorkbenchProjectsBootstrap: vi.fn(() => new Promise(() => undefined)) });
    page.as('remote:second', false);
    await settle();
    page.as('remote:second', true);
  }],
  ['who comes with the switch turning on', async (page: ReturnType<typeof open>) => {
    page.as('remote:first', false);
    await settle();
    page.as('remote:second', true);
  }],
])('of one reader, projects included, is not drawn for another %s', async (_when, change) => {
  const server = fullServer();
  const page = open(server, 'remote:first');
  await settle();
  expect(page.list.projects).toHaveLength(2);
  act(() => page.list.toggle('a'));
  await settle();
  server.server.holding = true;
  server.requests.length = 0;
  await change(page);
  await settle();
  expect(page.list.projects).toBeNull();
  // Nor asked for: what the first one had open stays the first one's.
  expect(new Set(server.asked())).toEqual(new Set(['list root:8']));
});

it.each([
  ['before', 100],
  ['after', 0],
])('reads a Project that was drawn from the device %s a list landed that was asked for before the reader was named', async (_when, wait) => {
  const server = await visit();
  server.requests.length = 0;
  server.server.holding = true;
  const page = open(server, '');
  await settle();
  expect(server.asked()).toEqual(['list root:8']);
  server.answer('a11', 400, 'since then');
  page.as('local');
  await settle(wait);
  act(() => server.requests[0].release());
  await settle();
  expect(page.frames.at(-1)).toMatchObject({ live: true, open: ['a'] });
  act(() => { for (const request of server.requests) request.release(); });
  await settle();
  expect(page.frames.at(-1)!.a![0]).toBe('a11');
});

it('is gone after a sign-out, with what was still waiting to be stored', async () => {
  const server = fullServer();
  const page = open(server);
  await settle();
  act(() => page.list.toggle('a'));
  await settle();
  await act(async () => { await forgetLocalSnapshots(); });
  await settle(1_200);
  setLocalSnapshotPrincipal('local');
  expect(await readLocalSnapshot('topics:list', 1, (value) => value)).toBeNull();
  expect(await readExpandedProjects()).toEqual([]);
});

it('falls back to localStore offline for root and uncached expanded projects, without polluting topics:list or leaking on 403/reader switch', async () => {
  const storeTopic = async (id: string, projectId: string | null, minutes: number, visibility: WorkbenchSession['visibility'] = 'foreground') => {
    const ts = at(minutes);
    await recordLocalStorePage(
      beginLocalStoreRead(id),
      { kind: 'tail' },
      {
        messages: [{
          id: `msg_${id}`, session_id: id, type: 'result', author: 'agent', text: `Stored ${id}`,
          content: {}, metadata: {}, created_at: ts, updated_at: ts, delivered_at: null,
        } as WorkbenchMessage],
        next_before_id: null,
      },
      { id, project_id: projectId, scope_id: projectId, title: `Title ${id}`, visibility, pinned: false, agent_status: 'idle', last_active_at: ts, updated_at: ts, created_at: ts } as WorkbenchSession,
      { agents: [], default_agent_name: null, can_chat: true, chat_message_font_size: null },
    );
  };

  // First visit stores projects ['a', 'b'] with only root and 'a' opened; 'b' has no stored topics:list page.
  const server = await visit();

  // Seed localStore with a project 'b' chat, a Bot main chat (`ses_main`), and a background session.
  setLocalSnapshotPrincipal('local');
  await storeTopic('sesboffline1', 'b', 50);
  await storeTopic('ses_main', null, 60);
  await storeTopic('sesbgoffline1', 'b', 70, 'background');
  setLocalSnapshotPrincipal(null);

  // Offline: list and page reads fail with a network error.
  server.api.readTopicList = vi.fn().mockRejectedValue(new Error('offline'));
  server.api.readTopicPage = vi.fn().mockRejectedValue(new Error('offline'));

  const page = open(server);
  await settle();
  // Expanding project 'b' (which was never in topics:list) falls back to localStore.
  act(() => page.list.toggle('b'));
  await settle();
  const groupB = page.list.group('b');
  expect(groupB.rows?.map((row) => row.id)).toEqual(['sesboffline1']);
  expect(groupB.rows?.[0].capabilities).toEqual({ can_chat: true, can_move: false, can_edit: false });
  expect(groupB.error).toBe(false);

  // Hiding the page never writes synthetic offline rows into topics:list.
  vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden');
  act(() => { document.dispatchEvent(new Event('visibilitychange')); });
  vi.restoreAllMocks();
  await settle();
  const saved = await readLocalSnapshot('topics:list', 1, (value) => value as { pages: Record<string, unknown> });
  expect(saved?.pages?.b).toBeUndefined();

  // Switching to another reader never shows local's stored sessions offline.
  page.as('remote:bob');
  await settle();
  expect(page.list.group(null).rows).toBeNull();
  expect(page.list.group('b').rows).toBeNull();
  cleanup();

  // Without topics:list at all, root sessions stored in localStore still open offline (excluding Bots/background).
  await clearLocalSnapshots();
  setLocalSnapshotPrincipal('local');
  await storeTopic('sesrootoffline1', null, 80);
  await storeTopic('ses_main', null, 90);
  await storeTopic('sesrootbg1', null, 95, 'background');
  setLocalSnapshotPrincipal(null);
  const rootOnly = open(server);
  await settle();
  expect(rootOnly.list.group(null).rows?.map((row) => row.id)).toEqual(['sesrootoffline1']);
  expect(rootOnly.list.group(null).error).toBe(false);
  cleanup();

  // The same while the list's read only waits for its answer; its answer then replaces them.
  const waits: { unanswered?: () => void; answer?: (value: unknown) => void } = {};
  const slow = fullServer();
  const answers = slow.api.readTopicList;
  slow.api.readTopicList = vi.fn((places: Parameters<typeof answers>[0], options?: { onUnanswered?: () => void }) => {
    waits.unanswered = options?.onUnanswered;
    return new Promise((resolve) => { waits.answer = () => resolve(answers(places)); });
  }) as unknown as typeof answers;
  const waiting = open(slow);
  await settle();
  act(() => waits.unanswered!());
  await settle();
  expect(waiting.list.group(null).rows?.map((row) => row.id)).toEqual(['sesrootoffline1']);
  expect(waiting.list.group(null).error).toBe(false);
  await act(async () => { waits.answer!(null); });
  await settle();
  expect(waiting.list.group(null).rows?.map((row) => row.id)).not.toContain('sesrootoffline1');
  expect(waiting.list.group(null).rows?.length).toBeGreaterThan(0);
  cleanup();

  // After a 403 refusal, painted rows are cleared and a subsequent offline error must NOT refill from localStore.
  const refusedServer = await visit();
  setLocalSnapshotPrincipal('local');
  await storeTopic('sesrefused1', null, 85);
  setLocalSnapshotPrincipal(null);
  const authErr = Object.assign(new Error('forbidden'), { status: 403 });
  refusedServer.api.readTopicList = vi.fn()
    .mockRejectedValueOnce(authErr)
    .mockRejectedValueOnce(new Error('offline'));
  const refusedPage = open(refusedServer);
  await settle();
  expect(refusedPage.list.group(null).rows).toBeNull();
  act(() => refusedPage.list.reload(null));
  await settle();
  expect(refusedPage.list.group(null).rows).toBeNull();
  cleanup();

  // Failed Load-more on a live root keeps server cursor/hasMore intact, never writes offline rows to topics:list, and recovers cleanly.
  const liveServer = fullServer();
  for (let i = 2; i <= 20; i += 1) liveServer.put(`r${i + 10}`, { at: at(i) });
  setLocalSnapshotPrincipal('local');
  await storeTopic('sesghostroot1', null, 200);
  await storeTopic('r15', null, 5);
  setLocalSnapshotPrincipal(null);
  // Install the readTopicPage mock BEFORE open() copies server.api (finding C).
  const origReadPage = liveServer.api.readTopicPage;
  liveServer.api.readTopicPage = vi.fn()
    .mockRejectedValueOnce(new Error('500 transient'))
    .mockImplementation(origReadPage);
  const livePage = open(liveServer);
  await settle();
  expect(livePage.list.group(null).hasMore).toBe(true);
  act(() => livePage.list.loadMore(null));
  await settle();
  expect(livePage.list.group(null).rows?.some((row) => row.id === 'sesghostroot1')).toBe(true);
  expect(livePage.list.group(null).rows?.some((row) => row.id === 'r15')).toBe(true);
  expect(livePage.list.group(null).hasMore).toBe(true);
  // Persisting topics:list must NOT include synthetic offline row sesghostroot1.
  vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden');
  act(() => { document.dispatchEvent(new Event('visibilitychange')); });
  vi.restoreAllMocks();
  await settle();
  const rootSaved = await readLocalSnapshot('topics:list', 1, (value) => value as { pages: Record<string, { rows: Array<{ id: string }> }> });
  expect(rootSaved?.pages?.root?.rows.some((row) => row.id === 'sesghostroot1')).toBe(false);

  // Finding B: a live stream event in an offline-appended row (r15) promotes it out of
  // offlineRowIds so the next Load-more never strips it when it sorts above the cursor.
  act(() => {
    liveServer.answer('r15', 500, 'live answer in r15')();
  });
  await settle(600);
  act(() => livePage.list.loadMore(null));
  await settle();
  expect(livePage.list.group(null).rows?.some((row) => row.id === 'sesghostroot1')).toBe(false);
  expect(livePage.list.group(null).rows?.some((row) => row.id === 'r15')).toBe(true);
  expect(livePage.list.group(null).rows?.length).toBeGreaterThan(8);
  cleanup();

  // Finding A: a 403 on Load-more strips offline-appended rows from live groups so they
  // neither remain on screen nor get persisted into topics:list.
  const refuseMoreServer = fullServer();
  for (let i = 2; i <= 15; i += 1) refuseMoreServer.put(`r${i + 10}`, { at: at(i) });
  setLocalSnapshotPrincipal('local');
  await storeTopic('sesghostrefuse1', null, 200);
  setLocalSnapshotPrincipal(null);
  refuseMoreServer.api.readTopicPage = vi.fn()
    .mockRejectedValueOnce(new Error('502 transient'))
    .mockRejectedValueOnce(Object.assign(new Error('forbidden'), { status: 403 }));
  const refuseMorePage = open(refuseMoreServer);
  await settle();
  act(() => refuseMorePage.list.loadMore(null));
  await settle();
  expect(refuseMorePage.list.group(null).rows?.some((row) => row.id === 'sesghostrefuse1')).toBe(true);
  act(() => refuseMorePage.list.loadMore(null));
  await settle();
  expect(refuseMorePage.list.group(null).rows?.some((row) => row.id === 'sesghostrefuse1')).toBe(false);
  vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden');
  act(() => { document.dispatchEvent(new Event('visibilitychange')); });
  vi.restoreAllMocks();
  await settle();
  const afterRefuseSaved = await readLocalSnapshot('topics:list', 1, (value) => value as { pages: Record<string, { rows: Array<{ id: string }> }> });
  expect(afterRefuseSaved?.pages?.root?.rows.some((row) => row.id === 'sesghostrefuse1')).toBe(false);
  cleanup();

  // Intervening archive/move mutations arriving while a failed page read runs are replayed
  // against offline rows so archived/moved chats are never resurrected into their old place.
  const raceServer = await visit();
  setLocalSnapshotPrincipal('local');
  await storeTopic('sesarchivedrace1', 'b', 80);
  await storeTopic('sesmovedrace1', 'b', 81);
  await storeTopic('seskeptrace1', 'b', 82);
  setLocalSnapshotPrincipal(null);
  let failPageB: ((error: Error) => void) | null = null;
  raceServer.api.readTopicPage = vi.fn(({ place }) => {
    if (place === 'b') {
      return new Promise((_, reject) => {
        failPageB = reject;
      });
    }
    return Promise.reject(new Error('offline'));
  });
  raceServer.api.readTopicList = vi.fn().mockRejectedValue(new Error('offline'));
  const racePage = open(raceServer);
  await settle();
  act(() => racePage.list.toggle('b'));
  await settle();
  // While page read for 'b' is in flight, archive sesarchivedrace1 and move sesmovedrace1 to root.
  act(() => {
    raceServer.activity('sesarchivedrace1', 'archived');
    raceServer.tell((handler) => handler.onSessionActivity?.({
      session_id: 'sesmovedrace1', scope_id: null, event: 'moved', project_id: null, previous_project_id: 'b',
    }));
  });
  act(() => {
    failPageB?.(new Error('offline'));
  });
  await settle();
  expect(racePage.list.group('b').rows?.map((row) => row.id)).toEqual(['seskeptrace1']);
});
