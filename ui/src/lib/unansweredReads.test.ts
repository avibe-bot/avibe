/** @vitest-environment jsdom */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { apiFetch } from './apiFetch';
import { invalidateInFlightGets } from './inFlightGets';
import { setLocalSnapshotPrincipal } from './localSnapshots';
import { abandonUnansweredReads, whenLineStands } from './unansweredReads';

type Said = 'cut' | 'half' | Response | (() => Response);
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
const page = (status: number) => new Response('<html>Bad gateway</html>', { status, headers: { 'Content-Type': 'text/html' } });

/** A line: while it is away every request is lost, `/health` too. */
const line = { away: false };
const asked: string[] = [];
let script: Said[] = [];

const answerLine = async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
  const path = new URL(String(input), window.location.href).pathname;
  asked.push(`${init?.method ?? 'GET'} ${path}`);
  if (init?.signal?.aborted) throw init.signal.reason;
  if (line.away) throw new TypeError('Load failed');
  if (path === '/health') return json({ status: 'ok' });
  const said = script.shift() ?? json({ n: asked.length });
  if (said === 'cut') throw new TypeError('Load failed');
  if (said === 'half') {
    const body = new ReadableStream<Uint8Array>({
      start(controller) { controller.enqueue(new TextEncoder().encode('{"todos": [')); controller.error(new TypeError('Load failed')); },
    });
    return new Response(body, { headers: { 'Content-Type': 'application/json' } });
  }
  return typeof said === 'function' ? said() : said;
};
const fetchMock = vi.fn(answerLine);
const reads = (path = '/api/todos') => asked.filter((each) => each === `GET ${path}`).length;
const wait = (ms: number) => vi.advanceTimersByTimeAsync(ms);
/** Follows a promise without leaving a rejection unhandled. */
const follow = <T,>(promise: Promise<T>) => {
  const seen: { value?: T; error?: unknown } = {};
  promise.then((value) => { seen.value = value; }, (error) => { seen.error = error; });
  return seen;
};

describe('a read nobody answers', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.stubGlobal('fetch', fetchMock);
    line.away = false;
    script = [];
    asked.length = 0;
  });
  afterEach(() => {
    abandonUnansweredReads();
    setLocalSnapshotPrincipal(null);
    invalidateInFlightGets();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it('is asked again quietly after one cut', async () => {
    script = ['cut', json({ todos: [1] })];
    const read = follow(apiFetch('/api/todos').then((answer) => answer.json()));
    await wait(0);
    expect(read).toEqual({});
    await wait(300);
    expect(read.value).toEqual({ todos: [1] });
    expect(reads()).toBe(2);
  });

  it('has not been answered when the line is cut in the middle of the answer', async () => {
    script = ['half', json({ todos: [2] })];
    const read = follow(apiFetch('/api/todos').then((answer) => answer.json()));
    await wait(300);
    expect(read.value).toEqual({ todos: [2] });
  });

  it('waits through ten seconds without a line, and goes on within about a second of its return', async () => {
    line.away = true;
    const read = follow(apiFetch('/api/todos').then((answer) => answer.json()));
    await wait(10_400);
    expect(read).toEqual({});
    // The line is looked for by one small question; the read itself rests.
    expect(reads()).toBeLessThanOrEqual(4);
    line.away = false;
    await wait(1_000);
    expect(read.value).toBeTruthy();
  });

  it.each([['online', () => window.dispatchEvent(new Event('online'))]])('asks at once on %s', async (_name, back) => {
    line.away = true;
    const read = follow(apiFetch('/api/todos').then((answer) => answer.json()));
    await wait(4_000);
    line.away = false;
    back();
    await wait(0);
    expect(read.value).toBeTruthy();
  });

  it('asks at once when the page is seen again', async () => {
    let shown: DocumentVisibilityState = 'visible';
    const spy = vi.spyOn(document, 'visibilityState', 'get').mockImplementation(() => shown);
    vi.spyOn(document, 'hasFocus').mockReturnValue(true);
    line.away = true;
    const read = follow(apiFetch('/api/todos').then((answer) => answer.json()));
    await wait(0);
    shown = 'hidden';
    document.dispatchEvent(new Event('visibilitychange'));
    await wait(60_000);
    expect(asked.filter((each) => each === 'GET /health')).toHaveLength(0);
    line.away = false;
    shown = 'visible';
    document.dispatchEvent(new Event('visibilitychange'));
    await wait(0);
    expect(read.value).toBeTruthy();
    spy.mockRestore();
  });

  it.each([502, 503, 504, 530])('takes a gateway page with %s for no answer', async (status) => {
    script = [page(status), json({ ok: 1 })];
    const read = follow(apiFetch('/api/todos').then((answer) => answer.status));
    await wait(300);
    expect(read.value).toBe(200);
  });

  it.each([504, 524])('takes the second %s for the answer: the instance may still be at work on the first', async (status) => {
    script = Array.from({ length: 200 }, () => () => page(status));
    const seen = follow(apiFetch('/api/models').then((answer) => answer.status));
    await wait(0);
    expect(seen.value).toBeUndefined();
    await wait(60_000);
    expect(seen.value).toBe(status);
    expect(reads('/api/models')).toBe(2);
  });

  it('goes on after one that took too long, also when it was shared with somebody who had come later', async () => {
    let answer: (response: Response) => void = () => {};
    fetchMock.mockImplementationOnce(answerLine).mockImplementationOnce((input, init) => {
      void answerLine(input, init);
      return new Promise((resolve) => { answer = resolve; });
    });
    script = ['cut'];
    const first = follow(apiFetch('/api/models').then((response) => response.json()));
    await wait(300);
    const second = follow(apiFetch('/api/models').then((response) => response.json()));
    await wait(0);
    script = [json({ late: 1 }), json({ late: 1 })];
    answer(page(504));
    await wait(5_000);
    expect([first, second]).toEqual([{ value: { late: 1 } }, { value: { late: 1 } }]);
  });

  it('takes Cloudflare\'s own JSON for no answer, and Avibe that starts for one that follows', async () => {
    script = [json({ error_code: 1033, error_name: 'argo_tunnel_error' }, 530), json({ error: { code: 'database_migrating' }, code: 'database_migrating' }, 503), json({ ok: 1 })];
    const read = follow(apiFetch('/api/todos').then((answer) => answer.status));
    await wait(1_000);
    expect(read.value).toBe(200);
  });

  it.each([
    [503, { error: 'private_storage_unavailable' }], [503, { ok: false, unreachable: true }], [502, { error: 'update_check_failed' }],
    [500, { error: 'x' }], [404, { error: 'not_found' }], [403, { error: 'forbidden' }],
  ])('hands over at once an answer that says no: %s', async (status, body) => {
    script = [json(body, status)];
    const read = follow(apiFetch('/api/todos').then(async (answer) => [answer.status, await answer.json()]));
    await wait(0);
    expect(read.value).toEqual([status, body]);
    await wait(30_000);
    expect(reads()).toBe(1);
  });

  it('tells the guard that Avibe is starting', async () => {
    script = [json({ code: 'database_migrating' }, 503)];
    const read = follow(apiFetch('/api/config').then((answer) => answer.status));
    await wait(0);
    expect(read.value).toBe(503);
  });

  it('does not ask without a pause when the line is said to be back and is not', async () => {
    line.away = true;
    follow(apiFetch('/api/todos'));
    const slow: { fail?: () => void } = {};
    await wait(299);
    fetchMock.mockImplementationOnce(() => new Promise((_, reject) => { slow.fail = () => reject(new TypeError('Load failed')); }));
    await wait(1);
    window.dispatchEvent(new Event('online')); // while its question is out
    const before = asked.length;
    slow.fail!();
    await wait(2_000);
    expect(asked.length - before).toBeLessThanOrEqual(6);
  });

  it('ends with its reader: nobody else gets what he asked for', async () => {
    // Named only after the read began, as on a cold start.
    line.away = true;
    const read = follow(apiFetch('/api/todos'));
    await wait(1_000);
    setLocalSnapshotPrincipal('remote:alice');
    await wait(1_000);
    expect(read).toEqual({});
    setLocalSnapshotPrincipal('remote:bob');
    await wait(0);
    expect((read.error as DOMException).name).toBe('AbortError');
    line.away = false;
    const before = reads();
    await wait(60_000);
    expect(reads()).toBe(before);
  });

  it('asks soon for who comes late to a long pause', async () => {
    script = Array.from({ length: 200 }, () => () => page(502));
    follow(apiFetch('/api/todos'));
    await wait(40_000);
    script = [page(502), json({ late: 1 })];
    const late = follow(apiFetch('/api/todos').then((answer) => answer.json()));
    await wait(400);
    expect(late.value).toEqual({ late: 1 });
  });

  it('waits until the database has been updated', async () => {
    line.away = true;
    const read = follow(apiFetch('/api/todos').then((answer) => answer.status));
    await wait(3_000);
    let updating = true;
    fetchMock.mockImplementation(async (input) => {
      const path = new URL(String(input), window.location.href).pathname;
      asked.push(`GET ${path}`);
      if (path === '/health') return json({ status: 'ok', ...(updating ? { phase: 'database_migrating' } : {}) });
      return updating ? json({ code: 'database_migrating' }, 503) : json({ ok: 1 });
    });
    const before = reads();
    await wait(10_000);
    expect(reads() - before).toBeLessThanOrEqual(2);
    updating = false;
    await wait(1_100);
    expect(read.value).toBe(200);
    fetchMock.mockImplementation(answerLine);
  });

  it('never sends a write twice', async () => {
    for (const method of ['POST', 'PUT', 'PATCH', 'DELETE']) {
      document.cookie = 'vibe_csrf_token=x';
      script = ['cut'];
      const write = follow(apiFetch('/api/todos', { method, body: '{}' }));
      await wait(60_000);
      expect(write.error).toBeInstanceOf(TypeError);
      expect(asked.filter((each) => each === `${method} /api/todos`)).toHaveLength(1);
    }
  });

  it('ends when nobody wants it any more', async () => {
    line.away = true;
    const controller = new AbortController();
    const read = follow(apiFetch('/api/todos', { signal: controller.signal }));
    await wait(2_000);
    controller.abort();
    await wait(0);
    expect((read.error as DOMException).name).toBe('AbortError');
    const before = asked.length;
    await wait(120_000);
    expect(asked.length).toBe(before);
  });

  it('ends when its caller leaves at hearing that nobody answered', async () => {
    line.away = true;
    const controller = new AbortController();
    const read = follow(apiFetch('/api/todos', { signal: controller.signal, onUnanswered: () => controller.abort() }));
    await wait(0);
    expect((read.error as DOMException).name).toBe('AbortError');
    const before = asked.length;
    await wait(60_000);
    expect(asked.length).toBe(before);
  });

  it('ends while its answer is being read, too', async () => {
    const controller = new AbortController();
    const reason = new DOMException('gone', 'AbortError');
    script = [() => new Response(new ReadableStream<Uint8Array>({ start(body) { body.enqueue(new TextEncoder().encode('{')); } }), { headers: { 'Content-Type': 'application/json' } })];
    const read = follow(apiFetch('/api/todos', { signal: controller.signal }));
    await wait(0);
    controller.abort(reason);
    await wait(0);
    expect(read.error).toBe(reason);
    await wait(30_000);
    expect(reads()).toBe(1);
  });

  it('asks once for however many wait for the same, and gives each his own answer', async () => {
    line.away = true;
    const all = [1, 2, 3].map(() => follow(apiFetch('/api/todos', { cache: 'no-store' }).then((answer) => answer.json())));
    await wait(5_000);
    line.away = false;
    const before = reads();
    await wait(1_100);
    expect(reads() - before).toBe(1);
    for (const each of all) expect(each.value).toEqual(all[0].value);
    expect(all[0].value).toBeTruthy();
  });

  it('gives who came while a question was out the answer to a later one', async () => {
    const late: { answer?: (response: Response) => void } = {};
    fetchMock.mockImplementationOnce(async () => { throw new TypeError('Load failed'); });
    const first = follow(apiFetch('/api/todos').then((answer) => answer.json()));
    await wait(0);
    fetchMock.mockImplementationOnce(() => new Promise((resolve) => { late.answer = resolve; }));
    await wait(300);
    invalidateInFlightGets();
    fetchMock.mockImplementationOnce(async () => { throw new TypeError('Load failed'); });
    const second = follow(apiFetch('/api/todos').then((answer) => answer.json()));
    await wait(0);
    script = [json({ state: 'after' })];
    late.answer!(json({ state: 'before' }));
    await wait(0);
    expect(first.value).toEqual({ state: 'before' });
    expect(second.value).toEqual({ state: 'after' });
  });

  it('keeps its pauses for one read nobody answers while the line stands', async () => {
    script = Array.from({ length: 200 }, () => () => page(502));
    follow(apiFetch('/api/slow'));
    await wait(60_000);
    expect(reads('/api/slow')).toBeLessThanOrEqual(9);
  });

  it('says it once to who asks for that, and rejects at once for who acts on it', async () => {
    script = ['cut', 'cut', json({ ok: 1 })];
    const told = vi.fn();
    const read = follow(apiFetch('/api/todos', { onUnanswered: told }));
    await wait(1_000);
    expect(read.value).toBeTruthy();
    expect(told).toHaveBeenCalledTimes(1);
    script = ['cut'];
    const once = follow(apiFetch('/api/todos', { unanswered: 'fail' }));
    await wait(0);
    expect(once.error).toBeInstanceOf(TypeError);
  });

  it('tells when the line is back, also to a page that came back without the focus', async () => {
    const hidden = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible');
    vi.spyOn(document, 'hasFocus').mockReturnValue(false);
    line.away = true;
    const seen = follow(whenLineStands());
    await wait(5_000);
    hidden.mockReturnValue('hidden');
    document.dispatchEvent(new Event('visibilitychange'));
    await wait(60_000);
    line.away = false;
    hidden.mockReturnValue('visible');
    document.dispatchEvent(new Event('visibilitychange'));
    await wait(20_000);
    expect(seen.value).toBe(true);
    vi.restoreAllMocks();
    expect(await whenLineStands()).toBe(false);
  });

  it('has one question for the line out at a time, however often the page comes back', async () => {
    line.away = true;
    follow(whenLineStands());
    await wait(2_000);
    for (let i = 0; i < 5; i += 1) { window.dispatchEvent(new Event('online')); await wait(10); }
    asked.length = 0;
    await wait(10_000);
    // The small question a second, and the wait's own one at its longest pause.
    expect(reads('/health')).toBeLessThanOrEqual(12);
  });

  it('asks for no line any more once the reader has changed', async () => {
    line.away = true;
    const seen = follow(whenLineStands());
    await wait(5_000);
    abandonUnansweredReads();
    await wait(0);
    expect(seen.error).toMatchObject({ name: 'AbortError' });
    asked.length = 0;
    await wait(60_000);
    expect(asked).toEqual([]);
  });

  it('lets the reader\'s own session read fail as before', async () => {
    script = ['cut'];
    const read = follow(apiFetch('/api/session'));
    await wait(0);
    expect(read.error).toBeInstanceOf(TypeError);
  });
});
