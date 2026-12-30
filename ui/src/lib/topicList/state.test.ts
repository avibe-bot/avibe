import { describe, expect, it, vi } from 'vitest';

import { at, projectOf, topicServer } from '../__fixtures__/topicServer';
import { answerTopic, applyTopicList, applyTopicPage, dropTopic, EMPTY_TOPIC_STATE, expectTopic, heldRow, moveTopic, noteUnreadPlace, putTopic, type TopicChange, type TopicState } from './state';
import type { TopicSentence } from './types';
import type { TopicListAnswer } from './wire';

// What the list makes of what it is told, one fact at a time. An event is applied
// again to the answer of a read that was out when it came, so it can meet a list that
// is newer than itself; most of these state what stands then.

const says = (message: string, seconds: number, text: string, revision?: number): TopicSentence =>
  ({ message_id: message, at: at(seconds), text, ...(revision === undefined ? {} : { revision }) });

async function listOf(...chats: Parameters<ReturnType<typeof topicServer>['put']>[]): Promise<TopicState> {
  const server = topicServer({ projects: ['a', 'b'] });
  for (const chat of chats) server.put(...chat);
  const answer: TopicListAnswer = await server.api.readTopicList([
    { place: null, length: 5 }, { place: 'a', length: 3 }, { place: 'b', length: 3 },
  ]);
  return applyTopicList(answer)(EMPTY_TOPIC_STATE);
}
const after = (state: TopicState, ...changes: TopicChange[]) => changes.reduce((next, change) => change(next), state);
const words = (state: TopicState, id = 'x') => heldRow(state, id)?.row.sentence?.text ?? null;
const ids = (state: TopicState, key: string) => state.groups[key].sessions!.map((row) => row.id);

describe('the sentence of a topic', () => {
  const first = { sentence: says('m1', 10, 'first'), sortedAt: at(10) };
  const second = { sentence: says('m2', 20, 'second', 1), sortedAt: at(20) };
  const rewritten = { sentence: says('m2', 30, 'second, rewritten', 2), sortedAt: at(30) };
  // Taking m2 back leaves m1, and does not move the row.
  const withdrawn = { sentence: says('m1', 10, 'first'), sortedAt: at(20) };

  it.each([
    ['an answer, and the event of an older one', [second, first], 'second'],
    ['a rewrite, and the event of the answer it rewrites', [first, rewritten, second], 'second, rewritten'],
    ['a rewrite within the same second, and that event', [{ ...rewritten, sortedAt: at(20) }, second], 'second, rewritten'],
    ['a rewrite of a message that was written over by a newer one', [rewritten, { sentence: says('m3', 40, 'third'), sortedAt: at(40) }, second], 'third'],
    ['a withdrawal', [first, second, withdrawn], 'first'],
    ['two withdrawals in a row', [first, second, { sentence: says('m3', 30, 'third', 1), sortedAt: at(30) }, { ...second, sortedAt: at(30) }, { ...withdrawn, sortedAt: at(30) }], 'first'],
    ['an answer that is taken for withdrawn by an older event of the same second, and its own event', [second, { ...first, sortedAt: at(20) }, second], 'second'],
    ['the withdrawal of the only answer', [first, { sentence: null, sortedAt: at(10) }], null],
    ['a late "there is none" from before the answer', [second, { sentence: null, sortedAt: at(5) }], 'second'],
    ['an event that does not speak of it', [first, { sortedAt: at(50) }], 'first'],
  ])('after %s', async (_what, events, expected) => {
    const list = await listOf(['x', { place: 'a', at: at(0) }]);
    expect(words(after(list, ...events.map((event) => answerTopic('x', event))))).toBe(expected);
  });

  it('comes back in new words when the withdrawn message is written again', async () => {
    const list = await listOf(['x', { place: 'a', at: at(0) }]);
    const again = { sentence: says('m2', 60, 'second, again', 3), sortedAt: at(60) };
    expect(words(after(list, ...[first, second, withdrawn, again].map((event) => answerTopic('x', event))))).toBe('second, again');
  });

  it('moves its row up, and a withdrawal leaves the row where it is', async () => {
    const list = await listOf(['x', { place: 'a', at: at(1) }], ['y', { place: 'a', at: at(15) }]);
    const answered = after(list, answerTopic('x', second));
    expect(ids(answered, 'a')).toEqual(['x', 'y']);
    expect(ids(after(answered, answerTopic('x', { sentence: null, sortedAt: at(20) })), 'a')).toEqual(['x', 'y']);
  });
});

describe('the order of topics', () => {
  it('is pinned first, then newest, and within one second the server\'s own', async () => {
    const list = await listOf(
      ['old-pin', { place: 'a', pinned: true, at: at(1) }],
      ['m', { place: 'a', at: at(9) }],
      ['k', { place: 'a', at: at(9) }],
    );
    expect(ids(list, 'a')).toEqual(['old-pin', 'm', 'k']);
    // k speaks in the very second m spoke last: the next read would answer m, k.
    expect(ids(after(list, answerTopic('k', { sortedAt: at(9) })), 'a')).toEqual(['old-pin', 'm', 'k']);
    expect(ids(after(list, answerTopic('k', { sortedAt: at(10) })), 'a')).toEqual(['old-pin', 'k', 'm']);
  });

  it('puts a chat that ranks after the rows held on the later page, and still counts it', async () => {
    const list = await listOf(
      ...[50, 40, 30, 20].map((seconds): [string, object] => [`a${seconds}`, { place: 'a', at: at(seconds) }]),
      ['x', { place: 'b', at: at(10) }],
    );
    const moved = after(list, moveTopic('x', { from: 'b', to: 'a' }));
    expect(ids(moved, 'a')).toEqual(['a50', 'a40', 'a30']);
    expect([moved.groups.a.total, moved.groups.b.total]).toEqual([5, 0]);
  });
});

describe('how many topics a place has', () => {
  it('does not change when the same move is told twice, held or not', async () => {
    const list = await listOf(['x', { place: 'a', at: at(10) }]);
    const move = moveTopic('x', { from: 'a', to: 'b' });
    const far = moveTopic('far', { from: 'a', to: 'b' });
    const once = after(list, move, far);
    expect(after(once, move, far).groups.b.total).toBe(once.groups.b.total);
    expect(once.groups.b.total).toBe(2);
  });

  it('goes down where a chat was known to stand, though its row was not held there', async () => {
    const server = topicServer({ projects: ['a', 'b'] });
    const chat = server.put('x', { place: null, at: at(10) });
    const rowIn = async (place: string | null) => {
      chat.place = place;
      return (await server.api.readTopicRow('x'))!;
    };
    // Nothing of b is held: it is closed. There, and back again.
    const list = applyTopicList(await server.api.readTopicList([{ place: null, length: 5 }]))(EMPTY_TOPIC_STATE);
    const there = after(list, putTopic(await rowIn('b')));
    expect([there.groups.root.total, there.groups.b.total]).toEqual([0, 1]);
    const back = after(there, putTopic(await rowIn(null)));
    expect([back.groups.root.total, back.groups.b.total]).toEqual([1, 0]);
    expect(after(there, dropTopic('x')).groups.b.total).toBe(0);
  });

  it('counts a new chat once, whether its row or its event comes first', async () => {
    const server = topicServer({ projects: ['a', 'b'] });
    server.put('new', { place: 'a', at: at(70) });
    const row = (await server.api.readTopicRow('new'))!;
    const list = await listOf(['x', { place: 'a', at: at(10) }]);
    const once = after(list, putTopic(row, { arrived: true }));
    expect(once.groups.a.total).toBe(2);
    expect(after(once, putTopic(row, { arrived: true })).groups.a.total).toBe(2);
  });

  it('counts a new chat whose first answer is told before its row is read, and one that is gone by then not at all', async () => {
    const server = topicServer({ projects: ['a', 'b'] });
    server.put('new', { place: 'a', at: at(70), unread: 1 });
    const row = (await server.api.readTopicRow('new'))!;
    const list = await listOf(...[5, 4, 3, 2].map((seconds): [string, object] => [`a${seconds}`, { place: 'a', at: at(seconds) }]));
    const told = after(list, expectTopic('new', 'a'), noteUnreadPlace('new', 'a'));
    expect(told.groups.a.total).toBe(4);
    expect(after(told, putTopic(row)).groups.a.total).toBe(5);
    expect(after(told, dropTopic('new')).groups.a.total).toBe(4);
    // Told of in one place and moved to the other before its row is read.
    server.chats.get('new')!.place = 'b';
    const left = await server.api.readTopicPage({ place: 'a', limit: 3 });
    server.chats.get('new')!.place = 'a';
    const long = after(told, (state) => ({ ...state, groups: { ...state.groups, b: { ...state.groups.b, total: 7, cursor: 'more' } } }));
    const moved = after(long, moveTopic('new', { from: 'a', to: 'b' }), applyTopicPage('a', left), putTopic({ ...row, project_id: 'b' }));
    expect(moved.groups.b.total).toBe(8);
    // A page read after it was made has it in its total already.
    const page = await server.api.readTopicPage({ place: 'a', limit: 8 });
    expect(after(told, applyTopicPage('a', page), putTopic(row)).groups.a.total).toBe(1);
  });
});

it('a Project the answer no longer names leaves with its rows', async () => {
  const list = await listOf(['x', { place: 'b' }]);
  const answer: TopicListAnswer = {
    root: { rows: [], next: null, unread_rest: 0, total: 0, unread: 0 },
    projects: [{ ...projectOf('a'), total: 0, unread: 0 }], open: {}, unread_projects: {},
  };
  expect(Object.keys(applyTopicList(answer)(list).groups).sort()).toEqual(['a', 'root']);
});

it('drops a promoted chat and restores a returned chat on server moved payloads', async () => {
  vi.useFakeTimers();
  const { createTopicListSource } = await import('./source');
  const server = topicServer({ projects: ['a'] });
  const projChat = server.put('sesproj1', { place: 'a', at: at(20) });
  const rootChat = server.put('sesroot1', { place: null, at: at(10) });
  let latest: TopicState = EMPTY_TOPIC_STATE;
  const source = createTopicListSource();
  source.connect({
    api: () => server.api as never,
    hasReader: () => true,
    openProjects: async () => ['a'],
    isOpen: () => true,
    unreadKnown: () => true,
    inTree: () => true,
    publish: (state) => { latest = state; },
    projects: { begin: () => 0, accept: () => true },
    listRead: () => {},
  });
  try {
    await source.readList();
    expect(ids(latest, 'a')).toEqual(['sesproj1']);
    expect(ids(latest, 'root')).toEqual(['sesroot1']);

    // Promotion from Project: project_id is absent -> row leaves Project and does NOT appear in root.
    server.chats.delete('sesproj1');
    source.onActivity({ event: 'moved', session_id: 'sesproj1', previous_project_id: 'a' } as never);
    expect(ids(latest, 'a')).toEqual([]);
    expect(latest.groups.a.total).toBe(0);
    expect(ids(latest, 'root')).toEqual(['sesroot1']);

    // Promotion from no-Project root: project_id is absent, previous_project_id is null -> row leaves root.
    server.chats.delete('sesroot1');
    source.onActivity({ event: 'moved', session_id: 'sesroot1', previous_project_id: null } as never);
    expect(ids(latest, 'root')).toEqual([]);
    expect(latest.groups.root.total).toBe(0);

    // Going back to Project: previous_project_id is absent, project_id & scope_id set -> row returns to Project.
    server.chats.set('sesproj1', projChat);
    source.onActivity({ event: 'moved', session_id: 'sesproj1', project_id: 'a', scope_id: 'a' } as never);
    await vi.advanceTimersByTimeAsync(500);
    expect(ids(latest, 'a')).toEqual(['sesproj1']);
    expect(latest.groups.a.total).toBe(1);

    // Going back to no-Project root: project_id: null, scope_id: null -> row returns to root.
    server.chats.set('sesroot1', rootChat);
    source.onActivity({ event: 'moved', session_id: 'sesroot1', project_id: null, scope_id: null } as never);
    await vi.advanceTimersByTimeAsync(500);
    expect(ids(latest, 'root')).toEqual(['sesroot1']);
    expect(latest.groups.root.total).toBe(1);
  } finally {
    source.dispose();
    vi.useRealTimers();
  }
});
