// What this document has open on the network right now, for the direct
// hand-over (docs/plans/remote-direct-ios.md section 7): every same-origin
// `fetch` until its body has been read, cancelled, or has not moved for a
// while; WebSockets to this origin (the terminals); and same-origin iframes
// (a Show Page runs its own requests). The hand-over waits until there are
// none, so it never closes a connection something of this page still uses.
// Subresources the browser loads by itself (images, scripts, styles) are not
// seen.
import { beginRequestVia, noteRequestVia } from './liveStreamVia';
import { notePageFirst } from './pageReport';

let inFlight = 0;
/** Non-read requests that have left the wrapper and have no answer yet. */
let writesUnderWay = 0;
const sockets = new Set<WebSocket>();
let fetchMode: 'count' | 'observe' | null = null;
/**
 * The holds that are open: while a hand-over closes quiet connections, and
 * while a return waits for the App's port. New requests wait for all of them.
 */
const holds = new Set<Promise<void>>();
/**
 * Return holds on `direct` version 4 (non-desktop): while a return's
 * `direct.status` call with `{ writes: 'held' }` is in flight, new
 * write-capable sockets wait alongside fetches so none can open before a
 * `yes: 'owed'` answer arrives.
 */
const socketHolds = new Set<Promise<void>>();
/**
 * Write-only holds (`direct` version 4, while confirmation over the public
 * name is still owed): same-origin non-read requests (anything other than GET
 * or HEAD) and new write-capable sockets wait until every write hold ends,
 * while reads continue.
 */
const writeHolds = new Set<Promise<void>>();

/**
 * A return whose first answer has not come: when the return began and how
 * long its hold lasted. One at a time; a later return replaces it.
 */
let awaitedReturn: { started: number; held: number } | null = null;

/**
 * A return that began at `started` (Date.now()) has let its requests go
 * after `held` ms: the first answer the instance makes to a request sent
 * from now on is that return's first answer (lib/pageReport).
 */
export function expectReturnAnswer(started: number, held: number): void {
  awaitedReturn = fetchMode === 'count' ? { started, held } : null;
}

/** A body that has not moved for this long no longer keeps the page busy. */
const BODY_IDLE_RELEASE_MS = 10_000;
// WebSocket.CLOSED, written out so a stand-in socket needs no constants.
const SOCKET_CLOSED = 3;

/** Counts one request until `done` is called (once). */
export function beginPageRequest(): () => void {
  inFlight += 1;
  let ended = false;
  return () => {
    if (ended) return;
    ended = true;
    inFlight -= 1;
  };
}

/**
 * Counts `socket` while it is connecting or open. Only where a hand-over can
 * happen (`installPageFetchCounting` ran); elsewhere nothing is kept.
 */
export function trackPageSocket(socket: WebSocket): void {
  if (fetchMode !== 'count') return;
  sockets.add(socket);
  if (typeof socket.addEventListener === 'function') {
    socket.addEventListener('close', () => sockets.delete(socket), { once: true });
  }
}

function sameOrigin(input: RequestInfo | URL): boolean {
  try {
    const raw = typeof input === 'string' || input instanceof URL ? input : input.url;
    return new URL(raw, window.location.href).origin === window.location.origin;
  } catch {
    return false;
  }
}

function requestMethod(input: RequestInfo | URL, init?: RequestInit): string {
  if (typeof init?.method === 'string') return init.method;
  if (
    typeof input === 'object'
    && input !== null
    && !(input instanceof URL)
    && typeof input.method === 'string'
  ) {
    return input.method;
  }
  return 'GET';
}

function isReadRequest(input: RequestInfo | URL, init?: RequestInit): boolean {
  const method = requestMethod(input, init).trim().toUpperCase();
  return method === 'GET' || method === 'HEAD';
}

/**
 * The same response, whose body calls `done` once it has been read to the end,
 * or has not moved for BODY_IDLE_RELEASE_MS (a body nobody reads, a cancel, a
 * failure). A response without a body is done at once.
 */
function countedUntilBodyEnds(response: Response, done: () => void): Response {
  const body = response.body;
  if (
    !body
    || typeof TransformStream === 'undefined'
    || response.status < 200
    || response.status > 599
  ) {
    done();
    return response;
  }
  let idle: ReturnType<typeof setTimeout> | null = null;
  const release = () => {
    if (idle !== null) clearTimeout(idle);
    idle = null;
    done();
  };
  const rearm = () => {
    if (idle !== null) clearTimeout(idle);
    idle = setTimeout(release, BODY_IDLE_RELEASE_MS);
  };
  rearm();
  const counted = body.pipeThrough(new TransformStream<Uint8Array, Uint8Array>({
    transform(chunk, controller) {
      rearm();
      controller.enqueue(chunk);
    },
    flush() {
      release();
    },
  }));
  const wrapped = new Response(counted, {
    status: response.status,
    statusText: response.statusText,
    headers: response.headers,
  });
  for (const name of ['url', 'redirected', 'type'] as const) {
    Object.defineProperty(wrapped, name, { value: response[name] });
  }
  return wrapped;
}

/**
 * Counts this document's same-origin `fetch` requests from now on. Installed
 * once, only where a hand-over can happen (the App with `direct` version 2).
 */
export function installPageFetchCounting(): void {
  installPageFetch('count');
}

/** Android needs the request's route without holding requests or taking ownership of bodies. */
export function installPageViaObservation(): void {
  installPageFetch('observe');
}

function installPageFetch(mode: 'count' | 'observe'): void {
  if (fetchMode || typeof window === 'undefined' || typeof window.fetch !== 'function') return;
  fetchMode = mode;
  const original = window.fetch.bind(window);
  window.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
    if (!sameOrigin(input)) return original(input, init);
    if (mode === 'observe') {
      const order = beginRequestVia();
      const response = await original(input, init);
      noteRequestVia(order, response.headers.get('X-Avibe-Via'));
      return response;
    }
    const readOnly = isReadRequest(input, init);
    // Sent only once every hold that applies to this request has ended:
    // all-request holds (hand-over, return) hold reads and writes alike, while
    // write holds hold only non-read requests. Re-checked in a loop so a hold
    // opened while another ends is waited for too. With none open it is
    // counted in the same turn it was made in.
    if (readOnly) {
      if (holds.size > 0) await pageRequestsReleased();
    } else if (pageWritesBlocked()) {
      await pageWritesUnblocked();
    }
    const done = beginPageRequest();
    const order = beginRequestVia();
    // Only a request sent after the return's hold can be its first answer.
    const awaited = awaitedReturn;
    let response: Response;
    if (!readOnly) writesUnderWay += 1;
    try {
      response = await original(input, init);
    } catch (error) {
      done();
      throw error;
    } finally {
      if (!readOnly) writesUnderWay -= 1;
    }
    // How this request arrived, where the instance said so on its answer.
    const via = response.headers.get('X-Avibe-Via');
    noteRequestVia(order, via);
    if (awaited !== null && awaited === awaitedReturn && (via === 'direct' || via === 'other')) {
      awaitedReturn = null;
      notePageFirst(Date.now() - awaited.started, via, awaited.held);
    }
    return countedUntilBodyEnds(response, done);
  };
}

/**
 * Resolves once no hold is open, at once when none is. A hold that opens
 * while this waits is waited for too.
 */
export async function pageRequestsReleased(): Promise<void> {
  while (holds.size > 0) await Promise.all(Array.from(holds));
}

/**
 * Holds this document's new same-origin requests until the returned function
 * is called. Holds may overlap (a hand-over and a return): requests go only
 * when every one of them has ended. New WebSockets are not held unless
 * `gateSockets` is true (used while a `direct` version 4 return's status read
 * is pending).
 */
export function holdPageRequests(options?: { gateSockets?: boolean }): () => void {
  let release: () => void = () => {};
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  holds.add(held);
  if (options?.gateSockets) socketHolds.add(held);
  let ended = false;
  return () => {
    if (ended) return;
    ended = true;
    holds.delete(held);
    if (options?.gateSockets) socketHolds.delete(held);
    release();
  };
}

/**
 * Resolves once no write hold is open, at once when none is. A write hold that
 * opens while this waits is waited for too.
 */
export async function pageWritesReleased(): Promise<void> {
  while (writeHolds.size > 0) await Promise.all(Array.from(writeHolds));
}

/** Whether a write hold is currently open. */
export function pageWritesHeld(): boolean {
  return writeHolds.size > 0;
}

/**
 * Whether any hold that blocks same-origin non-read fetches is open: an
 * all-request hold (hand-over, return) or a write-only hold (`yes: 'owed'`).
 */
export function pageWritesBlocked(): boolean {
  return holds.size > 0 || writeHolds.size > 0;
}

/**
 * Resolves once neither an all-request hold nor a write-only hold is open.
 * Re-checked in a loop so a hold opened while another ends is waited for too.
 */
export async function pageWritesUnblocked(): Promise<void> {
  while (holds.size > 0 || writeHolds.size > 0) {
    if (holds.size > 0) await pageRequestsReleased();
    if (writeHolds.size > 0) await pageWritesReleased();
  }
}

/**
 * Whether new write-capable sockets must wait: either a `direct` version 4
 * return's status read is pending (`socketHolds`) or a `yes: 'owed'` write
 * hold is active (`writeHolds`). Always false below version 4 and on desktop.
 */
export function pageSocketsBlocked(): boolean {
  return socketHolds.size > 0 || writeHolds.size > 0;
}

/**
 * Resolves once neither a `direct` version 4 return hold nor a write-only hold
 * is open. Re-checked in a loop so a `yes: 'owed'` write hold opened before
 * the return hold releases is waited for too.
 */
export async function pageSocketsUnblocked(): Promise<void> {
  while (socketHolds.size > 0 || writeHolds.size > 0) {
    if (socketHolds.size > 0) await Promise.all(Array.from(socketHolds));
    if (writeHolds.size > 0) await pageWritesReleased();
  }
}

/**
 * Holds this document's new same-origin non-read requests (anything other than
 * GET or HEAD) and new write-capable sockets until the returned function is
 * called. Write holds compose independently with `holdPageRequests`.
 */
export function holdPageWrites(): () => void {
  let release: () => void = () => {};
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  writeHolds.add(held);
  let ended = false;
  return () => {
    if (ended) return;
    ended = true;
    writeHolds.delete(held);
    release();
  };
}

function pruneClosedSockets(): void {
  for (const socket of Array.from(sockets)) {
    if (socket.readyState === SOCKET_CLOSED) sockets.delete(socket);
  }
}

function serviceWorkerControlled(): boolean {
  return typeof navigator !== 'undefined' && Boolean(navigator.serviceWorker?.controller);
}

/**
 * Whether this document can guarantee that no same-origin non-read leaves
 * while a write hold is active: the counting `window.fetch` wrapper is installed, no
 * same-origin iframe is mounted, no tracked write-capable socket is open, no
 * service worker controls the document, and no write has already left and waits
 * for its answer (a timer that ran on the return before the page knew of it:
 * its connection may reach the App only once the path carries).
 */
export function pageCanHoldWrites(): boolean {
  if (fetchMode !== 'count') return false;
  pruneClosedSockets();
  if (writesUnderWay > 0) return false;
  if (sockets.size > 0) return false;
  if (sameOriginFrameMounted()) return false;
  if (serviceWorkerControlled()) return false;
  return true;
}

function sameOriginFrameMounted(): boolean {
  if (typeof document === 'undefined') return false;
  for (const frame of Array.from(document.querySelectorAll('iframe'))) {
    const src = frame.getAttribute('src');
    if (!src) continue;
    try {
      const url = new URL(src, window.location.href);
      if (
        (url.protocol === 'https:' || url.protocol === 'http:')
        && url.origin === window.location.origin
      ) return true;
    } catch {
      // Not a URL this page could load.
    }
  }
  return false;
}

/**
 * What of this page uses the network now, the longest-lived first: a
 * same-origin frame, an open WebSocket, a request waiting for its answer.
 * Null when nothing does.
 */
export function pageConnectionsHeldBy(): 'frame' | 'socket' | 'request' | null {
  pruneClosedSockets();
  if (sameOriginFrameMounted()) return 'frame';
  if (sockets.size > 0) return 'socket';
  return inFlight > 0 ? 'request' : null;
}

export function pageConnectionsQuiet(): boolean {
  return pageConnectionsHeldBy() === null;
}
