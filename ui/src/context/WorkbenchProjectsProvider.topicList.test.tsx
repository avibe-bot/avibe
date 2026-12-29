// @vitest-environment jsdom
import { act, cleanup, render } from '@testing-library/react';
import { useEffect } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { at, sessionOf, topicServer } from '../lib/__fixtures__/topicServer';
import { createTopicListApi } from '../lib/apiClient/domains/topicListApi';
import { createApiTransport } from '../lib/apiClient/transport';
import type { TopicList, TopicPlace, TopicUnread } from '../lib/topicList/types';
import { useTopicList, useTopicListSearch, type TopicSearchFn } from '../lib/topicList/useTopicList';
import { useTopicUnread } from '../lib/topicList/useTopicUnread';
import { EXPERIMENTS_CHANGED_EVENT } from '../lib/experimentsChanged';
import { ApiError } from './ApiContext';
import { InstanceAuthorizationProvider } from './InstanceAuthorizationProvider';
import { useWorkbenchInbox } from './WorkbenchInboxContext';
import { WorkbenchInboxProvider } from './WorkbenchInboxProvider';
import { useWorkbenchProjectsTree, type WorkbenchProjectsTree } from './WorkbenchProjectsContext';
import { WorkbenchProjectsProvider } from './WorkbenchProjectsProvider';

// The one list of topics as the page holds it, against a server that speaks its
// wire. What can go wrong here is time: an answer from before an event, an event
// from before an answer, two moves of one chat, a stream that says a hundred things
// in a second. Each test names what the reader sees at the end of it.

const apiRef = { current: null as unknown };
vi.mock('./ApiContext', async () => {
  const actual = await vi.importActual<typeof import('./ApiContext')>('./ApiContext');
  return { ...actual, useApi: () => apiRef.current };
});
vi.mock('./ToastContext', async (importOriginal) => ({
  ...(await importOriginal<typeof import('./ToastContext')>()),
  useToast: () => ({ showToast: vi.fn() }),
}));
vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));

type Server = ReturnType<typeof topicServer>;

/** The page: the Inbox and the list, for a reader whose session says ``on``. */
function open(server: Server, { on = true, place, more = {} }: { on?: boolean; place?: TopicPlace; more?: Record<string, unknown> } = {}) {
  const inbox = () => Object.fromEntries([...server.chats.values()].filter((chat) => chat.unread > 0).map((chat) => [chat.id, chat.unread]));
  apiRef.current = {
    ...server.api,
    listInbox: vi.fn(async () => ({ sessions: [], next_cursor: null, unread_by_session: inbox() })),
    getSession: vi.fn(async (id: string) => sessionOf(server.chats.get(id)!)),
    getWorkbenchProjectsBootstrap: vi.fn(async () => ({ projects: [], sessions: {} })),
    listSessions: vi.fn(async () => ({ sessions: [], next_before_id: null })),
    ...more,
  };
  const page = {
    list: null as unknown as TopicList,
    search: null as unknown as TopicSearchFn,
    unread: null as unknown as TopicUnread,
    tree: null as unknown as WorkbenchProjectsTree,
    inboxTotal: 0,
  };
  const Probe = ({ place: shown }: { place?: TopicPlace }) => {
    const list = useTopicList({ place: shown });
    const search = useTopicListSearch();
    const unread = useTopicUnread();
    const tree = useWorkbenchProjectsTree();
    const { totalUnread } = useWorkbenchInbox({ feed: false });
    useEffect(() => { Object.assign(page, { list, search, unread, tree, inboxTotal: totalUnread }); });
    return null;
  };
  const app = (topicList: boolean, shown: TopicPlace | undefined) => (
    <WorkbenchInboxProvider>
      <WorkbenchProjectsProvider>
        <InstanceAuthorizationProvider session={{ remote: false, instance_kind: null, topic_list: topicList }}>
          <Probe place={shown} />
        </InstanceAuthorizationProvider>
      </WorkbenchProjectsProvider>
    </WorkbenchInboxProvider>
  );
  const view = render(app(on, place));
  return Object.assign(page, {
    turn: (next: boolean) => view.rerender(app(next, place)),
    /** Put one place on screen by itself, as the page of all its topics does. */
    show: (next: TopicPlace) => view.rerender(app(on, next)),
  });
}

/** Let everything that is due happen, for this long. */
const pass = (ms = 0) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
const SETTLED = 2_000;

const ids = (page: { list: TopicList }, place: TopicPlace) => page.list.group(place).rows?.map((row) => row.id) ?? null;
const words = (page: { list: TopicList }, place: TopicPlace, id: string) =>
  page.list.group(place).rows?.find((row) => row.id === id)?.sentence?.text ?? null;

beforeEach(() => { vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] }); });
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

/** Two Projects with ``a`` open and read, and whatever the test puts there first. */
async function openedPage(fill: (server: Server) => void, options?: Parameters<typeof open>[1]) {
  const server = topicServer({ projects: ['a', 'b'] });
  fill(server);
  const page = open(server, options);
  await pass(SETTLED);
  act(() => page.list.toggle('a'));
  await pass(SETTLED);
  server.requests.length = 0;
  return { server, page };
}
const many = (server: Server, count: number, place: TopicPlace) => {
  for (let index = 1; index <= count; index += 1) server.put(`${place}${String(index).padStart(3, '0')}`, { place, at: at(index) });
};

describe('what the list shows', () => {
  it('is the root and the Projects at once, and a Project\'s rows when it is opened, with all that it has', async () => {
    const server = topicServer({ projects: ['a', 'b'] });
    server.put('r1', { at: at(5) });
    many(server, 12, 'a');
    const page = open(server);
    await pass(SETTLED);
    expect(page.list.projects?.map((project) => project.id)).toEqual(['a', 'b']);
    expect(ids(page, null)).toEqual(['r1']);
    expect(ids(page, 'a')).toBeNull();
    expect(page.list.group('a').total).toBe(12);

    act(() => page.list.toggle('a'));
    expect(page.list.group('a').loading).toBe(true);
    await pass(SETTLED);
    expect(ids(page, 'a')).toHaveLength(8);
    expect(ids(page, 'a')![0]).toBe('a012');
    expect(page.list.group('a')).toMatchObject({ total: 12, hasMore: true, loading: false, error: false });

    act(() => page.list.loadMore('a'));
    await pass(SETTLED);
    expect(ids(page, 'a')).toHaveLength(12);
    expect(page.list.group('a').hasMore).toBe(false);
    expect(server.asked()).toEqual(['list root:8', 'page a:8', 'page a:30 on']);
  });

  it('offers the read again when it failed, and keeps what it had', async () => {
    const { server, page } = await openedPage((put) => { many(put, 2, 'a'); });
    server.server.failing = new Error('no network');
    act(() => page.list.reload(null));
    await pass(SETTLED);
    expect(page.list.projectsError).toBe('no network');
    expect(ids(page, 'a')).toEqual(['a002', 'a001']);
    act(() => page.list.toggle('b'));
    await pass(SETTLED);
    expect(page.list.group('b')).toMatchObject({ rows: null, error: true, loading: false });

    server.server.failing = null;
    act(() => page.list.reload(null));
    await pass(SETTLED);
    expect(page.list.projectsError).toBeNull();
    expect(page.list.group('b')).toMatchObject({ rows: [], error: false });
  });
});

describe('what the stream says', () => {
  it('moves a topic up with its new sentence, without a read', async () => {
    const { server, page } = await openedPage((put) => { many(put, 3, 'a'); });
    act(server.answer('a001', 60, 'the new answer'));
    expect(ids(page, 'a')).toEqual(['a001', 'a003', 'a002']);
    expect(words(page, 'a', 'a001')).toBe('the new answer');
    await pass(SETTLED);
    expect(server.asked()).toEqual([]);
  });

  it('says the words the reader just sent, and keeps them while the Agent works', async () => {
    const { server, page } = await openedPage((put) => { many(put, 2, 'a'); });
    const said = { text: 'do it', message_id: 'mine', at: at(60), speaker: { kind: 'you' as const } };
    act(() => server.activity('a001', 'user_message', { project_id: 'a', sorted_at: at(60), sentence: said }));
    expect(ids(page, 'a')).toEqual(['a001', 'a002']);
    expect(page.list.group('a').rows![0]).toMatchObject({ sentence: said, sorted_at: at(60) });
    act(() => server.activity('a001', 'agent_activity', { project_id: 'a', sorted_at: at(60) }));
    expect(page.list.group('a').rows![0].sentence).toEqual(said);
    await pass(SETTLED);
    expect(server.asked()).toEqual([]);
  });

  it('is not undone by an answer from before it', async () => {
    const { server, page } = await openedPage((put) => { many(put, 3, 'a'); });
    server.server.holding = true;
    act(() => page.list.reload(null));
    await pass();
    // Asked, and answered from what stood then; all of this happens before it lands.
    act(server.answer('a001', 60, 'first words', { message: 'm', revision: 1 }));
    act(server.answer('a001', 61, 'rewritten', { message: 'm', revision: 2 }));
    act(() => server.activity('a002', 'updated', { title: 'New title', pinned: true }));
    act(() => { server.chats.delete('a003'); server.activity('a003', 'archived', { project_id: 'a' }); });
    act(() => server.tell((to) => to.onSessionStatus?.({ session_id: 'a001', agent_status: 'running' })));
    act(() => server.requests[0].release());
    await pass();
    expect(ids(page, 'a')).toEqual(['a002', 'a001']);
    expect(words(page, 'a', 'a001')).toBe('rewritten');
    expect(page.list.group('a').rows).toMatchObject([{ title: 'New title', pinned: true }, { agent_status: 'running' }]);
  });

  it('is read again when more happened than is worth keeping for one answer', async () => {
    const { server, page } = await openedPage((put) => { many(put, 3, 'a'); });
    server.server.holding = true;
    act(() => page.list.reload(null));
    await pass();
    for (let round = 0; round < 600; round += 1) act(server.answer('a001', 60 + round, `words ${round}`));
    server.server.holding = false;
    act(() => server.requests[0].release());
    await pass(SETTLED);
    expect(server.asked()).toEqual(['list root:8 a:8', 'list root:8 a:8']);
    expect(words(page, 'a', 'a001')).toBe('words 599');
  });

  it('stands in its newest words, also when an answer already had them and an older event is applied to it', async () => {
    const { server, page } = await openedPage((put) => { many(put, 2, 'a'); });
    server.answer('a001', 60, 'first words', { message: 'm1' });
    const older = server.inboxEvent('a001');
    // The second answer, in the same second. The read has it; its event is still to come.
    const newer = server.answer('a001', 60, 'second words', { message: 'm2' });
    server.server.holding = true;
    act(() => page.list.reload(null));
    await pass();
    act(older);
    act(() => server.requests[0].release());
    await pass();
    act(newer);
    expect(words(page, 'a', 'a001')).toBe('second words');
    // Taken back while a read is out that still has it.
    act(() => page.list.reload(null));
    await pass();
    act(server.answer('a001', 60, 'first words', { message: 'm1' }));
    act(() => server.requests[1].release());
    await pass();
    expect(words(page, 'a', 'a001')).toBe('first words');
  });

  it('is a hundred things in a second and one read', async () => {
    const { server, page } = await openedPage((put) => { many(put, 30, 'a'); });
    // None of these is among the eight rows held.
    for (let round = 0; round < 100; round += 1) {
      act(server.answer(`a0${String((round % 20) + 1).padStart(2, '0')}`, 100 + round, `words ${round}`));
      await pass(10);
    }
    await pass(SETTLED);
    expect(server.asked()).toEqual(['list root:8 a:8']);
    expect(words(page, 'a', 'a020')).toBe('words 99');
  });

  it('reads only the row of a chat the page does not hold', async () => {
    const { server, page } = await openedPage((put) => { many(put, 12, 'a'); });
    act(server.answer('a001', 60, 'from far down'));
    await pass(SETTLED);
    expect(server.asked()).toEqual(['row a001']);
    expect(ids(page, 'a')!.slice(0, 2)).toEqual(['a001', 'a012']);
    expect(page.list.group('a').total).toBe(12);
  });

  it('reads a chat that may be pinned when the pinned ones go on past the rows held', async () => {
    const { server, page } = await openedPage((put) => {
      many(put, 12, 'a');
      for (const chat of put.chats.values()) chat.pinned = chat.id !== 'a001';
    });
    act(server.answer('a002', 60, 'pinned, from further down'));
    await pass(SETTLED);
    expect(ids(page, 'a')![0]).toBe('a002');
    act(server.answer('a001', 61, 'not pinned'));
    await pass(SETTLED);
    expect(ids(page, 'a')).not.toContain('a001');
    expect(server.asked()).toEqual(['row a002', 'row a001']);
  });

  it('counts a chat made in another window once when its first answer comes at once', async () => {
    const { server, page } = await openedPage((put) => { many(put, 12, 'a'); });
    server.put('new', { place: 'a', at: at(60) });
    act(() => server.activity('new', 'created'));
    act(server.answer('new', 61, 'already', { unread: 1 }));
    await pass(SETTLED);
    expect(ids(page, 'a')![0]).toBe('new');
    expect(page.list.group('a').total).toBe(13);
    expect(server.asked()).toEqual(['row new']);
  });

  it('does not read for a chat of a closed Project, nor for one that is not of this list', async () => {
    const { server } = await openedPage((put) => { many(put, 2, 'b'); });
    act(server.answer('b001', 60, 'unseen'));
    act(() => server.tell((to) => to.onInboxSessionUpdated?.({
      session_id: 'partner-main', scope_id: null, project_id: null, project_name: null, title: 'Partner', last_activity_at: at(60),
      last_message_author: 'agent', preview_text: 'hello', preview_at: at(60), unread_count: 1, unread: true,
    })));
    await pass(SETTLED);
    expect(server.asked()).toEqual([]);
  });

  it('brings a chat made in another window, and takes an archived one', async () => {
    const { server, page } = await openedPage((put) => { many(put, 2, 'a'); });
    server.put('new', { place: 'a', at: at(60) });
    act(() => server.activity('new', 'created'));
    await pass(SETTLED);
    expect(ids(page, 'a')).toEqual(['new', 'a002', 'a001']);
    expect(page.list.group('a').total).toBe(3);

    act(() => server.activity('a002', 'archived'));
    expect(ids(page, 'a')).toEqual(['new', 'a001']);
    expect(page.list.group('a').total).toBe(2);
  });

  it('takes a chat moved in another window from its place to the other, and lets go of one that moved out of sight', async () => {
    const { server, page } = await openedPage((put) => { many(put, 2, 'a'); put.put('r1', { at: at(1) }); });
    act(server.movedElsewhere('a002', null));
    expect([ids(page, 'a'), ids(page, null)]).toEqual([['a001'], ['a002', 'r1']]);
    expect([page.list.group('a').total, page.list.group(null).total]).toEqual([1, 2]);

    // Into a Project this reader may not read: only where it was is said.
    act(() => server.tell((to) => to.onSessionActivity?.({ session_id: 'r1', scope_id: null, event: 'moved', previous_project_id: null })));
    expect(ids(page, null)).toEqual(['a002']);
    expect(server.asked()).toEqual([]);
  });
});

describe('what the reader does to a topic', () => {
  const session = (server: Server, id: string) => sessionOf(server.chats.get(id)!);
  const withWrites = async () => {
    const writes = {
      createSession: vi.fn(async ({ project_id: place }: { project_id: string | null }) => {
        server.put('made', { place, at: at(200), title: 'Made here' });
        return { ...session(server, 'made'), created_at: at(200) };
      }),
      updateSession: vi.fn(async (id: string, fields: { title?: string; pinned?: boolean }) => {
        Object.assign(server.chats.get(id)!, fields);
        return session(server, id);
      }),
      archiveSession: vi.fn(async (id: string) => { server.chats.delete(id); }),
      forkSession: vi.fn(async (id: string) => {
        server.put('fork', { place: server.chats.get(id)!.place, at: at(210), title: 'Fork' });
        return { ...session(server, 'fork'), created_at: at(210) };
      }),
    };
    const { server, page } = await openedPage((put) => {
      many(put, 12, 'a');
      put.answer('a012', 100, 'its words');
      put.put('r1', { at: at(3) });
    }, { more: writes });
    return { server, page };
  };

  it('rename and pin leave it its words and its time', async () => {
    const { server, page } = await withWrites();
    await act(async () => { await page.tree.setSessionPinned('a', 'a009', true); });
    await act(async () => { await page.tree.setSessionPinned('a', 'a012', true); });
    await act(async () => { await page.tree.renameSession('a', 'a012', 'Renamed'); });
    await act(async () => { await page.tree.renameSession(null, 'r1', 'Root, renamed'); });
    expect(ids(page, 'a')!.slice(0, 3)).toEqual(['a012', 'a009', 'a011']);
    expect(page.list.group('a').rows![0]).toMatchObject({ title: 'Renamed', sorted_at: at(100), sentence: { text: 'its words' } });
    expect(page.list.group(null).rows![0].title).toBe('Root, renamed');
    await pass(SETTLED);
    expect(server.asked()).toEqual([]);
  });

  it('a new one and a fork stand on top at once, and are read once for the rest', async () => {
    const { server, page } = await withWrites();
    await act(async () => { await page.tree.createSessionForProject('a'); });
    expect(ids(page, 'a')![0]).toBe('made');
    expect(page.list.group('a').total).toBe(13);
    act(() => server.activity('made', 'created'));
    await pass(SETTLED);
    expect(server.asked()).toEqual(['row made']);
    expect(page.list.group('a').rows![0].capabilities.can_move).toBe(true);
    expect(page.list.group('a').total).toBe(13);

    await act(async () => { await page.tree.forkSession(null, 'r1'); });
    expect(ids(page, null)).toEqual(['fork', 'r1']);
  });

  it('a new one in no Project stands on top of the root at once, and in no Project', async () => {
    const { page } = await withWrites();
    let made: { id: string } | null = null;
    await act(async () => { made = await page.tree.createSessionForProject(null); });
    expect(made).toMatchObject({ id: 'made' });
    expect(ids(page, null)).toEqual(['made', 'r1']);
    expect(ids(page, 'a')).not.toContain('made');
    expect(page.list.group('a').total).toBe(12);
  });

  it('archive takes it out once, however often it is told', async () => {
    const { server, page } = await withWrites();
    await act(async () => { await page.tree.archiveSession('a', 'a012'); });
    act(() => server.activity('a012', 'archived', { project_id: 'a' }));
    expect(ids(page, 'a')).not.toContain('a012');
    expect(page.list.group('a').total).toBe(11);
    await pass(SETTLED);
    // Seven rows of a longer Project are filled up again, in one read.
    expect(server.asked()).toEqual(['list root:8 a:8']);
    expect(ids(page, 'a')).toHaveLength(8);

    // With more rows than that held there is nothing left to ask.
    for (let index = 20; index < 60; index += 1) server.put(`a0${index}`, { place: 'a', at: at(index) });
    act(() => { page.list.loadMore('a'); page.list.reload(null); });
    await pass(SETTLED);
    server.requests.length = 0;
    const { total } = page.list.group('a');
    await act(async () => { await page.tree.archiveSession('a', 'a059'); });
    act(() => server.activity('a059', 'archived', { project_id: 'a' }));
    await pass(SETTLED);
    expect(page.list.group('a')).toMatchObject({ total: total - 1, hasMore: true });
    expect(server.asked()).toEqual([]);
  });

  it('a row read on its own neither puts it back where it stood nor undoes a rename', async () => {
    const reads: ((value: unknown) => void)[] = [];
    const { server, page } = await openedPage((put) => { many(put, 2, 'a'); for (const chat of put.chats.values()) chat.native = null; }, {
      more: { getSession: vi.fn(() => new Promise((resolve) => { reads.push(resolve); })) },
    });
    act(server.answer('a002', 80, 'its words'));
    const early = sessionOf(server.chats.get('a002')!);
    act(() => server.tell((to) => to.onTurnEnd?.({ session_id: 'a002' })));
    act(server.movedElsewhere('a002', null));
    act(() => server.activity('a002', 'updated', { title: 'Renamed' }));
    await act(async () => { reads[0](early); });
    expect(page.list.group(null).rows).toMatchObject([{ id: 'a002', project_id: null, title: 'Renamed' }]);
    // It is asked again, and even that answer may be from before the move.
    await act(async () => { reads[1]({ ...early, title: 'Renamed', native_session_id: 'bound' }); });
    expect(page.list.group(null).rows).toMatchObject([{ id: 'a002', project_id: null, title: 'Renamed', native_session_id: 'bound' }]);
    // Such a read knows nothing of the row's words and time, and takes none away.
    expect(page.list.group(null).rows).toMatchObject([{ sentence: { text: 'its words' }, sorted_at: at(80) }]);
    expect(ids(page, 'a')).toEqual(['a001']);

    // Nor does it bring back what a list read since then has corrected.
    act(() => server.tell((to) => to.onTurnEnd?.({ session_id: 'a001' })));
    server.chats.get('a001')!.title = 'Renamed in a gap';
    act(() => server.tell((to) => to.onConnected?.()));
    await pass();
    await act(async () => { reads[2]?.({ ...sessionOf(server.chats.get('a001')!), title: 'Topic a001' }); });
    expect(page.list.group('a').rows![0].title).toBe('Renamed in a gap');
  });
});

describe('the list comes back', () => {
  it('after a gap at the length every open place had, in one read, and closed Projects are read when they open', async () => {
    const { server, page } = await openedPage((put) => { many(put, 50, 'a'); many(put, 9, 'b'); many(put, 9, null); });
    act(() => { page.list.loadMore('a'); page.list.loadMore(null); page.list.toggle('b'); });
    await pass(SETTLED);
    act(() => page.list.toggle('b'));
    server.requests.length = 0;

    server.chats.get('a001')!.at = at(500);
    server.chats.get('b001')!.at = at(500);
    act(() => server.tell((to) => to.onConnected?.()));
    await pass(SETTLED);
    expect(server.asked()).toEqual(['list root:9 a:38']);
    expect(ids(page, 'a')).toHaveLength(38);
    expect(ids(page, 'a')![0]).toBe('a001');

    act(() => page.list.toggle('b'));
    await pass(SETTLED);
    expect(ids(page, 'b')![0]).toBe('b001');
  });

  it('longer than one request answers, too', async () => {
    const { server, page } = await openedPage((put) => { many(put, 260, 'a'); });
    for (let round = 0; round < 8; round += 1) {
      act(() => page.list.loadMore('a'));
      await pass();
    }
    const length = ids(page, 'a')!.length;
    expect(length).toBeGreaterThan(200);
    act(() => server.tell((to) => to.onConnected?.()));
    await pass(SETTLED);
    expect(ids(page, 'a')).toHaveLength(length);
  });

  it('is not taken back by a page or a row that was asked for before it and lands after it', async () => {
    const { server, page } = await openedPage((put) => { many(put, 3, 'b'); many(put, 12, 'a'); });
    server.server.holding = true;
    act(() => page.list.toggle('b'));
    act(server.answer('a001', 60, 'from far down'));
    await pass(SETTLED);
    expect(server.asked()).toEqual(['page b:8', 'row a001']);
    // What happens in a gap is told by nobody; the read after it knows.
    Object.assign(server.chats.get('b001')!, { title: 'Renamed in the gap', at: at(90) });
    Object.assign(server.chats.get('a001')!, { title: 'Renamed too' });
    server.chats.delete('b002');
    act(() => server.tell((to) => to.onConnected?.()));
    await pass();
    act(() => server.requests[2].release());
    await pass();
    act(() => { server.requests[0].release(); server.requests[1].release(); });
    await pass(SETTLED);
    expect(ids(page, 'b')).toEqual(['b001', 'b003']);
    expect(page.list.group('b')).toMatchObject({ total: 2, loading: false, rows: [{ title: 'Renamed in the gap' }, {}] });
    expect(page.list.group('a').rows![0]).toMatchObject({ id: 'a001', title: 'Renamed too' });
  });

  it('is newer than the page of a Project that was closed again meanwhile', async () => {
    const { server, page } = await openedPage((put) => { many(put, 2, 'b'); });
    server.server.holding = true;
    act(() => page.list.toggle('b'));
    await pass();
    act(() => page.list.toggle('b'));
    server.put('new', { place: 'b', at: at(60), unread: 2 });
    act(() => server.tell((to) => to.onConnected?.()));
    await pass();
    act(() => server.requests[1].release());
    await pass();
    act(() => server.requests[0].release());
    server.server.holding = false;
    await pass(SETTLED);
    expect(server.asked()).toEqual(['page b:8', 'list root:8 a:8']);
    expect(page.list.group('b').total).toBe(3);
    act(() => page.list.toggle('b'));
    await pass(SETTLED);
    expect(ids(page, 'b')).toEqual(['new', 'b002', 'b001']);
  });

  it('asks for nothing more of a long place once the switch is off', async () => {
    const { server, page } = await openedPage((put) => { many(put, 500, 'a'); });
    for (let round = 0; round < 15; round += 1) {
      act(() => page.list.loadMore('a'));
      await pass();
    }
    server.requests.length = 0;
    server.server.holding = true;
    act(() => server.tell((to) => to.onConnected?.()));
    await pass();
    act(() => server.requests[0].release());
    await pass();
    expect(server.asked()).toHaveLength(2);
    act(() => page.turn(false));
    server.server.holding = false;
    act(() => server.requests[1].release());
    await pass(SETTLED);
    expect(server.asked()).toHaveLength(2);
  });

  it('says that the switch is off when a row is refused for it', async () => {
    const { server } = await openedPage((put) => { many(put, 12, 'a'); });
    const heard = vi.fn();
    window.addEventListener(EXPERIMENTS_CHANGED_EVENT, heard);
    server.server.failing = new ApiError('off', 409, 'topic_list_disabled');
    act(server.answer('a001', 60, 'from far down'));
    await pass(SETTLED);
    window.removeEventListener(EXPERIMENTS_CHANGED_EVENT, heard);
    expect(server.asked()).toEqual(['row a001']);
    expect(heard).toHaveBeenCalledTimes(1);
  });

  it('keeps a chat that a page brought back, when an older read of it says there is none', async () => {
    const { server, page } = await openedPage((put) => { many(put, 2, 'a'); });
    const back = server.put('back', { place: 'a', at: at(50) });
    server.chats.delete('back');
    server.server.holding = true;
    act(() => server.activity('back', 'created', { project_id: 'a' }));
    await pass(SETTLED);
    expect(server.asked()).toEqual(['row back']);
    server.chats.set('back', back);
    act(() => page.list.reload('a'));
    await pass();
    act(() => server.requests[1].release());
    await pass();
    expect(ids(page, 'a')).toEqual(['back', 'a002', 'a001']);
    act(() => server.requests[0].release());
    await pass(SETTLED);
    expect(ids(page, 'a')).toEqual(['back', 'a002', 'a001']);
    expect(page.list.group('a').total).toBe(3);
  });

  it('ends right when a Project is opened while the list is being read, and the older answer lands last', async () => {
    const { server, page } = await openedPage((put) => { many(put, 10, 'b'); });
    server.server.holding = true;
    act(() => page.list.reload(null));
    await pass();
    // A gap: nothing tells of the new chat.
    server.put('new', { place: 'b', at: at(60) });
    act(() => page.list.toggle('b'));
    await pass();
    act(() => server.requests[1].release());
    await pass();
    expect(page.list.group('b')).toMatchObject({ total: 11 });
    server.server.holding = false;
    act(() => server.requests[0].release());
    await pass(SETTLED);
    expect(page.list.group('b')).toMatchObject({ total: 11, loading: false });
    expect(ids(page, 'b')![0]).toBe('new');
    expect(server.asked()).toEqual(['list root:8 a:8', 'page b:8', 'list root:8 a:8 b:8']);
  });

  it('ends right when the pages of two Projects cross over a chat that went from one to the other', async () => {
    const { server, page } = await openedPage((put) => { many(put, 2, 'a'); many(put, 2, 'b'); });
    server.server.holding = true;
    act(() => page.list.reload('a'));
    await pass();
    server.chats.get('a002')!.place = 'b';
    act(() => page.list.toggle('b'));
    await pass();
    act(() => server.requests[1].release());
    await pass();
    server.server.holding = false;
    act(() => server.requests[0].release());
    await pass(SETTLED);
    expect([ids(page, 'a'), ids(page, 'b')]).toEqual([['a001'], ['b002', 'a002', 'b001']]);
    expect([page.list.group('a').total, page.list.group('b').total]).toEqual([1, 3]);
  });

  it('has a chat that spoke while the first rows were still being read', async () => {
    const server = topicServer({ projects: ['a', 'b'] });
    many(server, 9, null);
    many(server, 12, 'a');
    server.server.holding = true;
    const page = open(server);
    await pass();
    act(server.answer('null001', 60, 'at the root'));
    act(() => server.requests[0].release());
    server.server.holding = false;
    await pass(SETTLED);
    expect(ids(page, null)![0]).toBe('null001');

    server.server.holding = true;
    act(() => page.list.toggle('a'));
    await pass();
    act(server.answer('a001', 70, 'in a'));
    act(() => server.requests.at(-1)!.release());
    server.server.holding = false;
    await pass(SETTLED);
    expect(ids(page, 'a')![0]).toBe('a001');
  });

  it('shows a Project that was closed meanwhile as it is, when it opens again', async () => {
    const { server, page } = await openedPage((put) => { many(put, 12, 'a'); });
    act(() => page.list.toggle('a'));
    act(server.answer('a001', 60, 'while it was closed'));
    await pass(SETTLED);
    expect(server.asked()).toEqual([]);
    act(() => page.list.toggle('a'));
    await pass(SETTLED);
    expect(ids(page, 'a')![0]).toBe('a001');
    expect(server.asked()).toEqual(['page a:8']);
  });

  it('keeps the page the reader loaded while the read was out', async () => {
    const { server, page } = await openedPage((put) => { many(put, 60, 'a'); });
    server.server.holding = true;
    act(() => server.tell((to) => to.onConnected?.()));
    await pass();
    act(() => page.list.loadMore('a'));
    await pass();
    act(() => server.requests[1].release());
    await pass();
    expect(ids(page, 'a')).toHaveLength(38);
    server.server.holding = false;
    act(() => server.requests[0].release());
    await pass(SETTLED);
    expect(ids(page, 'a')).toHaveLength(38);
    expect(new Set(ids(page, 'a')).size).toBe(38);
  });

  it('is empty at once when the authorization changes, and what was under way brings nothing back', async () => {
    const { server, page } = await openedPage((put) => { many(put, 3, 'a'); put.put('r1'); });
    server.server.holding = true;
    act(() => page.list.reload(null));
    await pass();
    server.chats.clear();
    server.server.projects = ['b'];
    act(() => server.tell((to) => to.onAuthorizationChanged?.({})));
    expect(page.list.projects).toBeNull();
    expect([ids(page, null), ids(page, 'a')]).toEqual([null, null]);
    await pass();
    act(() => server.requests[0].release());
    await pass();
    expect(page.list.projects).toBeNull();
    act(() => { for (const request of server.requests) request.release(); });
    await pass(SETTLED);
    expect(page.list.projects?.map((project) => project.id)).toEqual(['b']);
    expect([ids(page, null), ids(page, 'a')]).toEqual([[], null]);
  });
});

describe('the page of all topics of one Project', () => {
  it('keeps them current though the Project is closed in the list, and lets go when it is left', async () => {
    const { server, page } = await openedPage((put) => { many(put, 12, 'b'); });
    act(() => page.show('b'));
    await pass(SETTLED);
    expect(page.list.isOpen('b')).toBe(false);
    expect(ids(page, 'b')).toHaveLength(8);
    // Not held, and it comes into view; then a gap.
    act(server.answer('b001', 60, 'from far down'));
    await pass(SETTLED);
    expect(ids(page, 'b')![0]).toBe('b001');
    server.chats.get('b003')!.at = at(90);
    act(() => server.tell((to) => to.onConnected?.()));
    await pass(SETTLED);
    expect(ids(page, 'b')![0]).toBe('b003');
    expect(server.asked()).toEqual(['page b:8', 'row b001', 'list root:8 a:8 b:9']);

    act(() => page.show(null));
    server.requests.length = 0;
    act(server.answer('b002', 99, 'nobody looks'));
    act(() => server.tell((to) => to.onConnected?.()));
    await pass(SETTLED);
    expect(server.asked()).toEqual(['list root:8 a:8']);
  });

  it('opened on its own address, comes with the first read of the list', async () => {
    const server = topicServer({ projects: ['a', 'b'] });
    many(server, 12, 'b');
    const page = open(server, { place: 'b' });
    await pass(SETTLED);
    expect(ids(page, 'b')).toHaveLength(8);
    expect(server.asked()).toEqual(['list root:8 b:8']);
  });
});

describe('moving a topic', () => {
  const twoOpen = async (more?: Parameters<typeof open>[1]) => {
    const opened = await openedPage((put) => { many(put, 2, 'a'); put.put('b1', { place: 'b', at: at(1) }); }, more);
    act(() => opened.page.list.toggle('b'));
    await pass(SETTLED);
    opened.server.requests.length = 0;
    return opened;
  };
  const where = (page: { list: TopicList }, id: string) => [null, 'a', 'b'].filter((place) => ids(page, place)?.includes(id));

  it('shows it at its new place before the server has answered', async () => {
    const { server, page } = await twoOpen();
    server.server.holding = true;
    let result: unknown = null;
    act(() => { void page.list.move('a002', 'b').then((value) => { result = value; }); });
    expect([ids(page, 'a'), ids(page, 'b')]).toEqual([['a001'], ['a002', 'b1']]);
    expect([page.list.group('a').total, page.list.group('b').total]).toEqual([1, 2]);
    expect(page.list.group('b').rows![0].project_id).toBe('b');
    expect(result).toBeNull();
    act(() => server.requests[0].release());
    await pass();
    expect(result).toBe('moved');
    // Its own event says it once more.
    act(server.movedElsewhere('a002', 'b'));
    expect([page.list.group('a').total, page.list.group('b').total]).toEqual([1, 2]);
  });

  it('fills the place it left up again, when there is more of it', async () => {
    const { server, page } = await openedPage((put) => { many(put, 9, null); });
    expect(ids(page, null)).toHaveLength(8);
    act(() => { void page.list.move('null009', 'b'); });
    await pass(SETTLED);
    act(server.movedElsewhere('null009', 'b'));
    await pass(SETTLED);
    expect(ids(page, null)).toEqual(['null008', 'null007', 'null006', 'null005', 'null004', 'null003', 'null002', 'null001']);
    expect(server.asked()).toEqual(['move null009 b', 'list root:8 a:8']);
  });

  it('takes it back when it failed, to where it stands by then', async () => {
    const { server, page } = await twoOpen();
    server.server.failing = new Error('no network');
    server.server.holding = true;
    let result: unknown = null;
    act(() => { void page.list.move('a002', 'b').then((value) => { result = value; }); });
    expect(where(page, 'a002')).toEqual(['b']);
    // Another window moved it meanwhile, and it got an answer there.
    act(server.movedElsewhere('a002', null));
    act(server.answer('a002', 90, 'said at the root'));
    expect(where(page, 'a002')).toEqual(['b']);
    act(() => server.requests[0].release());
    await pass();
    expect(result).toBe('failed');
    expect(where(page, 'a002')).toEqual([null]);
    expect(words(page, null, 'a002')).toBe('said at the root');
  });

  it('asks before a shared Project without having moved anything, and moves on a yes', async () => {
    const { server, page } = await twoOpen();
    server.shared.add('b');
    const move = async (options?: { confirmShared?: boolean }) => {
      let result: unknown = null;
      act(() => { void page.list.move('a002', 'b', options).then((value) => { result = value; }); });
      await pass();
      return result;
    };
    expect(await move()).toBe('ask-shared');
    expect(where(page, 'a002')).toEqual(['a']);
    expect(server.chats.get('a002')!.place).toBe('a');
    expect(await move({ confirmShared: true })).toBe('moved');
    expect(where(page, 'a002')).toEqual(['b']);
    expect(server.asked()).toEqual(['move a002 b', 'move a002 b confirmed']);
  });

  it('twice in a row ends where the last one said, whatever comes back when', async () => {
    const { server, page } = await twoOpen();
    server.server.holding = true;
    const results: unknown[] = [];
    act(() => {
      void page.list.move('a002', 'b').then((value) => results.push(value));
      void page.list.move('a002', null).then((value) => results.push(value));
    });
    expect(where(page, 'a002')).toEqual([null]);
    expect(server.asked()).toEqual(['move a002 b']);
    const said = server.movedElsewhere('a002', 'b');
    act(() => server.requests[0].release());
    await pass();
    act(said);
    expect(where(page, 'a002')).toEqual([null]);
    act(() => server.requests[1].release());
    await pass();
    expect(server.chats.get('a002')!.place).toBeNull();
    expect(where(page, 'a002')).toEqual([null]);
    expect(results).toEqual(['moved', 'moved']);
    // The stream tells the last move, and after it another window's.
    act(server.movedElsewhere('a002', null));
    act(server.movedElsewhere('a002', 'b'));
    expect(where(page, 'a002')).toEqual(['b']);
  });

  it('outranks an earlier move of another window that is told while it is under way', async () => {
    const { server, page } = await twoOpen();
    const earlier = server.movedElsewhere('a002', null);
    server.server.holding = true;
    act(() => { void page.list.move('a002', 'b'); });
    act(earlier);
    act(() => server.requests[0].release());
    await pass();
    expect(where(page, 'a002')).toEqual(['b']);
  });

  it('is not shown at an earlier place again when the stream is behind the answers', async () => {
    const { server, page } = await twoOpen();
    act(() => { void page.list.move('a002', 'b'); });
    await pass();
    const first = server.movedElsewhere('a002', 'b');
    act(() => { void page.list.move('a002', null); });
    await pass();
    act(first);
    expect(where(page, 'a002')).toEqual([null]);
    act(server.movedElsewhere('a002', null));
    expect(where(page, 'a002')).toEqual([null]);
  });

  it('goes on with another window after a gap that swallowed the word of its own move', async () => {
    const { server, page } = await twoOpen();
    act(() => { void page.list.move('a002', 'b'); });
    await pass();
    // The stream broke before it told that move. It is back; the list is being read
    // when another window moves the chat on.
    server.server.holding = true;
    act(() => server.tell((to) => to.onConnected?.()));
    await pass();
    act(server.movedElsewhere('a002', null));
    act(() => server.requests.at(-1)!.release());
    server.server.holding = false;
    await pass(SETTLED);
    expect(where(page, 'a002')).toEqual([null]);
    expect([page.list.group('b').total, page.list.group(null).total]).toEqual([1, 1]);
  });

  it.each([
    ['moved on by another device', (server: Server) => { server.chats.get('a002')!.place = null; }, ['b'], [null], [1, 1]],
    ['archived by another device', (server: Server) => { server.chats.delete('a002'); }, [], [], [0, 1]],
  ])('answered after a newer read of the list does not bring back a chat that was %s', async (_what, then, meanwhile, stands, totals) => {
    const { server, page } = await twoOpen();
    server.server.holding = true;
    act(() => { void page.list.move('a002', 'b'); });
    // In a gap the server moves it, and then the other device has its turn.
    then(server);
    act(() => server.tell((to) => to.onConnected?.()));
    await pass();
    act(() => server.requests[1].release());
    await pass();
    act(() => server.requests[0].release());
    await pass();
    // Not known yet: a chat the list still has stays where he put it until it says so.
    expect(where(page, 'a002')).toEqual(meanwhile);
    expect(page.list.group('b').total).toBe(1 + meanwhile.length);
    server.server.holding = false;
    act(() => { for (const request of server.requests) request.release(); });
    await pass(SETTLED);
    expect(where(page, 'a002')).toEqual(stands);
    expect([page.list.group(null).total, page.list.group('b').total]).toEqual(totals);
  });

  it('answered after a newer read stays where he put it when the list cannot be asked', async () => {
    const { server, page } = await twoOpen();
    server.server.holding = true;
    act(() => { void page.list.move('a002', 'b'); });
    // Asked for after the move, answered from before it, and landing first.
    server.chats.get('a002')!.place = 'a';
    act(() => server.tell((to) => to.onConnected?.()));
    await pass();
    server.chats.get('a002')!.place = 'b';
    act(() => server.requests[1].release());
    await pass();
    server.server.failing = new Error('no network');
    server.server.holding = false;
    act(() => server.requests[0].release());
    await pass(SETTLED);
    expect(where(page, 'a002')).toEqual(['b']);
    expect([page.list.group('a').total, page.list.group('b').total]).toEqual([1, 2]);
  });

  describe('whose first answer came after a newer read, followed by another move', () => {
    /** The first move is answered, and the list it waits for is being read. */
    const unsure = async () => {
      const opened = await twoOpen();
      const { server, page } = opened;
      const results: unknown[] = [];
      server.server.holding = true;
      act(() => { void page.list.move('a002', 'b').then((value) => results.push(value)); });
      server.chats.get('a002')!.place = 'a';
      act(() => server.tell((to) => to.onConnected?.()));
      await pass();
      server.chats.get('a002')!.place = 'b';
      act(() => server.requests[1].release());
      await pass();
      return { ...opened, results };
    };
    const letGo = async (server: Server) => {
      server.server.holding = false;
      act(() => { for (const request of server.requests) request.release(); });
      await pass(SETTLED);
    };

    it('ends where the second one said, though the list cannot be read', async () => {
      const { server, page, results } = await unsure();
      act(() => server.requests[0].release());
      await pass();
      // He decides again while the page is asking; the asking fails, the move does not.
      act(() => { void page.list.move('a002', null).then((value) => results.push(value)); });
      expect(where(page, 'a002')).toEqual([null]);
      expect(results).toEqual([]);
      const list = server.requests.at(-1)!;
      expect(list.what).toBe('list');
      server.failNext(list, new Error('no network'));
      await letGo(server);
      expect(server.chats.get('a002')!.place).toBeNull();
      expect(where(page, 'a002')).toEqual([null]);
      expect([null, 'a', 'b'].map((place) => page.list.group(place).total)).toEqual([1, 1, 1]);
      expect(results).toEqual(['moved', 'moved']);
    });

    it.each([
      ['is asked about', () => 'ask-shared', (server: Server) => { server.shared.add('c'); server.server.projects.push('c'); }],
      ['is refused', () => 'failed', () => undefined],
    ])('stands where the first one put it when the second %s', async (_what, answer, prepare) => {
      const { server, page, results } = await unsure();
      prepare(server);
      act(() => { void page.list.move('a002', 'c').then((value) => results.push(value)); });
      await letGo(server);
      expect(results).toEqual(['moved', answer()]);
      expect(where(page, 'a002')).toEqual(['b']);
      expect([page.list.group('a').total, page.list.group('b').total]).toEqual([1, 2]);
    });

    it.each([
      ['archived', (server: Server) => { server.chats.delete('a002'); server.activity('a002', 'archived', { project_id: 'b' }); }, []],
      ['moved on', (server: Server) => { server.movedElsewhere('a002', null)(); }, [null]],
    ])('lets stand that it was %s meanwhile, though the list cannot be read', async (_what, tell, stands) => {
      const { server, page } = await unsure();
      act(() => server.requests[0].release());
      await pass();
      const list = server.requests.at(-1)!;
      expect(list.what).toBe('list');
      act(() => tell(server));
      server.failNext(list, new Error('no network'));
      server.server.failing = new Error('no network');
      await letGo(server);
      expect(where(page, 'a002')).toEqual(stands);
    });

    it('stands where he put it when only a read from before that came through', async () => {
      const { server, page } = await unsure();
      server.chats.get('a002')!.place = 'a';
      act(() => server.tell((to) => to.onConnected?.()));
      await pass();
      server.chats.get('a002')!.place = 'b';
      act(() => server.requests[0].release());
      await pass();
      // The list that was out already has it at its old place, and the next one fails.
      server.server.failing = new Error('no network');
      act(() => server.requests[2].release());
      await pass();
      expect(server.asked().slice(1)).toEqual(['list root:8 a:8 b:8', 'list root:8 a:8 b:8', 'list root:8 a:8 b:8']);
      await letGo(server);
      expect(where(page, 'a002')).toEqual(['b']);
      expect([page.list.group('a').total, page.list.group('b').total]).toEqual([1, 2]);
    });

    it('leaves nothing behind when another reader comes meanwhile', async () => {
      const { server, page, results } = await unsure();
      act(() => server.requests[0].release());
      await pass();
      server.chats.clear();
      act(() => server.tell((to) => to.onAuthorizationChanged?.({})));
      await letGo(server);
      expect(results).toEqual(['moved']);
      expect([ids(page, null), page.list.group('b').total]).toEqual([[], 0]);
    });
  });

  it('asks where a chat stands when the word of its own move never came', async () => {
    const { server, page } = await twoOpen();
    act(() => { void page.list.move('a002', 'b'); });
    await pass();
    const timers = vi.getTimerCount();
    act(server.movedElsewhere('a002', null));
    act(server.movedElsewhere('a002', 'a'));
    act(server.movedElsewhere('a002', null));
    // Perhaps older than his own move: not taken yet, and waited for once.
    expect(where(page, 'a002')).toEqual(['b']);
    expect(vi.getTimerCount()).toBe(timers + 1);
    await pass(15_000);
    expect(where(page, 'a002')).toEqual([null]);
    expect(server.asked()).toEqual(['move a002 b', 'list root:8 a:8 b:8']);
  });

  it('waits for the word of its own move only so long', async () => {
    const { server, page } = await twoOpen();
    act(() => { void page.list.move('a002', 'b'); });
    await pass(60_000);
    act(server.movedElsewhere('a002', null));
    expect(where(page, 'a002')).toEqual([null]);
  });

  it('there and back again sends no second move when the first was refused', async () => {
    const { server, page } = await twoOpen();
    server.shared.add('b');
    act(() => { void page.list.move('a002', 'b'); void page.list.move('a002', 'a'); });
    await pass();
    expect(server.asked()).toEqual(['move a002 b']);
    expect(where(page, 'a002')).toEqual(['a']);
  });
});

describe('unread messages are counted once', () => {
  const placesOf = (page: ReturnType<typeof open>) => [null, 'a', 'b'].map((place) => page.unread.total(place));

  it('at every level, and together they are the Inbox\'s number', async () => {
    const { server, page } = await openedPage((put) => {
      many(put, 12, 'a');
      put.put('r1', { unread: 1 });
      put.put('b1', { place: 'b', unread: 5 });
      Object.assign(put.chats.get('a012')!, { unread: 2 });
      Object.assign(put.chats.get('a001')!, { unread: 3 });
    });
    const shown = ids(page, 'a')!.slice(0, 5);
    expect(page.unread.of('a012')).toBe(2);
    expect(page.unread.beyond('a', shown)).toBe(3);
    expect(placesOf(page)).toEqual([1, 5, 5]);
    expect(page.unread.all()).toBe(11);
    expect(page.unread.all()).toBe(page.inboxTotal);

    act(server.answer('a011', 70, 'one more', { unread: 1 }));
    expect(page.unread.of('a011')).toBe(1);
    expect(placesOf(page)).toEqual([1, 6, 5]);
    // Read on another device.
    act(() => { server.chats.get('a001')!.unread = 0; server.unreadEvent(); });
    expect(placesOf(page)).toEqual([1, 3, 5]);
    expect(page.unread.all()).toBe(page.inboxTotal);
  });

  it('goes with a chat that moves, while it is still moving', async () => {
    const { server, page } = await openedPage((put) => { many(put, 2, 'a'); put.chats.get('a002')!.unread = 4; });
    server.server.holding = true;
    act(() => { void page.list.move('a002', 'b'); });
    expect(placesOf(page)).toEqual([0, 0, 4]);
    act(() => server.requests[0].release());
    await pass();
    expect(placesOf(page)).toEqual([0, 0, 4]);
  });

  it('are never two places\' at once before the Inbox has answered', async () => {
    const { server, page } = await openedPage((put) => { many(put, 2, 'a'); put.put('b1', { place: 'b', unread: 5 }); }, {
      more: { listInbox: vi.fn(() => new Promise(() => undefined)) },
    });
    act(server.movedElsewhere('b1', 'a'));
    await pass(SETTLED);
    expect(ids(page, 'a')).toContain('b1');
    expect([page.unread.of('b1'), ...placesOf(page), page.unread.all()]).toEqual([5, 0, 5, 0, 5]);
    expect(server.asked()).toEqual(['list root:8 a:8']);
  });

  it('are not taken off the rest for a row that is still drawn where its chat stood', async () => {
    const { server, page } = await openedPage((put) => {
      many(put, 12, 'a');
      put.chats.get('a012')!.unread = 3;
      put.chats.get('a001')!.unread = 3;
    });
    const drawn = ids(page, 'a')!;
    act(server.movedElsewhere('a012', 'b'));
    expect(placesOf(page)).toEqual([0, 3, 3]);
    expect(page.unread.beyond('a', drawn)).toBe(3);
    expect(page.unread.beyond('b', ['a012', 'a012'])).toBe(0);
    server.put('b001', { place: 'b', unread: 2 });
    act(() => server.unreadEvent());
    expect(page.unread.beyond('b', ['a012', 'a012'])).toBe(2);
  });

  it('nowhere while its place is not known', async () => {
    const { page, server } = await openedPage((put) => { many(put, 1, 'a'); });
    act(() => server.tell((to) => to.onInboxUnreadChanged?.({ unread_counts: {}, unread_by_session: { 'partner-main': 2, a001: 1 } })));
    expect(page.inboxTotal).toBe(3);
    expect(page.unread.all()).toBe(1);
    expect(page.unread.of('partner-main')).toBe(0);
  });

  it('is the list\'s own count until the Inbox has answered', async () => {
    const server = topicServer({ projects: ['a', 'b'] });
    server.put('b1', { place: 'b', unread: 5 });
    server.put('r1', { unread: 1 });
    const page = open(server, { more: { listInbox: vi.fn(() => new Promise(() => undefined)), archiveProject: vi.fn(async () => undefined) } });
    await pass(SETTLED);
    expect(placesOf(page)).toEqual([1, 0, 5]);
    expect([page.unread.of('r1'), page.unread.all()]).toEqual([1, 6]);
    // It goes with a chat that moves, and leaves with one that is archived.
    server.server.holding = true;
    act(() => { void page.list.move('r1', 'b'); });
    expect(placesOf(page)).toEqual([0, 0, 6]);
    act(() => server.requests.at(-1)!.release());
    await pass();
    expect(placesOf(page)).toEqual([0, 0, 6]);
    act(() => page.list.toggle('b'));
    await pass();
    act(() => server.requests.at(-1)!.release());
    await pass();
    act(() => { server.chats.delete('b1'); server.activity('b1', 'archived', { project_id: 'b' }); });
    expect(placesOf(page)).toEqual([0, 0, 1]);
    // And with a Project that is archived.
    await act(async () => { await page.tree.archiveProject('b'); });
    expect(page.unread.all()).toBe(0);
  });
});

describe('the switch', () => {
  const oldRequests = () => {
    const api = apiRef.current as Record<string, { mock?: { calls: unknown[] } }>;
    return ['getWorkbenchProjectsBootstrap', 'listSessions'].map((name) => api[name].mock!.calls.length);
  };

  it('off asks nothing new and shows nothing of the list', async () => {
    const server = topicServer({ projects: ['a'] });
    server.put('r1', { unread: 2 });
    const page = open(server, { on: false });
    await pass(SETTLED);
    act(server.answer('r1', 60, 'words', { unread: 1 }));
    act(() => { server.unreadEvent(); server.activity('r1', 'created'); server.tell((to) => to.onConnected?.()); });
    await pass(SETTLED);
    expect(server.asked()).toEqual([]);
    expect(page.list.projects).toBeNull();
    expect(page.unread.all()).toBe(0);
    expect(oldRequests()[0]).toBeGreaterThan(0);
  });

  it('turns over in the open page, both ways, with the Projects and what is open in place', async () => {
    const { page, server } = await openedPage((put) => { many(put, 2, 'a'); }, {
      more: {
        getWorkbenchProjectsBootstrap: vi.fn(async (params?: { projectIds?: string[] }) => ({
          projects: (await topicServer({ projects: ['a', 'b'] }).api.readTopicList([])).projects,
          sessions: Object.fromEntries((params?.projectIds ?? []).map((id) => [id, {
            sessions: [sessionOf(topicServer({ projects: [] }).put('old-row', { place: id }))], next_before_id: null,
          }])),
        })),
      },
    });
    act(() => page.turn(false));
    expect(page.tree.projects?.map((project) => project.id)).toEqual(['a', 'b']);
    expect(page.tree.isExpanded('a')).toBe(true);
    await pass(SETTLED);
    expect(page.tree.sessionsOf('a').sessions?.map((row) => row.id)).toEqual(['old-row']);
    expect(server.asked()).toEqual([]);

    act(() => page.turn(true));
    expect(page.list.projects?.map((project) => project.id)).toEqual(['a', 'b']);
    expect(ids(page, 'a')).toBeNull();
    await pass(SETTLED);
    expect(ids(page, 'a')).toEqual(['a002', 'a001']);
    expect(server.asked()).toEqual(['list root:8 a:8']);
  });

  it('searches through the one list, keeps search identity across list publishes, drops stale answers after a turnover, and announces switch-off', async () => {
    const { page, server } = await openedPage((s) => {
      s.put('top2222222222', { title: 'Deploy', place: 'a', pinned: true, at: at(10) });
      s.put('top3333333333', { title: 'Deploy', place: 'b', at: at(30) });
      s.put('top4444444444', { title: '', place: null, at: at(20) });
    });
    const listBefore = page.list;
    const searchBefore = page.search;
    act(server.answer('top2222222222', 60, 'fresh words'));
    await pass(SETTLED);
    expect(page.list).not.toBe(listBefore);
    expect(page.search).toBe(searchBefore);

    const rows = await page.search({ q: 'deploy', limit: 12, exclude: 'top4444444444' });
    expect(rows.map((row) => [row.id, row.title])).toEqual([
      ['top2222222222', 'Deploy'],
      ['top3333333333', 'Deploy'],
    ]);

    // A search still in flight across a switch turnover yields nothing from the old reader.
    server.server.holding = true;
    const inflight = page.list.search!({ q: '', limit: 12 });
    const held = server.requests.pop()!;
    act(() => page.turn(false));
    held.release();
    expect(await inflight).toEqual([]);
    server.server.holding = false;

    // Turning back on and receiving topic_list_disabled notifies the page.
    act(() => page.turn(true));
    await pass(SETTLED);
    const heard = vi.fn();
    window.addEventListener(EXPERIMENTS_CHANGED_EVENT, heard);
    server.server.failing = new ApiError('off', 409, 'topic_list_disabled');
    await expect(page.list.search!({ q: 'a', limit: 12 })).rejects.toMatchObject({ code: 'topic_list_disabled' });
    window.removeEventListener(EXPERIMENTS_CHANGED_EVENT, heard);
    expect(heard).toHaveBeenCalledTimes(1);
  });

  it('surfaces a 500 on readTopicList in place without raising a corner toast', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => undefined);
    const showToast = vi.fn();
    const fetchSpy = vi
      .spyOn(globalThis, 'fetch')
      .mockImplementation(async () => new Response(JSON.stringify({ error: 'internal' }), { status: 500 }));
    const topicApi = createTopicListApi(
      createApiTransport({ showToast, tRef: { current: ((key: string) => key) as never } }),
    );
    const server = topicServer({ projects: ['a'] });
    const page = open(server, { more: { readTopicList: topicApi.readTopicList } });
    await pass(SETTLED);

    expect(fetchSpy).toHaveBeenCalledTimes(1);
    expect(String(fetchSpy.mock.calls[0][0])).toContain('/api/topic-list?');
    expect(showToast).not.toHaveBeenCalled();
    expect(page.list.projectsError).toBeTruthy();
    expect(page.list.group(null).error).toBe(true);
  });

  it('surfaces a 500 on initial readTopicPage in place without a toast, while cursor pagination still toasts', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => undefined);
    const showToast = vi.fn();
    const fetchSpy = vi
      .spyOn(globalThis, 'fetch')
      .mockImplementation(async () => new Response(JSON.stringify({ error: 'internal' }), { status: 500 }));
    const topicApi = createTopicListApi(
      createApiTransport({ showToast, tRef: { current: ((key: string) => key) as never } }),
    );
    const server = topicServer({ projects: ['a'] });
    const page = open(server, { more: { readTopicPage: topicApi.readTopicPage } });
    await pass(SETTLED);

    // Expanding a closed project triggers an initial readTopicPage (!cursor) -> inline error, 0 toasts.
    act(() => page.list.toggle('a'));
    await pass(SETTLED);
    expect(fetchSpy).toHaveBeenCalledTimes(1);
    expect(String(fetchSpy.mock.calls[0][0])).toContain('/api/topic-list/page?place=a');
    expect(page.list.group('a').error).toBe(true);
    expect(showToast).not.toHaveBeenCalled();
  });
});
