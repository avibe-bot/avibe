// @vitest-environment jsdom
import 'fake-indexeddb/auto';

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { WorkbenchSession } from '../context/ApiContext';

// Idle warming fills the local store with conversations the reader has not
// opened yet (and refreshes stale ones). What it must never do is more than
// that: send anything but the declared prefetch bootstrap read, run more than
// one at a time, run during a touch/voice hold or on a metered/slow line,
// fetch background sessions, exceed the origin cap, overwrite a chat the reader
// opened, or store/probe anything across a reader change.

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock('./apiFetch', () => ({ apiFetch }));

type Deferred<T> = { promise: Promise<T>; resolve: (value: T) => void; reject: (reason: unknown) => void };
const deferred = <T,>(): Deferred<T> => {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((done, fail) => {
    resolve = done;
    reject = fail;
  });
  return { promise, resolve, reject };
};

const bootstrapResponse = (
  sessionId: string,
  title = `live ${sessionId}`,
  lastActiveAt = '2026-11-05T00:00:01.000000Z',
) => Response.json({
  session: { id: sessionId, title, last_active_at: lastActiveAt, updated_at: lastActiveAt },
  capabilities: { can_chat: true },
  agents: [],
  default_agent_name: null,
  config: null,
  messages: [],
  next_after_id: null,
  next_before_id: null,
  queued: [],
  draft: { text: '', updated_at: null },
  turn_state: {},
});

const sessionOf = (path: string) => decodeURIComponent(path.split('/')[3]);
const answerWithRow = async (sessionId: string, title: string) => Response.json({
  ...(await bootstrapResponse(sessionId, title).json()),
  messages: [{
    id: `msg_${sessionId}_1`, session_id: sessionId, type: 'result', author: 'agent', text: 'prefetched row', content: {}, metadata: {},
    created_at: '2026-11-05T00:00:01.000000Z', updated_at: '2026-11-05T00:00:01.000000Z', delivered_at: null,
  }],
});

let prefetch: typeof import('./chatPrefetch');
let snapshots: typeof import('./chatSnapshots');
let store: typeof import('./localSnapshots');
let messageStore: typeof import('./localStore');
let pauseRegistry: typeof import('./backgroundWorkPause');

const storeAs = async (
  sessionId: string,
  title: string,
  lastActiveAt = '2026-11-05T00:00:01.000000Z',
) => {
  await messageStore.recordLocalStorePage(
    messageStore.beginLocalStoreRead(sessionId),
    { kind: 'tail' },
    { messages: [], next_before_id: null },
    { id: sessionId, title, last_active_at: lastActiveAt, updated_at: lastActiveAt } as WorkbenchSession,
    { agents: [], default_agent_name: null, can_chat: true, chat_message_font_size: null },
  );
};
const titleOf = async (sessionId: string) => (await snapshots.readChatSnapshot(sessionId))?.session.title ?? null;
const rowsOf = async (sessionId: string) =>
  ((await messageStore.readLocalStoreWindow(sessionId))?.messages ?? []).map((row) => row.text);
const storedTitleOf = async (sessionId: string) => (await messageStore.readLocalStoreWindow(sessionId))?.session?.title ?? null;

const readerOpens = (sessionId: string, title: string) => messageStore.recordLocalStorePage(
  messageStore.beginLocalStoreRead(sessionId),
  { kind: 'tail' },
  {
    messages: [{
      id: `msg_${sessionId}_5`, session_id: sessionId, type: 'result', author: 'agent', text: 'reader row', content: {}, metadata: {},
      created_at: '2026-11-05T00:00:05.000000Z', updated_at: '2026-11-05T00:00:05.000000Z', delivered_at: null,
    }],
    next_before_id: `msg_${sessionId}_5`,
  } as never,
  { id: sessionId, title } as WorkbenchSession,
  { agents: [], default_agent_name: null, can_chat: true, chat_message_font_size: null },
);

const requested = () => apiFetch.mock.calls.map(([path]) => sessionOf(path as string));

let idle: Array<{ id: number; run: () => void }> = [];
let nextIdleId = 1;

const flushMicrotasks = async (rounds = 30) => {
  for (let i = 0; i < rounds; i += 1) {
    await new Promise<void>((resolve) => setImmediate(resolve));
  }
};

const runIdle = async (advanceMs = 0) => {
  if (advanceMs > 0) {
    await vi.advanceTimersByTimeAsync(advanceMs);
  }
  const pending = idle.splice(0);
  for (const entry of pending) entry.run();
  await flushMicrotasks();
};

const requestOut = async () => {
  for (let i = 0; i < 40; i += 1) {
    if (apiFetch.mock.calls.length > 0) return;
    await flushMicrotasks();
  }
  expect(apiFetch).toHaveBeenCalled();
};

const pumpAll = async (steps = 12, paceMs = 1000) => {
  for (let i = 0; i < steps; i += 1) {
    await runIdle(i === 0 ? 0 : paceMs);
  }
};

class FakeConnection extends EventTarget {
  type?: string;
  saveData?: boolean;
  metered?: boolean;
  effectiveType?: string;
  set(fields: { type?: string; saveData?: boolean; metered?: boolean; effectiveType?: string }) {
    Object.assign(this, { type: undefined, saveData: undefined, metered: undefined, effectiveType: undefined }, fields);
    this.dispatchEvent(new Event('change'));
  }
}
const setConnection = (connection: object | undefined) => {
  Object.defineProperty(navigator, 'connection', { configurable: true, value: connection });
};
const setVisibility = (state: 'visible' | 'hidden') => {
  Object.defineProperty(document, 'visibilityState', { configurable: true, value: state });
};
const setOnLine = (online: boolean) => {
  Object.defineProperty(navigator, 'onLine', { configurable: true, value: online });
};

beforeEach(async () => {
  idle = [];
  nextIdleId = 1;
  // Fake timers for pacing/backoff/cooldown while keeping setImmediate live so
  // fake-indexeddb resolves deterministically without real wall-clock waits.
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] });
  vi.setSystemTime(new Date('2026-12-31T10:00:00Z'));
  vi.stubGlobal('requestIdleCallback', (run: () => void) => {
    const id = nextIdleId++;
    idle.push({ id, run });
    return id;
  });
  vi.stubGlobal('cancelIdleCallback', (id: number) => {
    idle = idle.filter((entry) => entry.id !== id);
  });
  apiFetch.mockReset();
  vi.resetModules();
  [prefetch, snapshots, store, messageStore, pauseRegistry] = await Promise.all([
    import('./chatPrefetch'),
    import('./chatSnapshots'),
    import('./localSnapshots'),
    import('./localStore'),
    import('./backgroundWorkPause'),
  ]);
  store.setLocalSnapshotPrincipal('local');
  await messageStore.readLocalStoreWindow('ses_warm_up');
});

afterEach(async () => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  Reflect.deleteProperty(window, 'avibeNative');
  Reflect.deleteProperty(navigator, 'connection');
  Reflect.deleteProperty(navigator, 'locks');
  Reflect.deleteProperty(navigator, 'onLine');
  Reflect.deleteProperty(document, 'visibilityState');
  store.setLocalSnapshotPrincipal(null);
  await store.clearLocalSnapshots();
});

describe('conversation prefetch', () => {
  it('sends only the bootstrap read, declared a prefetch, and stores its answer', async () => {
    apiFetch.mockImplementation(async (path: string) => bootstrapResponse(sessionOf(path)));
    prefetch.prefetchChatSnapshots(['ses a']);
    await runIdle();
    await flushMicrotasks();

    expect(apiFetch.mock.calls).toEqual([
      ['/api/sessions/ses%20a/bootstrap', { headers: { 'X-Avibe-Prefetch': '1' }, unanswered: 'fail' }],
    ]);
    expect(await titleOf('ses a')).toBe('live ses a');
  });

  it('warms unstored Sessions one at a time with a 1 s pause between reads', async () => {
    await storeAs('ses_1', 'opened before');
    const responses = new Map<string, Deferred<Response>>();
    let inFlight = 0;
    let mostInFlight = 0;
    apiFetch.mockImplementation((path: string) => {
      inFlight += 1;
      mostInFlight = Math.max(mostInFlight, inFlight);
      const response = deferred<Response>();
      responses.set(sessionOf(path), response);
      return response.promise.finally(() => {
        inFlight -= 1;
      });
    });

    prefetch.prefetchChatSnapshots(['ses_0', 'ses_1', 'ses_2', 'ses_3']);
    expect(apiFetch).not.toHaveBeenCalled();
    await runIdle();
    expect(requested()).toEqual(['ses_0']);
    // Strictly one in flight: running idle again does not start a second request.
    await runIdle();
    expect(requested()).toEqual(['ses_0']);

    responses.get('ses_0')!.resolve(bootstrapResponse('ses_0'));
    await flushMicrotasks();
    // Inside the 1 s pace pause, the next read has not started yet.
    await runIdle(500);
    expect(requested()).toEqual(['ses_0']);
    // After the 1 s pause, ses_1 (already stored & fresh) is skipped and ses_2 runs.
    await runIdle(600);
    expect(requested()).toEqual(['ses_0', 'ses_2']);

    responses.get('ses_2')!.resolve(bootstrapResponse('ses_2'));
    await flushMicrotasks();
    await runIdle(1000);
    expect(requested()).toEqual(['ses_0', 'ses_2', 'ses_3']);

    responses.get('ses_3')!.resolve(bootstrapResponse('ses_3'));
    await flushMicrotasks();

    expect(mostInFlight).toBe(1);
    expect(await titleOf('ses_0')).toBe('live ses_0');
    expect(await titleOf('ses_1')).toBe('opened before');
    expect(await titleOf('ses_2')).toBe('live ses_2');
    expect(await titleOf('ses_3')).toBe('live ses_3');
  });

  it('caps loopback at 8 and remote origins at 200', async () => {
    expect(prefetch.maxPrefetchCandidatesForOrigin('localhost')).toBe(8);
    expect(prefetch.maxPrefetchCandidatesForOrigin('127.0.0.1')).toBe(8);
    expect(prefetch.maxPrefetchCandidatesForOrigin('[::1]')).toBe(8);
    expect(prefetch.maxPrefetchCandidatesForOrigin('my-home.avibe.bot')).toBe(200);

    apiFetch.mockImplementation(async (path: string) => bootstrapResponse(sessionOf(path)));
    const feed = Array.from({ length: prefetch.CHAT_PREFETCH_CANDIDATES + 2 }, (_, i) => `ses_${i}`);
    prefetch.prefetchChatSnapshots(feed);
    await pumpAll(prefetch.CHAT_PREFETCH_CANDIDATES + 3, prefetch.CHAT_PREFETCH_PACE_MS);

    expect(requested()).toEqual(feed.slice(0, prefetch.CHAT_PREFETCH_CANDIDATES));
    expect(await titleOf(feed[prefetch.CHAT_PREFETCH_CANDIDATES - 1])).not.toBeNull();

    // Offered again, nothing is fetched a second time.
    prefetch.prefetchChatSnapshots(feed);
    await pumpAll(3, prefetch.CHAT_PREFETCH_PACE_MS);
    expect(requested()).toHaveLength(prefetch.CHAT_PREFETCH_CANDIDATES);
  });

  it('ranks unstored newest first, then stale stored chats, and never fetches background sessions', async () => {
    await storeAs('ses_fresh', 'fresh', '2026-12-31T08:00:00Z');
    await storeAs('ses_stale', 'stale old', '2026-12-31T05:00:00Z');
    apiFetch.mockImplementation(async (path: string) => bootstrapResponse(sessionOf(path), `live ${sessionOf(path)}`, '2026-12-31T09:00:00Z'));

    prefetch.prefetchChatSnapshots([
      { sessionId: 'ses_bg', lastActivityAt: '2026-12-31T09:59:00Z', visibility: 'background' },
      { sessionId: 'ses_sys', lastActivityAt: '2026-12-31T09:58:00Z', visibility: 'system' },
      { sessionId: 'ses_stale', lastActivityAt: '2026-12-31T09:00:00Z' },
      { sessionId: 'ses_fresh', lastActivityAt: '2026-12-31T08:00:00Z' },
      { sessionId: 'ses_older_new', lastActivityAt: '2026-12-31T07:00:00Z' },
      { sessionId: 'ses_newest_new', lastActivityAt: '2026-12-31T08:30:00Z' },
    ]);
    await pumpAll(6, prefetch.CHAT_PREFETCH_PACE_MS);

    expect(requested()).toEqual(['ses_newest_new', 'ses_older_new', 'ses_stale']);
    expect(await titleOf('ses_fresh')).toBe('fresh');
    expect(await titleOf('ses_stale')).toBe('live ses_stale');
  });

  it('stops on user touch/input and resumes after the interaction cooldown', async () => {
    apiFetch.mockImplementation(async (path: string) => bootstrapResponse(sessionOf(path)));
    prefetch.prefetchChatSnapshots(['ses_a']);
    document.dispatchEvent(new Event('pointerdown'));
    await runIdle(500);
    expect(apiFetch).not.toHaveBeenCalled();

    // Another touch extends the cooldown.
    document.dispatchEvent(new Event('touchstart'));
    await runIdle(1500);
    expect(apiFetch).not.toHaveBeenCalled();

    // Once the cooldown elapses with no input, warming resumes.
    await runIdle(600);
    expect(requested()).toEqual(['ses_a']);
  });

  it('stops while any voice hold is active and resumes once released', async () => {
    apiFetch.mockImplementation(async (path: string) => bootstrapResponse(sessionOf(path)));
    const release = pauseRegistry.beginBackgroundWorkPause();
    prefetch.prefetchChatSnapshots(['ses_a']);
    await runIdle();
    expect(apiFetch).not.toHaveBeenCalled();

    release();
    await runIdle();
    expect(requested()).toEqual(['ses_a']);
  });

  it('backs off for 30 s when the home takes longer than 2 s to answer', async () => {
    const slow = deferred<Response>();
    apiFetch
      .mockReturnValueOnce(slow.promise)
      .mockImplementation(async (path: string) => bootstrapResponse(sessionOf(path)));

    prefetch.prefetchChatSnapshots(['ses_slow', 'ses_next']);
    await runIdle();
    expect(requested()).toEqual(['ses_slow']);

    // Simulate a 2.5 s server response.
    await vi.advanceTimersByTimeAsync(2500);
    slow.resolve(bootstrapResponse('ses_slow'));
    await flushMicrotasks();

    // Still backed off after 10 s.
    await runIdle(10_000);
    expect(requested()).toEqual(['ses_slow']);

    // Resumes after the 30 s backoff expires.
    await runIdle(20_500);
    expect(requested()).toEqual(['ses_slow', 'ses_next']);
  });

  it('stays off metered, data-saving, slow-line, offline, and hidden states, and recovers', async () => {
    apiFetch.mockImplementation(async (path: string) => bootstrapResponse(sessionOf(path)));
    for (const connection of [
      { type: 'cellular' },
      { type: 'wifi', saveData: true },
      { metered: true },
      { effectiveType: 'slow-2g' },
      { effectiveType: '2g' },
      { effectiveType: '3g' },
    ]) {
      setConnection(connection);
      prefetch.prefetchChatSnapshots(['ses_a']);
      await runIdle();
    }
    setConnection({ type: 'wifi', effectiveType: '4g' });
    setOnLine(false);
    prefetch.prefetchChatSnapshots(['ses_a']);
    await runIdle();
    setOnLine(true);
    setVisibility('hidden');
    prefetch.prefetchChatSnapshots(['ses_a']);
    await runIdle();
    expect(apiFetch).not.toHaveBeenCalled();

    setVisibility('visible');
    document.dispatchEvent(new Event('visibilitychange'));
    await runIdle();
    expect(requested()).toEqual(['ses_a']);
  });

  it('runs where the Network Information API is missing', async () => {
    apiFetch.mockImplementation(async (path: string) => bootstrapResponse(sessionOf(path)));
    setConnection(undefined);
    prefetch.prefetchChatSnapshots(['ses_a']);
    await runIdle();
    expect(requested()).toEqual(['ses_a']);
  });

  it('defers when another tab holds the Web Lock and runs once available', async () => {
    apiFetch.mockImplementation(async (path: string) => bootstrapResponse(sessionOf(path)));
    let heldByOtherTab = true;
    Object.defineProperty(navigator, 'locks', {
      configurable: true,
      value: {
        request: vi.fn(async (_name: string, _opts: unknown, cb: (lock: unknown) => Promise<void>) => {
          await cb(heldByOtherTab ? null : { name: 'avibe.local-store.warm' });
        }),
      },
    });
    prefetch.prefetchChatSnapshots(['ses_a']);
    await runIdle();
    expect(apiFetch).not.toHaveBeenCalled();

    heldByOtherTab = false;
    await runIdle(2100);
    expect(requested()).toEqual(['ses_a']);
  });

  it('gives back a queued Session when the connection turns metered before idle, and takes it on recovery', async () => {
    apiFetch.mockImplementation(async (path: string) => bootstrapResponse(sessionOf(path)));
    const connection = new FakeConnection();
    connection.set({ type: 'wifi' });
    setConnection(connection);
    prefetch.prefetchChatSnapshots(['ses_a']);
    connection.set({ type: 'cellular' });
    await runIdle();
    expect(apiFetch).not.toHaveBeenCalled();

    connection.set({ type: 'ethernet' });
    await runIdle();
    expect(requested()).toEqual(['ses_a']);
  });

  it('offers again when a page loaded in the background is shown', async () => {
    apiFetch.mockImplementation(async (path: string) => bootstrapResponse(sessionOf(path)));
    setVisibility('hidden');
    prefetch.prefetchChatSnapshots(['ses_a', 'ses_b']);
    await runIdle();
    expect(apiFetch).not.toHaveBeenCalled();

    setVisibility('visible');
    document.dispatchEvent(new Event('visibilitychange'));
    await pumpAll(3, prefetch.CHAT_PREFETCH_PACE_MS);
    expect(requested()).toEqual(['ses_a', 'ses_b']);
  });

  it('backs off on transient 502/503/network errors without burning the per-open budget, and paces 403/404 responses', async () => {
    // 502 backs off for 30 s and does not consume the per-open fetch cap.
    apiFetch
      .mockResolvedValueOnce(Response.json({ error: 'bad gateway' }, { status: 502 }))
      .mockResolvedValueOnce(Response.json({ error: 'forbidden' }, { status: 403 }))
      .mockResolvedValueOnce(Response.json({ error: 'not found' }, { status: 404 }))
      .mockImplementation(async (path: string) => bootstrapResponse(sessionOf(path)));

    prefetch.prefetchChatSnapshots(['ses_a', 'ses_b', 'ses_c']);
    await runIdle();
    expect(requested()).toEqual(['ses_a']);
    // Still backed off at 10 s.
    await runIdle(10_000);
    expect(requested()).toEqual(['ses_a']);
    // After 30 s backoff expires, ses_b gets 403 and is paced by 1 s (no burst).
    await runIdle(20_500);
    expect(requested()).toEqual(['ses_a', 'ses_b']);
    await runIdle(500);
    expect(requested()).toEqual(['ses_a', 'ses_b']);
    await runIdle(600);
    expect(requested()).toEqual(['ses_a', 'ses_b', 'ses_c']);
    // ses_a was returned to the queue after 502 and now succeeds once the home is back.
    await runIdle(prefetch.CHAT_PREFETCH_PACE_MS);
    expect(requested()).toEqual(['ses_a', 'ses_b', 'ses_c', 'ses_a']);
    expect(await titleOf('ses_a')).toBe('live ses_a');
  });

  it('does not warm when the local store cannot be read (null warm index)', async () => {
    const spy = vi.spyOn(messageStore, 'readLocalStoreWarmIndex').mockResolvedValueOnce(null);
    apiFetch.mockImplementation(async (path: string) => bootstrapResponse(sessionOf(path)));
    prefetch.prefetchChatSnapshots(['ses_a', 'ses_b']);
    await runIdle();
    await runIdle(prefetch.CHAT_PREFETCH_PACE_MS);
    expect(apiFetch).not.toHaveBeenCalled();
    spy.mockRestore();
  });

  it('repairs stored chats that have a tail gap after a stream disconnect', async () => {
    await storeAs('ses_gapped', 'before gap', '2026-12-31T08:00:00Z');
    messageStore.noteLocalStoreStreamGap();
    const streamed = messageStore.recordLocalStoreStreamRow({
      id: 'msg_after_gap', session_id: 'ses_gapped', type: 'result', author: 'agent', text: 'streamed after gap',
      content: {}, metadata: {}, created_at: '2026-12-31T09:00:00Z', updated_at: '2026-12-31T09:00:00Z', delivered_at: null,
    });
    await vi.advanceTimersByTimeAsync(60);
    await streamed;
    apiFetch.mockImplementation(async (path: string) => bootstrapResponse(sessionOf(path), 'repaired', '2026-12-31T09:00:00Z'));

    prefetch.prefetchChatSnapshots([{ sessionId: 'ses_gapped', lastActivityAt: '2026-12-31T09:00:00Z' }]);
    await runIdle();
    expect(requested()).toEqual(['ses_gapped']);
    expect(await titleOf('ses_gapped')).toBe('repaired');
  });

  it('stops warming on 401 until the reader changes, and drops prior reader candidates on switch', async () => {
    apiFetch
      .mockResolvedValueOnce(Response.json({ error: 'unauthorized' }, { status: 401 }))
      .mockImplementation(async (path: string) => bootstrapResponse(sessionOf(path)));

    prefetch.prefetchChatSnapshots(['ses_alice_1', 'ses_alice_2']);
    await runIdle();
    expect(requested()).toEqual(['ses_alice_1']);
    await runIdle(5000);
    expect(requested()).toEqual(['ses_alice_1']);

    // Switch to Bob: Alice's queued ses_alice_2 is NEVER requested under Bob.
    store.setLocalSnapshotPrincipal('remote:bob');
    await runIdle(5000);
    expect(requested()).toEqual(['ses_alice_1']);

    // Bob's own candidates warm normally.
    prefetch.prefetchChatSnapshots(['ses_bob_1']);
    await runIdle();
    expect(requested()).toEqual(['ses_alice_1', 'ses_bob_1']);
  });

  it('leaves alone a chat the reader opened while the prefetch was out', async () => {
    const response = deferred<Response>();
    apiFetch.mockReturnValue(response.promise);
    prefetch.prefetchChatSnapshots(['ses_a']);
    await runIdle();
    await requestOut();
    vi.advanceTimersByTime(10);
    await readerOpens('ses_a', 'opened by the reader');
    response.resolve(await answerWithRow('ses_a', 'prefetched'));
    await flushMicrotasks();
    expect(await rowsOf('ses_a')).toEqual(['prefetched row', 'reader row']);
    expect(await storedTitleOf('ses_a')).toBe('opened by the reader');
  });

  it('takes the main Bot conversation first and refreshes it, even stored and not among the recent', async () => {
    await storeAs('ses_main', 'stored before');
    apiFetch.mockImplementation(async (path: string) => bootstrapResponse(sessionOf(path)));

    prefetch.prefetchChatSnapshots(['ses_0', 'ses_1', 'ses_2'], { pinned: 'ses_main' });
    await runIdle();

    expect(requested()).toEqual(['ses_main']);
    expect(apiFetch.mock.calls[0]).toEqual(['/api/sessions/ses_main/bootstrap', { headers: { 'X-Avibe-Prefetch': '1' }, unanswered: 'fail' }]);
    expect(await titleOf('ses_main')).toBe('live ses_main');

    await runIdle(prefetch.CHAT_PREFETCH_PACE_MS);
    expect(requested()).toEqual(['ses_main', 'ses_0']);

    // Once per document, like every other Session.
    prefetch.prefetchChatSnapshots(['ses_0'], { pinned: 'ses_main' });
    await runIdle(prefetch.CHAT_PREFETCH_PACE_MS);
    expect(requested().filter((id) => id === 'ses_main')).toHaveLength(1);
  });

  it('goes ahead of recent Sessions already queued when the main Bot becomes known later, and once', async () => {
    const main = deferred<Response>();
    apiFetch.mockImplementation((path: string) => (
      sessionOf(path) === 'ses_main' ? main.promise : Promise.resolve(bootstrapResponse(sessionOf(path)))
    ));
    prefetch.prefetchChatSnapshots(['ses_0', 'ses_1', 'ses_2', 'ses_main']);
    prefetch.prefetchChatSnapshots(['ses_0', 'ses_1', 'ses_2', 'ses_main'], { pinned: 'ses_main' });
    await runIdle();
    expect(requested()).toEqual(['ses_main']);

    main.resolve(bootstrapResponse('ses_main'));
    await flushMicrotasks();
    await pumpAll(5, prefetch.CHAT_PREFETCH_PACE_MS);
    expect(requested()).toEqual(['ses_main', 'ses_0', 'ses_1', 'ses_2']);
    expect(await titleOf('ses_main')).toBe('live ses_main');
  });

  it.each([
    { when: 'when offered', openAt: 'offer' },
    { when: 'before its turn comes', openAt: 'queue' },
  ])('leaves the main Bot conversation alone while it is the chat open $when', async ({ openAt }) => {
    apiFetch.mockImplementation(async (path: string) => bootstrapResponse(sessionOf(path)));
    const recent = ['ses_0', 'ses_main'];
    prefetch.prefetchChatSnapshots(recent, { pinned: 'ses_main', open: openAt === 'offer' ? 'ses_main' : null });
    if (openAt === 'queue') prefetch.prefetchChatSnapshots(recent, { pinned: 'ses_main', open: 'ses_main' });
    await pumpAll(3, prefetch.CHAT_PREFETCH_PACE_MS);
    expect(requested()).toEqual(['ses_0']);
  });

  it('leaves alone a main Bot chat the reader stored while its refresh was out', async () => {
    await storeAs('ses_main', 'stored before');
    const response = deferred<Response>();
    apiFetch.mockReturnValue(response.promise);
    prefetch.prefetchChatSnapshots([], { pinned: 'ses_main' });
    await runIdle();
    await requestOut();
    vi.advanceTimersByTime(10);
    await readerOpens('ses_main', 'opened by the reader');
    response.resolve(await answerWithRow('ses_main', 'prefetched'));
    await flushMicrotasks();
    expect(await rowsOf('ses_main')).toEqual(['prefetched row', 'reader row']);
    expect(await storedTitleOf('ses_main')).toBe('opened by the reader');
  });

  it('gives the main Bot conversation back when conditions turn, and refreshes it once they recover', async () => {
    apiFetch.mockImplementation(async (path: string) => bootstrapResponse(sessionOf(path)));
    const connection = new FakeConnection();
    connection.set({ type: 'wifi' });
    setConnection(connection);
    prefetch.prefetchChatSnapshots([], { pinned: 'ses_main' });
    connection.set({ type: 'cellular' });
    await runIdle();
    expect(apiFetch).not.toHaveBeenCalled();

    connection.set({ type: 'wifi' });
    await runIdle();
    expect(requested()).toEqual(['ses_main']);
  });

  it('stores nothing when the reader changed while the request was out', async () => {
    const response = deferred<Response>();
    apiFetch.mockReturnValue(response.promise);
    prefetch.prefetchChatSnapshots(['ses_a']);
    await runIdle();
    await requestOut();
    store.setLocalSnapshotPrincipal('remote:bob');
    response.resolve(bootstrapResponse('ses_a', 'answered for the last reader'));
    await flushMicrotasks();
    expect(await titleOf('ses_a')).toBeNull();
  });

  it('writes the prefetched conversation into the local message store too, and forgets it there on a 404', async () => {
    const message = {
      id: 'msg_1', session_id: 'ses_a', type: 'result', author: 'agent', text: 'prefetched', content: {}, metadata: {},
      created_at: '2026-11-05T00:00:01.000000Z', updated_at: '2026-11-05T00:00:01.000000Z', delivered_at: null,
    };
    const held = async () => ((await messageStore.readLocalStoreWindow('ses_a'))?.messages ?? []).map((row) => row.text);
    apiFetch.mockImplementation(async () => Response.json({ ...(await bootstrapResponse('ses_a').json()), messages: [message] }));
    prefetch.prefetchChatSnapshots(['ses_a']);
    await runIdle();
    expect(await held()).toEqual(['prefetched']);

    // A refresh of the pinned conversation the server now refuses.
    apiFetch.mockImplementation(async () => Response.json({ error: 'Session not found' }, { status: 404 }));
    prefetch.prefetchChatSnapshots([], { pinned: 'ses_a' });
    await runIdle(prefetch.CHAT_PREFETCH_PACE_MS);
    expect(await held()).toEqual([]);
  });

  it('deletes a record stored meanwhile when the server answers 404', async () => {
    const response = deferred<Response>();
    apiFetch.mockReturnValue(response.promise);
    prefetch.prefetchChatSnapshots(['ses_a']);
    await runIdle();
    await requestOut();
    await storeAs('ses_a', 'stored meanwhile');
    response.resolve(Response.json({ error: 'Session not found' }, { status: 404 }));
    await flushMicrotasks();
    expect(await titleOf('ses_a')).toBeNull();
  });

  it('merges named sidebar topic candidates and clears them on reader switch', async () => {
    apiFetch.mockImplementation(async (path: string) => bootstrapResponse(sessionOf(path)));
    prefetch.offerChatPrefetchSource('topics', [
      { sessionId: 'ses_topic_1', lastActivityAt: '2026-12-31T08:00:00Z', visibility: 'foreground' },
      { sessionId: 'ses_topic_bg', lastActivityAt: '2026-12-31T09:00:00Z', visibility: 'background' },
    ]);
    await runIdle();
    expect(requested()).toEqual(['ses_topic_1']);

    // Switching readers drops prior topic candidates before they can ever be probed.
    prefetch.offerChatPrefetchSource('topics', [{ sessionId: 'ses_alice_topic', lastActivityAt: '2026-12-31T09:30:00Z' }]);
    store.setLocalSnapshotPrincipal('remote:bob');
    await runIdle(prefetch.CHAT_PREFETCH_PACE_MS);
    expect(requested()).toEqual(['ses_topic_1']);
  });

  it('caps transient retries per chat so a failing main Bot cannot starve other chats (finding E) and fresh chats do not consume the cap (finding D)', async () => {
    // 8 fresh stored chats whose session last_active_at is newer than their message time, plus 1 older unstored chat.
    for (let i = 0; i < 8; i += 1) {
      await storeAs(`ses_fresh_${i}`, `fresh ${i}`, '2026-12-31T09:00:00Z');
    }
    apiFetch.mockImplementation(async (path: string) => (
      sessionOf(path) === 'ses_main'
        ? Response.json({ error: 'internal' }, { status: 500 })
        : bootstrapResponse(sessionOf(path))
    ));
    const freshInbox = Array.from({ length: 8 }, (_, i) => ({ sessionId: `ses_fresh_${i}`, lastActivityAt: '2026-12-31T09:00:00Z' }));
    prefetch.prefetchChatSnapshots(freshInbox, { pinned: 'ses_main' });
    prefetch.offerChatPrefetchSource('topics', [{ sessionId: 'ses_unstored_9', lastActivityAt: '2026-12-31T07:00:00Z' }]);
    await runIdle();
    expect(requested()).toEqual(['ses_main']);
    // Re-offering while ses_main failed must NOT put ses_main back ahead of ses_unstored_9.
    prefetch.prefetchChatSnapshots(freshInbox, { pinned: 'ses_main' });
    await runIdle(prefetch.CHAT_PREFETCH_SLOW_BACKOFF_MS + 1000);
    expect(requested()).toEqual(['ses_main', 'ses_unstored_9']);
    expect(await titleOf('ses_unstored_9')).toBe('live ses_unstored_9');
  });

  describe('native network capability (network: 1)', () => {
    const installNativeShell = (
      capabilities: Record<string, number> = { network: 1 },
      statusImpl?: () => Promise<unknown>,
    ) => {
      const statusDeferred = deferred<unknown>();
      const call = vi.fn((method: string) => {
        if (method === 'network.status') {
          return statusImpl ? statusImpl() : statusDeferred.promise;
        }
        return Promise.resolve(null);
      });
      const on = vi.fn((event: string, handler: (payload: unknown) => void) => {
        const listener = (nativeEvent: Event) => handler((nativeEvent as CustomEvent<unknown>).detail);
        window.addEventListener(`avibe:native:${event}`, listener);
        return () => window.removeEventListener(`avibe:native:${event}`, listener);
      });
      Object.defineProperty(window, 'avibeNative', {
        configurable: true,
        value: { contract: 1, platform: 'ios', shellVersion: '1.0 (1)', capabilities, call, on },
      });
      return {
        call,
        on,
        statusDeferred,
        dispatchChanged: (detail: unknown) => {
          window.dispatchEvent(new CustomEvent('avibe:native:network.changed', { detail }));
        },
      };
    };

    it('behaves identically to today when window.avibeNative lacks the network capability', async () => {
      const shell = installNativeShell({ push: 1 });
      apiFetch.mockImplementation(async (path: string) => bootstrapResponse(sessionOf(path)));

      prefetch.prefetchChatSnapshots(['ses_a']);
      await runIdle();

      expect(shell.call).not.toHaveBeenCalled();
      expect(requested()).toEqual(['ses_a']);
    });

    it('waits for the first network.status answer (no parameters), then warms when both flags are false', async () => {
      const shell = installNativeShell();
      apiFetch.mockImplementation(async (path: string) => bootstrapResponse(sessionOf(path)));

      prefetch.prefetchChatSnapshots(['ses_a']);
      await runIdle();
      await runIdle(2000);

      expect(shell.call).toHaveBeenCalledTimes(1);
      expect(shell.call.mock.calls[0]).toEqual(['network.status']);
      expect(requested()).toEqual([]);

      shell.statusDeferred.resolve({ sequence: 1, expensive: false, constrained: false });
      await flushMicrotasks();
      await runIdle();

      expect(requested()).toEqual(['ses_a']);
    });

    it('blocks warming on expensive or constrained, and resumes once a higher-sequence event clears both', async () => {
      const shell = installNativeShell();
      apiFetch.mockImplementation(async (path: string) => bootstrapResponse(sessionOf(path)));

      prefetch.prefetchChatSnapshots(['ses_a']);
      shell.statusDeferred.resolve({ sequence: 1, expensive: true, constrained: false });
      await flushMicrotasks();
      await runIdle();
      expect(requested()).toEqual([]);

      // Constrained (Low Data Mode) also keeps warming stopped.
      shell.dispatchChanged({ sequence: 2, expensive: false, constrained: true });
      await runIdle(1000);
      expect(requested()).toEqual([]);

      // Switching readers on the same phone keeps the blocked device network state.
      store.setLocalSnapshotPrincipal('remote:bob');
      prefetch.prefetchChatSnapshots(['ses_b']);
      await runIdle(1000);
      expect(requested()).toEqual([]);

      // Returning to Wi-Fi / normal data mode resumes warming.
      shell.dispatchChanged({ sequence: 3, expensive: false, constrained: false });
      await runIdle();
      expect(requested()).toEqual(['ses_b']);
    });

    it('lets an in-flight read finish when expensive flips true, and starts no further read until cleared', async () => {
      const shell = installNativeShell();
      const firstRead = deferred<Response>();
      apiFetch.mockImplementation((path: string) => (
        sessionOf(path) === 'ses_a' ? firstRead.promise : Promise.resolve(bootstrapResponse(sessionOf(path)))
      ));

      prefetch.prefetchChatSnapshots(['ses_a', 'ses_b']);
      shell.statusDeferred.resolve({ sequence: 1, expensive: false, constrained: false });
      await flushMicrotasks();
      await runIdle();
      await requestOut();
      expect(requested()).toEqual(['ses_a']);

      // Switch to cellular while ses_a is in flight.
      shell.dispatchChanged({ sequence: 2, expensive: true, constrained: false });
      firstRead.resolve(bootstrapResponse('ses_a', 'finished ses_a'));
      await flushMicrotasks();

      // The present read completed and was stored, and ses_b is NOT started.
      expect(await titleOf('ses_a')).toBe('finished ses_a');
      await pumpAll(4, prefetch.CHAT_PREFETCH_PACE_MS);
      expect(requested()).toEqual(['ses_a']);

      // Switching back to unmetered resumes with ses_b.
      shell.dispatchChanged({ sequence: 3, expensive: false, constrained: false });
      await runIdle();
      expect(requested()).toEqual(['ses_a', 'ses_b']);
    });

    it('keeps the highest sequence and ignores out-of-order or stale events and answers', async () => {
      const shell = installNativeShell();
      apiFetch.mockImplementation(async (path: string) => bootstrapResponse(sessionOf(path)));

      prefetch.prefetchChatSnapshots(['ses_a']);
      // Event with sequence 5 arrives before network.status answers with stale sequence 2.
      shell.dispatchChanged({ sequence: 5, expensive: true, constrained: false });
      shell.statusDeferred.resolve({ sequence: 2, expensive: false, constrained: false });
      await flushMicrotasks();
      await runIdle();
      expect(requested()).toEqual([]);

      // Another stale event (sequence 5 duplicate / sequence 4 older) is ignored.
      shell.dispatchChanged({ sequence: 5, expensive: false, constrained: false });
      shell.dispatchChanged({ sequence: 4, expensive: false, constrained: false });
      await runIdle();
      expect(requested()).toEqual([]);

      // Strictly higher sequence 6 takes effect.
      shell.dispatchChanged({ sequence: 6, expensive: false, constrained: false });
      await runIdle();
      expect(requested()).toEqual(['ses_a']);
    });

    it('falls back to warming after 5 s with no answer, and still honours a late expensive event', async () => {
      const shell = installNativeShell();
      apiFetch.mockImplementation(async (path: string) => bootstrapResponse(sessionOf(path)));

      prefetch.prefetchChatSnapshots(['ses_a', 'ses_b']);
      await runIdle(prefetch.CHAT_PREFETCH_NATIVE_NETWORK_WAIT_MS - 1);
      expect(requested()).toEqual([]);

      // At 5 s, fallback lets warming begin as today.
      await runIdle(1);
      expect(requested()).toEqual(['ses_a']);

      // A late change event reporting cellular stops further reads.
      shell.dispatchChanged({ sequence: 1, expensive: true, constrained: false });
      await pumpAll(4, prefetch.CHAT_PREFETCH_PACE_MS);
      expect(requested()).toEqual(['ses_a']);
    });

    it('falls back to warming as today when network.status rejects or returns malformed data', async () => {
      const shell = installNativeShell({ network: 1 }, () => Promise.reject(new Error('bridge failed')));
      apiFetch.mockImplementation(async (path: string) => bootstrapResponse(sessionOf(path)));

      prefetch.prefetchChatSnapshots(['ses_a']);
      await flushMicrotasks();
      await runIdle();
      expect(shell.call).toHaveBeenCalledWith('network.status');
      expect(requested()).toEqual(['ses_a']);
    });

    it('falls back to warming as today when network.status returns an invalid payload', async () => {
      const shell = installNativeShell({ network: 1 }, () => Promise.resolve({ sequence: 'bad', expensive: 'no' }));
      apiFetch.mockImplementation(async (path: string) => bootstrapResponse(sessionOf(path)));

      prefetch.prefetchChatSnapshots(['ses_a']);
      await flushMicrotasks();
      await runIdle();
      expect(shell.call).toHaveBeenCalledWith('network.status');
      expect(requested()).toEqual(['ses_a']);
    });
  });
});
