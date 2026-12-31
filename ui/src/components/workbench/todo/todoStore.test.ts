import { describe, expect, it, vi } from 'vitest';

import { ApiError } from '../../../lib/apiClient/transport';
import type {
  KeepItem,
  KeepsResult,
  PutKeepRequest,
  PutKeepResult,
  PutTodoRequest,
  PutTodoResult,
  StruckTodoItem,
  TodoItem,
  TodosResult,
} from '../../../lib/apiClient/types';
import {
  answeredTodos,
  endingTodos,
  listedTodoCount,
  struckMessageTodos,
  TodoStore,
  waitingTodos,
  type TodoStoreApi,
} from './todoStore';

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

const makeTodo = (overrides: Partial<TodoItem> = {}): TodoItem => ({
  id: 'm1:1',
  message_id: 'm1',
  n: 1,
  session_id: 'top_1',
  partner: 'planner',
  topic: 'Topic A',
  kind: 'message',
  line: 'Check the release plan',
  words: null,
  hurry: null,
  by: { kind: 'me' },
  at: '2026-12-28T10:00:00.000Z',
  answered_at: null,
  answered_by: null,
  ...overrides,
});

const makeStruck = (overrides: Partial<StruckTodoItem> = {}): StruckTodoItem => ({
  ...makeTodo(),
  struck_by: { kind: 'me' },
  struck_at: '2026-12-28T11:00:00.000Z',
  why: null,
  ...overrides,
});

const makeKeep = (overrides: Partial<KeepItem> = {}): KeepItem => ({
  id: 'm1',
  message_id: 'm1',
  session_id: 'top_1',
  partner: 'planner',
  topic: 'Topic A',
  title: 'Topic A',
  line: 'Saved line',
  words: null,
  at: '2026-12-28T10:00:00.000Z',
  ...overrides,
});

function createMockApi(overrides: Partial<TodoStoreApi> = {}) {
  const api: TodoStoreApi = {
    getTodos: vi.fn(async () => ({ todos: [], struck_today: [], server_time: '2026-12-28T12:00:00.000Z' })),
    putMessageTodo: vi.fn(async () => ({ todo: null, changed: true })),
    getKeeps: vi.fn(async () => ({ keeps: [] })),
    putMessageKeep: vi.fn(async () => ({ kept: true })),
    ...overrides,
  };
  return api;
}

describe('TodoStore', () => {
  it('preserves exact server order and computes tab counts without pale or ending rows', async () => {
    const serverTodos = [
      makeTodo({ id: 'm_z:0', message_id: 'm_z', n: 0, hurry: 'later', at: '2026-12-28T11:59:00.000Z' }),
      makeTodo({ id: 'm_a:1', message_id: 'm_a', n: 1, hurry: 'urgent', at: '2026-12-28T09:00:00.000Z' }),
      makeTodo({ id: 'm_pale:0', message_id: 'm_pale', n: 0, answered_at: '2026-12-28T11:30:00.000Z', answered_by: { kind: 'me' } }),
      makeTodo({ id: 'm_end:0', message_id: 'm_end', n: 0, kind: 'ending' }),
    ];
    const api = createMockApi({
      getTodos: vi.fn(async () => ({
        todos: serverTodos,
        struck_today: [
          makeStruck({ id: 's1:0' }),
          makeStruck({ id: 's_end:0', kind: 'ending' }),
        ],
        server_time: '2026-12-28T12:00:00.000Z',
      })),
    });
    const store = new TodoStore(api);
    await store.refreshTodos();

    const snap = store.getSnapshot();
    expect(snap.todosStatus).toBe('loaded');
    expect(snap.todosLoadedOnce).toBe(true);
    // Exact server order preserved even when synthetic server order differs from hurry rank.
    expect(waitingTodos(snap.todos).map((t) => t.id)).toEqual(['m_z:0', 'm_a:1']);
    expect(answeredTodos(snap.todos).map((t) => t.id)).toEqual(['m_pale:0']);
    expect(endingTodos(snap.todos).map((t) => t.id)).toEqual(['m_end:0']);
    // 2 waiting + 1 single ending row standing at the bottom of the list = 3; pale never counted.
    expect(listedTodoCount(snap.todos)).toBe(3);
    // When 2+ endings fold into one line, they do not add to the tab count.
    expect(listedTodoCount([...snap.todos, makeTodo({ id: 'm_end_2:0', message_id: 'm_end_2', n: 0, kind: 'ending' })])).toBe(2);
    expect(struckMessageTodos(snap.struckToday).map((t) => t.id)).toEqual(['s1:0']);
  });

  it('drops stale GET /api/todos answers when a newer GET or mutation intervened', async () => {
    const firstGet = deferred<TodosResult>();
    const secondGet = deferred<TodosResult>();
    const getTodos = vi
      .fn<() => Promise<TodosResult>>()
      .mockReturnValueOnce(firstGet.promise)
      .mockReturnValueOnce(secondGet.promise);
    const store = new TodoStore(createMockApi({ getTodos }));

    const p1 = store.refreshTodos();
    const p2 = store.refreshTodos();

    secondGet.resolve({
      todos: [makeTodo({ id: 'newer:1', line: 'Newer server row' })],
      struck_today: [],
      server_time: '2026-12-28T12:01:00.000Z',
    });
    await p2;
    expect(store.getSnapshot().todos.map((t) => t.id)).toEqual(['newer:1']);

    // Older first GET arrives late: must NOT overwrite newer state.
    firstGet.resolve({
      todos: [makeTodo({ id: 'older:1', line: 'Stale row' })],
      struck_today: [],
      server_time: '2026-12-28T12:00:00.000Z',
    });
    await p1;
    expect(store.getSnapshot().todos.map((t) => t.id)).toEqual(['newer:1']);
  });

  it('prevents an older in-flight GET from overwriting an optimistic mutation', async () => {
    const staleGet = deferred<TodosResult>();
    const putWrite = deferred<PutTodoResult>();
    const freshGet = deferred<TodosResult>();
    const existing = makeTodo({ id: 'm1:1', hurry: null });
    const updated = makeTodo({ id: 'm1:1', hurry: 'urgent' });

    const getTodos = vi
      .fn<() => Promise<TodosResult>>()
      .mockReturnValueOnce(staleGet.promise)
      .mockReturnValueOnce(freshGet.promise);
    const putMessageTodo = vi.fn(async () => putWrite.promise);
    const store = new TodoStore(createMockApi({ getTodos, putMessageTodo }));
    store.seed({ todos: [existing], todosStatus: 'loaded', todosLoadedOnce: true });

    // Start a GET, then user changes hurry while GET is in flight.
    const pGet = store.refreshTodos();
    store.setTodoHurry(existing, 'urgent');
    expect(store.getSnapshot().todos[0].hurry).toBe('urgent');

    // Stale GET resolves with old hurry: null — must be dropped!
    staleGet.resolve({ todos: [existing], struck_today: [], server_time: '2026-12-28T12:00:00.000Z' });
    await pGet;
    expect(store.getSnapshot().todos[0].hurry).toBe('urgent');

    putWrite.resolve({ todo: updated, changed: true });
    await Promise.resolve();
    await Promise.resolve();
    expect(store.getSnapshot().todos[0].hurry).toBe('urgent');

    freshGet.resolve({ todos: [updated], struck_today: [], server_time: '2026-12-28T12:01:00.000Z' });
  });

  it('serializes rapid hurry changes per target so an older answer never overwrites a newer tap', async () => {
    const firstPut = deferred<PutTodoResult>();
    const secondPut = deferred<PutTodoResult>();
    const item = makeTodo({ id: 'm1:1', hurry: null });
    const putMessageTodo = vi
      .fn<(s: string, m: string, b: PutTodoRequest) => Promise<PutTodoResult>>()
      .mockReturnValueOnce(firstPut.promise)
      .mockReturnValueOnce(secondPut.promise);
    const getTodos = vi.fn(async () => ({
      todos: [makeTodo({ id: 'm1:1', hurry: 'later' })],
      struck_today: [],
      server_time: '2026-12-28T12:02:00.000Z',
    }));
    const store = new TodoStore(createMockApi({ putMessageTodo, getTodos }));
    store.seed({ todos: [item], todosStatus: 'loaded', todosLoadedOnce: true });

    // Tap 1: urgent (let it enter flight before Tap 2 & Tap 3 arrive).
    store.setTodoHurry(item, 'urgent');
    expect(store.getSnapshot().todos[0].hurry).toBe('urgent');
    await vi.waitFor(() => expect(putMessageTodo).toHaveBeenCalledTimes(1));

    // Tap 2: null (queued), Tap 3: later (supersedes Tap 2 before Tap 2 ever sends!).
    store.setTodoHurry(store.getSnapshot().todos[0], null);
    store.setTodoHurry(store.getSnapshot().todos[0], 'later');
    expect(store.getSnapshot().todos[0].hurry).toBe('later');

    // Tap 1 resolves with urgent — must NOT visually overwrite Tap 3's 'later'.
    firstPut.resolve({ todo: makeTodo({ id: 'm1:1', hurry: 'urgent' }), changed: true });
    await vi.waitFor(() => expect(putMessageTodo).toHaveBeenCalledTimes(2));
    expect(store.getSnapshot().todos[0].hurry).toBe('later');
    expect(putMessageTodo).toHaveBeenNthCalledWith(1, 'top_1', 'm1', { n: 1, hurry: 'urgent' });
    expect(putMessageTodo).toHaveBeenNthCalledWith(2, 'top_1', 'm1', { n: 1, hurry: 'later' });

    secondPut.resolve({ todo: makeTodo({ id: 'm1:1', hurry: 'later' }), changed: true });
    await vi.waitFor(() => expect(store.getSnapshot().todos[0].hurry).toBe('later'));
  });

  it('reverts optimistic strike and notifies onError when server refuses', async () => {
    const item = makeTodo({ id: 'm1:1' });
    const onTodoError = vi.fn();
    const putMessageTodo = vi.fn(async () => {
      throw new ApiError('topic ended', 409, 'topic_ended');
    });
    const getTodos = vi.fn(async () => ({ todos: [item], struck_today: [], server_time: '2026-12-28T12:00:00.000Z' }));
    const store = new TodoStore(createMockApi({ putMessageTodo, getTodos }), { onTodoError });
    store.seed({ todos: [item], todosStatus: 'loaded', todosLoadedOnce: true });

    store.strikeTodo(item);
    // Immediate optimistic strike.
    expect(store.getSnapshot().todos).toHaveLength(0);
    expect(store.getSnapshot().struckToday).toHaveLength(1);

    await vi.waitFor(() => expect(onTodoError).toHaveBeenCalledTimes(1));
    // Reverted cleanly back to active todos.
    expect(store.getSnapshot().todos.map((t) => t.id)).toEqual(['m1:1']);
    expect(store.getSnapshot().struckToday).toHaveLength(0);
  });

  it('handles 403 forbidden and distinguishes initial load failure from refresh failure', async () => {
    const apiForbidden = createMockApi({
      getTodos: vi.fn(async () => {
        throw new ApiError('forbidden', 403, 'forbidden');
      }),
    });
    const viewerStore = new TodoStore(apiForbidden);
    await viewerStore.refreshTodos();
    expect(viewerStore.getSnapshot().todosStatus).toBe('forbidden');
    expect(viewerStore.getSnapshot().todosLoadedOnce).toBe(false);

    // Initial failure -> status 'failed', never loadedOnce (never looks empty).
    const getTodos = vi
      .fn<() => Promise<TodosResult>>()
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce({ todos: [makeTodo()], struck_today: [], server_time: '2026-12-28T12:00:00.000Z' })
      .mockRejectedValueOnce(new Error('blip'));
    const store = new TodoStore(createMockApi({ getTodos }));

    await store.refreshTodos();
    expect(store.getSnapshot().todosStatus).toBe('failed');
    expect(store.getSnapshot().todosLoadedOnce).toBe(false);

    // Retry succeeds.
    await store.refreshTodos();
    expect(store.getSnapshot().todosStatus).toBe('loaded');
    expect(store.getSnapshot().todosLoadedOnce).toBe(true);
    expect(store.getSnapshot().todos).toHaveLength(1);

    // Subsequent refresh fails -> keeps existing rows and flags refreshFailed.
    await store.refreshTodos();
    expect(store.getSnapshot().todosStatus).toBe('loaded');
    expect(store.getSnapshot().todosRefreshFailed).toBe(true);
    expect(store.getSnapshot().todos).toHaveLength(1);
  });

  it('refuses putBackTodo on a row struck because its topic ended', () => {
    const putMessageTodo = vi.fn();
    const store = new TodoStore(createMockApi({ putMessageTodo }));
    const endedRow = makeStruck({ id: 'm1:0', n: 0, struck_by: { kind: 'ended' } });
    store.seed({ struckToday: [endedRow], todosStatus: 'loaded', todosLoadedOnce: true });

    store.putBackTodo(endedRow);
    expect(putMessageTodo).not.toHaveBeenCalled();
    expect(store.getSnapshot().struckToday).toHaveLength(1);
  });

  it('serializes keep unsave + undo on the same key and restores the item at its old index', async () => {
    const firstPut = deferred<PutKeepResult>();
    const secondPut = deferred<PutKeepResult>();
    const putMessageKeep = vi
      .fn<(s: string, m: string, b: PutKeepRequest) => Promise<PutKeepResult>>()
      .mockReturnValueOnce(firstPut.promise)
      .mockReturnValueOnce(secondPut.promise);
    const keep1 = makeKeep({ id: 'm1', message_id: 'm1', line: 'First', at: '2026-12-28T12:00:00.000Z' });
    const keep2 = makeKeep({ id: 'm2', message_id: 'm2', line: 'Second', at: '2026-12-28T11:00:00.000Z' });
    const keep3 = makeKeep({ id: 'm3', message_id: 'm3', line: 'Third', at: '2026-12-28T10:00:00.000Z' });
    const getKeeps = vi.fn<() => Promise<KeepsResult>>(async () => ({ keeps: [keep1, keep2, keep3] }));
    const store = new TodoStore(createMockApi({ putMessageKeep, getKeeps }));
    store.seed({ keeps: [keep1, keep2, keep3], keepsStatus: 'loaded', keepsLoadedOnce: true });

    // Remove middle item (wait for PUT #1 to enter flight), then undo before first PUT resolves.
    store.setKeep({ sessionId: 'top_1', messageId: 'm2', kept: false, optimistic: keep2 });
    expect(store.getSnapshot().keeps.map((k) => k.id)).toEqual(['m1', 'm3']);
    await vi.waitFor(() => expect(putMessageKeep).toHaveBeenCalledTimes(1));

    // Undo sends the original `at` and puts the row back at its original middle place at once.
    store.setKeep({ sessionId: 'top_1', messageId: 'm2', kept: true, at: keep2.at, optimistic: keep2 });
    expect(store.getSnapshot().keeps.map((k) => k.id)).toEqual(['m1', 'm2', 'm3']);
    expect(store.getSnapshot().keeps[1].at).toBe(keep2.at);

    // Resolve kept: false first — must NOT re-delete the undone row.
    firstPut.resolve({ kept: false });
    await vi.waitFor(() => expect(putMessageKeep).toHaveBeenCalledTimes(2));
    expect(store.getSnapshot().keeps.map((k) => k.id)).toEqual(['m1', 'm2', 'm3']);
    expect(putMessageKeep).toHaveBeenNthCalledWith(1, 'top_1', 'm2', { kept: false });
    expect(putMessageKeep).toHaveBeenNthCalledWith(2, 'top_1', 'm2', { kept: true, at: keep2.at });

    secondPut.resolve({ kept: true });
    await vi.waitFor(() => expect(store.getSnapshot().keeps.map((k) => k.id)).toEqual(['m1', 'm2', 'm3']));

    // Plain Save (no `at`) puts the new item at the top and omits `at` from the PUT body.
    const plainPut = vi.fn<(s: string, m: string, b: PutKeepRequest) => Promise<PutKeepResult>>(async () => ({ kept: true }));
    const plainStore = new TodoStore(createMockApi({ putMessageKeep: plainPut }), { now: () => '2026-12-28T13:00:00.000Z' });
    plainStore.seed({ keeps: [keep1, keep2], keepsStatus: 'loaded', keepsLoadedOnce: true });
    plainStore.setKeep({
      sessionId: 'top_1',
      messageId: 'm4',
      kept: true,
      optimistic: makeKeep({ id: 'm4', message_id: 'm4', line: 'Fresh save', at: '2026-12-28T13:00:00.000Z' }),
    });
    expect(plainStore.getSnapshot().keeps.map((k) => k.id)).toEqual(['m4', 'm1', 'm2']);
    await vi.waitFor(() => expect(plainPut).toHaveBeenCalledWith('top_1', 'm4', { kept: true }));
  });

  it('re-adding a struck row creates a fresh optimistic row (now, no hurry, unanswered) keeping only id/n', () => {
    const store = new TodoStore(createMockApi(), { now: () => '2026-12-28T13:00:00.000Z' });
    store.seed({
      struckToday: [
        makeStruck({
          id: 'm1:1',
          message_id: 'm1',
          n: 1,
          hurry: 'urgent',
          at: '2026-12-28T09:00:00.000Z',
          answered_at: '2026-12-28T10:00:00.000Z',
          answered_by: { kind: 'me' },
          line: 'Old line',
        }),
      ],
      todosStatus: 'loaded',
      todosLoadedOnce: true,
    });

    store.addTodo({
      sessionId: 'top_1',
      messageId: 'm1',
      partner: 'planner',
      topic: 'Topic A',
      title: 'Chat',
      line: 'Fresh line',
    });

    const [row] = store.getSnapshot().todos;
    expect(row.id).toBe('m1:1');
    expect(row.n).toBe(1);
    expect(row.at).toBe('2026-12-28T13:00:00.000Z');
    expect(row.hurry).toBeNull();
    expect(row.answered_at).toBeNull();
    expect(row.answered_by).toBeNull();
    expect(row.line).toBe('Fresh line');
  });

  it('shows a to-do of an ordinary chat under its title before the server has answered', () => {
    const store = new TodoStore(createMockApi({ putMessageTodo: vi.fn(() => new Promise<PutTodoResult>(() => {})) }));
    store.seed({ todosStatus: 'loaded', todosLoadedOnce: true });
    store.addTodo({ sessionId: 'ses_1', messageId: 'm1', partner: null, topic: null, title: 'Build', agentBackend: 'codex', line: 'Check' });
    expect(store.getSnapshot().todos[0]).toMatchObject({ session_id: 'ses_1', partner: null, topic: null, title: 'Build', agent_backend: 'codex' });
  });

  it('resolves server-assigned n on putBack after an optimistic add -> strike -> putBack sequence', async () => {
    const addPut = deferred<PutTodoResult>();
    const strikePut = deferred<PutTodoResult>();
    const putBackPut = deferred<PutTodoResult>();
    const putMessageTodo = vi
      .fn<(s: string, m: string, b: PutTodoRequest) => Promise<PutTodoResult>>()
      .mockReturnValueOnce(addPut.promise)
      .mockReturnValueOnce(strikePut.promise)
      .mockReturnValueOnce(putBackPut.promise);
    const store = new TodoStore(createMockApi({ putMessageTodo }));
    store.seed({ todosStatus: 'loaded', todosLoadedOnce: true });

    store.addTodo({ sessionId: 'top_1', messageId: 'm1', partner: 'planner', topic: 'Topic A', title: 'Chat', line: 'Check' });
    await vi.waitFor(() => expect(putMessageTodo).toHaveBeenCalledTimes(1));

    store.strikeTodo(store.getSnapshot().todos[0]);
    const struck = store.getSnapshot().struckToday[0];
    expect(struck.n).toBe(-1);
    store.putBackTodo(struck);

    // Resolve add -> assigns n=4 -> putBack must send n=4 (never -1!).
    addPut.resolve({ todo: makeTodo({ id: 'm1:4', n: 4 }), changed: true });
    await vi.waitFor(() => expect(putMessageTodo).toHaveBeenCalledTimes(2));
    expect(putMessageTodo).toHaveBeenNthCalledWith(2, 'top_1', 'm1', { n: 4, waits: true });
    strikePut.resolve({ todo: makeTodo({ id: 'm1:4', n: 4 }), changed: true });
    putBackPut.resolve({ todo: makeTodo({ id: 'm1:4', n: 4 }), changed: true });
  });

  it('fences in-flight keep/todo mutations on resetForAuthorizationChange and preserves confirmed delete beneath failed Undo', async () => {
    // 1. Authorization reset discards late keep responses.
    const lateKeep = deferred<PutKeepResult>();
    const putMessageKeep = vi.fn(async () => lateKeep.promise);
    const authStore = new TodoStore(createMockApi({ putMessageKeep }));
    authStore.seed({ keepsStatus: 'loaded', keepsLoadedOnce: true });
    authStore.setKeep({ sessionId: 'top_1', messageId: 'm_priv', kept: true, optimistic: makeKeep({ id: 'm_priv', message_id: 'm_priv' }) });
    await vi.waitFor(() => expect(putMessageKeep).toHaveBeenCalledTimes(1));

    authStore.resetForAuthorizationChange();
    lateKeep.resolve({ kept: true });
    await Promise.resolve();
    await Promise.resolve();
    expect(authStore.getSnapshot().keeps).toHaveLength(0);

    // 2. Delete succeeds while queued Undo fails -> rolls back to deleted state (not resurrected!).
    const deletePut = deferred<PutKeepResult>();
    const undoPut = deferred<PutKeepResult>();
    const keepApi = vi
      .fn<(s: string, m: string, b: PutKeepRequest) => Promise<PutKeepResult>>()
      .mockReturnValueOnce(deletePut.promise)
      .mockReturnValueOnce(undoPut.promise);
    const onKeepError = vi.fn();
    const keepStore = new TodoStore(createMockApi({ putMessageKeep: keepApi }), { onKeepError });
    const k1 = makeKeep({ id: 'm1', message_id: 'm1' });
    keepStore.seed({ keeps: [k1], keepsStatus: 'loaded', keepsLoadedOnce: true });

    keepStore.setKeep({ sessionId: 'top_1', messageId: 'm1', kept: false, optimistic: k1 });
    await vi.waitFor(() => expect(keepApi).toHaveBeenCalledTimes(1));
    keepStore.setKeep({ sessionId: 'top_1', messageId: 'm1', kept: true, optimistic: k1 });
    expect(keepStore.getSnapshot().keeps).toHaveLength(1);

    deletePut.resolve({ kept: false });
    await vi.waitFor(() => expect(keepApi).toHaveBeenCalledTimes(2));
    undoPut.reject(new Error('network_down'));
    await vi.waitFor(() => expect(onKeepError).toHaveBeenCalledTimes(1));
    expect(keepStore.getSnapshot().keeps).toHaveLength(0);
  });

  it('retries discarded initial GET after a failed mutation so loading never stalls', async () => {
    const firstGet = deferred<TodosResult>();
    const failPut = deferred<PutTodoResult>();
    const retryGet = deferred<TodosResult>();
    const getTodos = vi
      .fn<() => Promise<TodosResult>>()
      .mockReturnValueOnce(firstGet.promise)
      .mockReturnValueOnce(retryGet.promise);
    const putMessageTodo = vi.fn(async () => failPut.promise);
    const onTodoError = vi.fn();
    const store = new TodoStore(createMockApi({ getTodos, putMessageTodo }), { onTodoError });

    const pGet = store.refreshTodos();
    expect(store.getSnapshot().todosStatus).toBe('loading');
    store.addTodo({ sessionId: 'top_1', messageId: 'm1', partner: 'planner', topic: 'Topic A', title: 'Chat', line: 'New' });
    await vi.waitFor(() => expect(putMessageTodo).toHaveBeenCalledTimes(1));

    // Initial GET returns while PUT is in flight -> discarded.
    firstGet.resolve({ todos: [makeTodo({ id: 'm_srv:0', line: 'Existing' })], struck_today: [], server_time: '2026-12-28T12:00:00.000Z' });
    await pGet;
    expect(store.getSnapshot().todosLoadedOnce).toBe(false);

    // PUT fails with non-409 -> store MUST retry GET so initial load recovers.
    failPut.reject(new Error('500'));
    await vi.waitFor(() => expect(getTodos).toHaveBeenCalledTimes(2));
    retryGet.resolve({ todos: [makeTodo({ id: 'm_srv:0', line: 'Existing' })], struck_today: [], server_time: '2026-12-28T12:01:00.000Z' });
    await vi.waitFor(() => expect(store.getSnapshot().todosLoadedOnce).toBe(true));
    expect(store.getSnapshot().todos.map((t) => t.id)).toEqual(['m_srv:0']);
  });

  it('retries discarded initial keeps GET after a failed keep mutation', async () => {
    const firstGet = deferred<{ keeps: KeepItem[] }>();
    const failPut = deferred<{ kept: boolean }>();
    const retryGet = deferred<{ keeps: KeepItem[] }>();
    const getKeeps = vi
      .fn<() => Promise<{ keeps: KeepItem[] }>>()
      .mockReturnValueOnce(firstGet.promise)
      .mockReturnValueOnce(retryGet.promise);
    const putMessageKeep = vi.fn(async () => failPut.promise);
    const onKeepError = vi.fn();
    const store = new TodoStore(createMockApi({ getKeeps, putMessageKeep }), { onKeepError });

    const pGet = store.refreshKeeps();
    store.setKeep({ sessionId: 'top_1', messageId: 'm1', kept: true });
    await vi.waitFor(() => expect(putMessageKeep).toHaveBeenCalledTimes(1));

    firstGet.resolve({ keeps: [makeKeep({ id: 'k_srv', message_id: 'm_srv' })] });
    await pGet;
    expect(store.getSnapshot().keepsLoadedOnce).toBe(false);

    failPut.reject(new Error('500'));
    await vi.waitFor(() => expect(getKeeps).toHaveBeenCalledTimes(2));
    retryGet.resolve({ keeps: [makeKeep({ id: 'k_srv', message_id: 'm_srv' })] });
    await vi.waitFor(() => expect(store.getSnapshot().keepsLoadedOnce).toBe(true));
    expect(store.getSnapshot().keeps.map((k) => k.id)).toEqual(['k_srv']);
  });

  it('preserves queued putBack and optimistic visibility when a hurry change follows it before strike resolves', async () => {
    const strikePut = deferred<PutTodoResult>();
    const putBackPut = deferred<PutTodoResult>();
    const hurryPut = deferred<PutTodoResult>();
    const putMessageTodo = vi
      .fn<(s: string, m: string, b: PutTodoRequest) => Promise<PutTodoResult>>()
      .mockReturnValueOnce(strikePut.promise)
      .mockReturnValueOnce(putBackPut.promise)
      .mockReturnValueOnce(hurryPut.promise);
    const item = makeTodo({ id: 'm1:1', n: 1, hurry: null });
    const store = new TodoStore(createMockApi({ putMessageTodo }));
    store.seed({ todos: [item], todosStatus: 'loaded', todosLoadedOnce: true });

    // 1. Strike enters flight.
    store.strikeTodo(item);
    await vi.waitFor(() => expect(putMessageTodo).toHaveBeenCalledTimes(1));
    // 2. Put back queued, then hurry changed on restored item before strike resolves.
    store.putBackTodo(store.getSnapshot().struckToday[0]);
    store.setTodoHurry(store.getSnapshot().todos[0], 'urgent');
    expect(store.getSnapshot().todos[0]?.hurry).toBe('urgent');

    strikePut.resolve({ todo: makeStruck({ id: 'm1:1', n: 1 }), changed: true });
    await vi.waitFor(() => expect(putMessageTodo).toHaveBeenCalledTimes(2));
    expect(putMessageTodo).toHaveBeenNthCalledWith(2, 'top_1', 'm1', { n: 1, waits: true });
    // Even after strike confirmed on the server, the queued putBack+hurry overlay keeps the row open & urgent.
    expect(store.getSnapshot().todos.map((t) => `${t.id}:${t.hurry}`)).toEqual(['m1:1:urgent']);
    expect(store.getSnapshot().struckToday).toHaveLength(0);

    putBackPut.resolve({ todo: makeTodo({ id: 'm1:1', n: 1, hurry: null }), changed: true });
    await vi.waitFor(() => expect(putMessageTodo).toHaveBeenCalledTimes(3));
    expect(putMessageTodo).toHaveBeenNthCalledWith(3, 'top_1', 'm1', { n: 1, hurry: 'urgent' });
    hurryPut.resolve({ todo: makeTodo({ id: 'm1:1', n: 1, hurry: 'urgent' }), changed: true });
  });

  it('keeps an optimistic add visible and resolves server n when hurry is tapped before add finishes', async () => {
    const addPut = deferred<PutTodoResult>();
    const hurryPut = deferred<PutTodoResult>();
    const putMessageTodo = vi
      .fn<(s: string, m: string, b: PutTodoRequest) => Promise<PutTodoResult>>()
      .mockReturnValueOnce(addPut.promise)
      .mockReturnValueOnce(hurryPut.promise);
    const store = new TodoStore(createMockApi({ putMessageTodo }));
    store.seed({ todos: [], todosStatus: 'loaded', todosLoadedOnce: true });

    store.addTodo({ sessionId: 'top_1', messageId: 'm1', partner: 'planner', topic: 'Topic A', title: 'Chat', line: 'New' });
    await vi.waitFor(() => expect(putMessageTodo).toHaveBeenCalledTimes(1));
    store.setTodoHurry(store.getSnapshot().todos[0], 'urgent');
    expect(store.getSnapshot().todos).toHaveLength(1);
    expect(store.getSnapshot().todos[0]?.hurry).toBe('urgent');

    addPut.resolve({ todo: makeTodo({ id: 'm1:3', n: 3, hurry: null }), changed: true });
    await vi.waitFor(() => expect(putMessageTodo).toHaveBeenCalledTimes(2));
    expect(putMessageTodo).toHaveBeenNthCalledWith(2, 'top_1', 'm1', { n: 3, hurry: 'urgent' });
    hurryPut.resolve({ todo: makeTodo({ id: 'm1:3', n: 3, hurry: 'urgent' }), changed: true });
  });

  it('resolves stored quick_replies label via getSessionMessages when answering an ending row from TodoTab', async () => {
    const answerEndTopic = vi.fn(async () => ({ outcome: 'accepted' as const, choice: 'Not yet' }));
    const getSessionMessages = vi.fn(async () => ({
      messages: [
        {
          id: 'm_end_1',
          session_id: 'top_end',
          content: { quick_replies: ['End it', 'Not yet'], end_topic: { why: 'Done.' } },
        } as unknown as import('../../../lib/apiClient/types').WorkbenchMessage,
      ],
    }));
    const store = new TodoStore(createMockApi({ answerEndTopic, getSessionMessages }));
    store.seed({
      todos: [makeTodo({ id: 'm_end_1:0', message_id: 'm_end_1', n: 0, session_id: 'top_end', kind: 'ending', note: 'Done.' })],
      todosStatus: 'loaded',
      todosLoadedOnce: true,
    });

    const result = await store.answerEnding({ sessionId: 'top_end', messageId: 'm_end_1', answer: 'stay' });
    expect(result).toEqual({ outcome: 'accepted', choice: 'Not yet' });
    expect(getSessionMessages).toHaveBeenCalledWith('top_end', { aroundId: 'm_end_1', limit: 1, cache: false });
    expect(answerEndTopic).toHaveBeenCalledWith('top_end', 'm_end_1', 'Not yet');
    expect(store.getSnapshot().todos).toHaveLength(0);
  });

  it('retries discarded initial GET after a failed answerEnding so loading never stalls', async () => {
    const firstGet = deferred<TodosResult>();
    const retryGet = deferred<TodosResult>();
    const failAnswer = deferred<{ outcome: 'accepted'; choice: string }>();
    const getTodos = vi
      .fn<() => Promise<TodosResult>>()
      .mockReturnValueOnce(firstGet.promise)
      .mockReturnValueOnce(retryGet.promise);
    const answerEndTopic = vi.fn(() => failAnswer.promise);
    const onEndingError = vi.fn();
    const store = new TodoStore(createMockApi({ getTodos, answerEndTopic }), { onEndingError });

    const pGet = store.refreshTodos();
    const pAns = store.answerEnding({ sessionId: 'top_end', messageId: 'm_end_1', answer: 'stay', choice: 'Not yet' });
    await vi.waitFor(() => expect(answerEndTopic).toHaveBeenCalledTimes(1));

    // Initial GET resolves while answerEnding is in flight -> discarded.
    firstGet.resolve({ todos: [makeTodo({ id: 'm_srv:0', line: 'Waiting' })], struck_today: [], server_time: '' });
    await pGet;
    expect(store.getSnapshot().todosLoadedOnce).toBe(false);

    // answerEnding fails -> store notifies onEndingError AND schedules retry GET.
    failAnswer.reject(new Error('network_error'));
    expect(await pAns).toBeNull();
    expect(onEndingError).toHaveBeenCalledTimes(1);
    await vi.waitFor(() => expect(getTodos).toHaveBeenCalledTimes(2));

    retryGet.resolve({ todos: [makeTodo({ id: 'm_srv:0', line: 'Waiting' })], struck_today: [], server_time: '' });
    await vi.waitFor(() => expect(store.getSnapshot().todosLoadedOnce).toBe(true));
    expect(store.getSnapshot().todos.map((t) => t.id)).toEqual(['m_srv:0']);
  });
});
