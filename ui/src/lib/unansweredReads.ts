// A read that gets no answer is not an error, it is not finished (owner, 2027-01-03).
//
// The line under this page is cut often and briefly: a phone closes every connection when the App goes to
// the background, a tunnel reconnects, Avibe starts again. A GET that was on its way then is asked again
// here, quietly and with growing pauses, until it is answered or nobody waits for it any more. Pages see
// one slow read. That home cannot be reached is said in one place (`useServiceReadiness`), not by each list.
//
// Only reads come here. A write is never sent again: whether the first one arrived is not known.
import { getLocalSnapshotPrincipal, subscribeLocalSnapshotPrincipal } from './localSnapshots';
import { onPageReactivated } from './pageActivity';

/** Pauses before the 2nd, 3rd, ... question of one read; the last one repeats. */
export const UNANSWERED_PAUSES_MS: readonly number[] = [300, 700, 1_500, 3_000, 6_000, 12_000, 20_000];
/** While reads wait, one small question looks for the line, so that all of them go on once it is back. */
export const LINE_PROBE_MS = 1_000;
const LINE_PROBE_SLOW_MS = 5_000;
const LINE_PROBE_FAST_TRIES = 30;
const LINE_PROBE_DEADLINE_MS = 4_000;
/** A question that is out this long when the page comes back went out over the line from before. */
const STALE_QUESTION_MS = 3_000;

const GATEWAY_STATUS = (status: number) => (status >= 502 && status <= 504) || (status >= 520 && status <= 530);
/** The gateway has waited, and the instance may still be at work on the question. */
const TOOK_TOO_LONG = (status: number) => status === 504 || status === 524;
/** So often a read is given up by the gateway before that is its answer: asked without end, equal work would pile up. */
const TOO_LONG_TIMES = 2;
/** Avibe is there and comes up: the answer follows. */
const NOT_YET = new Set(['database_migrating', 'service_starting']);

/** Whether this is an answer of the instance, and not what something in between says for it: a gateway's page,
 *  or Cloudflare's own JSON (a numeric `error_code`). A refusal in the instance's JSON is an answer. */
async function isAnswer(response: Response, startingUpIsAnswer: boolean): Promise<boolean> {
  if (!GATEWAY_STATUS(response.status) || typeof response.clone !== 'function') return true;
  const body: unknown = await response.clone().json().catch(() => null);
  if (!body || typeof body !== 'object') return false;
  const { code, error_code: gatewayCode } = body as { code?: unknown; error_code?: unknown };
  if (typeof gatewayCode === 'number') return false;
  return startingUpIsAnswer || !(typeof code === 'string' && NOT_YET.has(code));
}

/** `fetch` rejects with these, and only these, when a request got no answer. */
const isLost = (error: unknown): boolean => error instanceof TypeError || error instanceof DOMException;

/** The answer with its JSON read to the end: a line that is cut in the middle of it has not answered. */
async function readWhole(response: Response): Promise<Response> {
  if (
    typeof Response === 'undefined' || !(response instanceof Response) || !response.body || response.bodyUsed
    || !/\bjson\b/i.test(response.headers.get('content-type') ?? '')
  ) return response;
  const whole = new Response(await response.arrayBuffer(), {
    status: response.status, statusText: response.statusText, headers: response.headers,
  });
  for (const name of ['url', 'redirected', 'type'] as const) Object.defineProperty(whole, name, { value: response[name] });
  return whole;
}

type Send = (signal: AbortSignal) => Promise<Response>;
type Waiter = { resolve: (response: Response) => void; reject: (reason: unknown) => void; leave: () => void };
type WaitingRead = {
  send: Send;
  startingUpIsAnswer: boolean;
  waiters: Set<Waiter>;
  /** How many questions got no answer. */
  tries: number;
  /** How many of them the gateway gave up waiting for. */
  tooLong: number;
  timer: ReturnType<typeof setTimeout> | null;
  question: { controller: AbortController; askedAt: number } | null;
  /** Asked for while a question was out: the next one goes at once. */
  again: boolean;
};

/** One per distinct read: however many callers wait for the same, it is asked once. */
const waiting = new Map<string, WaitingRead>();

let probeTimer: ReturnType<typeof setTimeout> | null = null;
let probeTries = 0;
let stopListening: (() => void) | null = null;

const abortReasonOf = (signal: AbortSignal): unknown => signal.reason ?? new DOMException('request aborted', 'AbortError');

function askAgain(key: string, read: WaitingRead): void {
  if (read.timer !== null) clearTimeout(read.timer);
  read.timer = null;
  if (read.question) {
    read.again = true;
    return;
  }
  read.again = false;
  // Who joins while the question is out waits for the next one: this one may be older than what he asks about.
  const askers = [...read.waiters];
  const question = { controller: new AbortController(), askedAt: Date.now() };
  read.question = question;
  void (async () => {
    const response = await read.send(question.controller.signal);
    if (TOOK_TOO_LONG(response.status) && (read.tooLong += 1) >= TOO_LONG_TIMES) return response;
    return await isAnswer(response, read.startingUpIsAnswer) ? readWhole(response) : null;
  })().catch((error: unknown) => {
    if (isLost(error)) return null;
    throw error;
  }).then((answer) => {
    read.question = null;
    if (!answer) {
      read.tries += 1;
      if (waiting.get(key) !== read) return;
      if (read.again) askAgain(key, read);
      else pause(key, read);
      return;
    }
    const canClone = typeof answer.clone === 'function';
    settle(key, read, askers, (waiter, last) => waiter.resolve(last || !canClone ? answer : answer.clone()));
  }, (error: unknown) => {
    read.question = null;
    settle(key, read, askers, (waiter) => waiter.reject(error));
  });
}

function settle(key: string, read: WaitingRead, askers: Waiter[], give: (waiter: Waiter, last: boolean) => void): void {
  const here = askers.filter((waiter) => read.waiters.has(waiter));
  here.forEach((waiter, index) => {
    waiter.leave();
    read.waiters.delete(waiter);
    give(waiter, index === here.length - 1);
  });
  read.again = false;
  if (waiting.get(key) !== read) return;
  if (read.waiters.size > 0) askAgain(key, read);
  else drop(key, read);
}

function pause(key: string, read: WaitingRead): void {
  read.again = false;
  // While the line is seen to be away only the small question goes out; its answer asks them all. The longest pause
  // stays, for a way to this instance on which nobody answers that question.
  const step = probeTries > 0 ? UNANSWERED_PAUSES_MS.length : Math.min(read.tries, UNANSWERED_PAUSES_MS.length);
  const delay = UNANSWERED_PAUSES_MS[step - 1];
  read.timer = setTimeout(() => askAgain(key, read), delay);
  lookForTheLine();
}

function drop(key: string, read: WaitingRead): void {
  if (read.timer !== null) clearTimeout(read.timer);
  read.timer = null;
  if (waiting.get(key) === read) waiting.delete(key);
  read.question?.controller.abort();
  if (waiting.size > 0) return;
  stopProbe();
  stopListening?.();
  stopListening = null;
}

function askAll(): void {
  const now = Date.now();
  for (const [key, read] of [...waiting]) {
    const out = read.question;
    askAgain(key, read);
    if (out && now - out.askedAt > STALE_QUESTION_MS) out.controller.abort();
  }
}

function listenForTheLine(): void {
  if (stopListening || typeof window === 'undefined') return;
  const stopReactivation = onPageReactivated(askAll);
  window.addEventListener('online', askAll);
  // What one reader asked for is not answered to the next one.
  let reader = getLocalSnapshotPrincipal();
  const stopReader = subscribeLocalSnapshotPrincipal((next) => {
    const left = reader !== null && next !== reader;
    reader = next;
    if (left) abandonUnansweredReads();
  });
  stopListening = () => {
    stopReactivation();
    stopReader();
    window.removeEventListener('online', askAll);
  };
}

function stopProbe(): void {
  if (probeTimer !== null) clearTimeout(probeTimer);
  probeTimer = null;
  probeTries = 0;
}

function lookForTheLine(): void {
  if (probeTimer !== null) return;
  probeTimer = setTimeout(() => void probe(), probeTries < LINE_PROBE_FAST_TRIES ? LINE_PROBE_MS : LINE_PROBE_SLOW_MS);
}

async function askForTheLine(): Promise<boolean> {
  const controller = new AbortController();
  const deadline = setTimeout(() => controller.abort(), LINE_PROBE_DEADLINE_MS);
  // While the database is being updated the page server answers, and nothing else does.
  const there = await fetch('/health', { cache: 'no-store', signal: controller.signal })
    .then(async (answer) => answer.ok && (await answer.json().catch(() => null) as { phase?: unknown } | null)?.phase !== 'database_migrating')
    .catch(() => false);
  clearTimeout(deadline);
  return there;
}

async function probe(): Promise<void> {
  const mine = probeTimer;
  // Nobody looks at the page: its reads keep their own pauses, and its return asks them all.
  const hidden = typeof document !== 'undefined' && document.visibilityState === 'hidden';
  const there = !hidden && await askForTheLine();
  // Nobody waited any more meanwhile: whoever waits now has a question of his own out.
  if (probeTimer !== mine) return;
  probeTimer = null;
  if (waiting.size === 0) {
    probeTries = 0;
  } else if (there) {
    // Only a line that was seen to be away has come back. One read nobody answers, while the line stands, keeps its pauses.
    const wasAway = probeTries > 0;
    probeTries = 0;
    if (wasAway) askAll();
  } else if (!hidden) {
    probeTries += 1;
    lookForTheLine();
  }
}

export type UntilAnsweredOptions = {
  /** What tells this read from others. */
  key: string;
  /** The caller's: once it is aborted nobody wants the answer. */
  signal?: AbortSignal;
  /** Called once, when the first question got no answer and the read goes on. */
  onUnanswered?: () => void;
  /** This caller acts on "Avibe is starting" itself. */
  startingUpIsAnswer?: boolean;
};

/** Sends `first`; gets it no answer, `send` is asked again until there is one. */
export async function untilAnswered(
  first: () => Promise<Response>,
  send: Send,
  { key, signal, onUnanswered, startingUpIsAnswer = false }: UntilAnsweredOptions,
): Promise<Response> {
  let tooLong = 0;
  try {
    const response = await first();
    // Not counted for others who wait for the same: the browser may have shared one question among them.
    if (TOOK_TOO_LONG(response.status)) tooLong = 1;
    if (await isAnswer(response, startingUpIsAnswer)) return await readWhole(response);
  } catch (error) {
    if (signal?.aborted || !isLost(error)) throw error;
  }
  if (signal?.aborted) throw abortReasonOf(signal);
  onUnanswered?.();
  // The caller may have left just then.
  if (signal?.aborted) throw abortReasonOf(signal);
  return new Promise<Response>((resolve, reject) => {
    let read = waiting.get(key);
    const fresh = !read;
    if (!read) {
      read = { send, startingUpIsAnswer, waiters: new Set(), tries: 1, tooLong, timer: null, question: null, again: false };
      waiting.set(key, read);
      listenForTheLine();
    }
    const joined = read;
    const onAbort = () => {
      waiter.leave();
      joined.waiters.delete(waiter);
      if (joined.waiters.size === 0) drop(key, joined);
      reject(abortReasonOf(signal!));
    };
    const waiter: Waiter = { resolve, reject, leave: () => signal?.removeEventListener('abort', onAbort) };
    signal?.addEventListener('abort', onAbort, { once: true });
    joined.waiters.add(waiter);
    if (fresh) {
      pause(key, joined);
    } else if (joined.timer !== null) {
      // He asks now: not at the end of the long pause others have come to.
      clearTimeout(joined.timer);
      joined.tries = 1;
      pause(key, joined);
    }
  });
}

/**
 * Resolves once this instance answers: with false when it does at once, with true when the line was away.
 * It is a waiting read like any other, and ends like one: rejects when its `signal` is aborted, or the reader changes.
 */
export async function whenLineStands(signal?: AbortSignal): Promise<boolean> {
  if (signal?.aborted) throw abortReasonOf(signal);
  let away = false;
  const ask = async () => {
    if (!await askForTheLine()) throw new TypeError('No line');
    return new Response(null);
  };
  await untilAnswered(ask, ask, { key: 'the line', signal, onUnanswered: () => { away = true; } });
  return away;
}

/** Ends every waiting read, as if its caller had left. */
export function abandonUnansweredReads(): void {
  const reason = new DOMException('The reader has changed', 'AbortError');
  for (const [key, read] of [...waiting]) {
    const waiters = [...read.waiters];
    read.waiters.clear();
    drop(key, read);
    for (const waiter of waiters) {
      waiter.leave();
      waiter.reject(reason);
    }
  }
  stopProbe();
}
