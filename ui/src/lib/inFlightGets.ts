/**
 * Single-flight in-flight GET de-duplication for `apiFetch`.
 *
 * Only idempotent GET requests join an already-in-flight entry with the same
 * canonical URL, credentials, request options, and normalized headers. Entries
 * are removed as soon as the underlying fetch settles (no post-response cache),
 * when every waiter aborts, or when invalidated by a mutation, stream event,
 * or connectivity gap.
 */

/**
 * Maximum age of an in-flight GET that a later caller may join. Past this
 * window, a hung no-deadline request (e.g. a half-open socket) must not capture
 * subsequent polls forever; the new caller starts its own fetch while existing
 * waiters on the older entry continue undisturbed.
 */
export const IN_FLIGHT_GET_MAX_JOIN_AGE_MS = 10_000;

type Waiter = {
  signal: AbortSignal | undefined;
  resolve: (response: Response) => void;
  reject: (reason: unknown) => void;
  cleanup: () => void;
};

type InFlightGetEntry = {
  /** Pathname + search (or raw URL) for prefix-based invalidation. */
  path: string;
  startedAt: number;
  /** Whether the document was actively presented when this request started. */
  startedWhileActive: boolean;
  waiters: Set<Waiter>;
  controller: AbortController | null;
  settled: boolean;
};

const inFlightGets = new Map<string, InFlightGetEntry>();

const abortReasonOf = (signal: AbortSignal): unknown =>
  signal.reason ?? new DOMException('request aborted', 'AbortError');

const isDocumentActiveNow = (): boolean => {
  if (typeof document === 'undefined') return true;
  if (document.visibilityState === 'hidden') return false;
  if (typeof document.hasFocus === 'function' && !document.hasFocus()) return false;
  return true;
};

const pathForInvalidation = (raw: string): string => {
  const base = typeof window !== 'undefined' ? window.location?.href : undefined;
  if (base) {
    try {
      const parsed = new URL(raw, base);
      return `${parsed.pathname}${parsed.search}`;
    } catch {
      // Fall through to raw string.
    }
  }
  return raw;
};

export function normalizeInFlightGetUrl(input: string | URL): string {
  const raw = String(input);
  const base = typeof window !== 'undefined' ? window.location?.href : undefined;
  if (base) {
    try {
      return new URL(raw, base).href;
    } catch {
      // Fall through to raw string when base or input is not a valid URL.
    }
  }
  return raw;
}

export function buildInFlightGetKey(
  input: string | URL,
  init: RequestInit,
  headers: Headers,
): string {
  const url = normalizeInFlightGetUrl(input);
  const credentials = init.credentials ?? 'same-origin';
  const mode = init.mode ?? '';
  const cache = init.cache ?? 'default';
  const redirect = init.redirect ?? 'follow';
  const referrerPolicy = init.referrerPolicy ?? '';
  const integrity = init.integrity ?? '';
  const headerEntries: Array<[string, string]> = [];
  headers.forEach((value, name) => {
    headerEntries.push([name, value]);
  });
  headerEntries.sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0));
  return JSON.stringify([
    'GET',
    url,
    credentials,
    mode,
    cache,
    redirect,
    referrerPolicy,
    integrity,
    headerEntries,
  ]);
}

/** When the request went out that a GET of this path would join now; null when it would send its own. */
export function inFlightGetSince(path: string): number | null {
  const now = Date.now();
  const since = [...inFlightGets.values()]
    .filter((entry) => entry.path === path && now - entry.startedAt < IN_FLIGHT_GET_MAX_JOIN_AGE_MS)
    .map((entry) => entry.startedAt);
  return since.length ? Math.min(...since) : null;
}

/**
 * Evict matching in-flight GET entries so subsequent callers start a fresh
 * request instead of joining one launched before a mutation, SSE invalidation,
 * or connectivity gap. Existing waiters on evicted entries still settle cleanly.
 */
export function invalidateInFlightGets(
  predicate?: (path: string, startedAt: number, startedWhileActive: boolean) => boolean,
): void {
  if (!predicate) {
    inFlightGets.clear();
    return;
  }
  for (const [key, entry] of inFlightGets) {
    if (predicate(entry.path, entry.startedAt, entry.startedWhileActive)) {
      inFlightGets.delete(key);
    }
  }
}

/**
 * Wrap a `Response` body so aborting `signal` after headers have arrived
 * immediately errors this caller's body read (`json()`/`text()`/reader) with
 * `signal`'s abort reason, without cancelling sibling clones.
 */
function wrapAbortableResponse(
  response: Response,
  signal: AbortSignal,
  onBodyAborted: (reason: unknown) => void,
): Response {
  const sourceBody = response.body;
  if (
    !sourceBody
    || sourceBody.locked
    || response.bodyUsed
    || typeof ReadableStream === 'undefined'
    || response.status === 204
    || response.status === 205
    || response.status === 304
  ) {
    return response;
  }

  let finished = false;
  let reader: ReadableStreamDefaultReader<Uint8Array> | null = null;
  let streamController: ReadableStreamDefaultController<Uint8Array> | null = null;

  const detach = () => {
    if (finished) return false;
    finished = true;
    signal.removeEventListener('abort', onAbort);
    return true;
  };

  const onAbort = () => {
    if (!detach()) return;
    const reason = abortReasonOf(signal);
    const activeReader = reader;
    const activeController = streamController;
    if (activeController) {
      try {
        activeController.error(reason);
      } catch {
        // Controller already closed or errored.
      }
    }
    if (activeReader) {
      void activeReader.cancel(reason).catch(() => undefined);
    } else {
      void sourceBody.cancel(reason).catch(() => undefined);
    }
    onBodyAborted(reason);
  };

  const wrappedBody = new ReadableStream<Uint8Array>({
    start(controller) {
      streamController = controller;
      if (signal.aborted) {
        onAbort();
        return;
      }
      signal.addEventListener('abort', onAbort, { once: true });
      reader = sourceBody.getReader();
    },
    async pull(controller) {
      if (finished || !reader) return;
      try {
        const chunk = await reader.read();
        if (finished) return;
        if (chunk.done) {
          detach();
          controller.close();
          return;
        }
        controller.enqueue(chunk.value);
      } catch (error) {
        if (finished) return;
        detach();
        controller.error(error);
      }
    },
    cancel(reason) {
      const activeReader = reader;
      detach();
      return activeReader
        ? activeReader.cancel(reason).catch(() => undefined)
        : sourceBody.cancel(reason).catch(() => undefined);
    },
  });

  const wrapped = new Response(wrappedBody, {
    status: response.status,
    statusText: response.statusText,
    headers: response.headers,
  });
  for (const name of ['url', 'redirected', 'type'] as const) {
    Object.defineProperty(wrapped, name, { value: response[name] });
  }
  return wrapped;
}

export function runSingleFlightGet(
  key: string,
  input: string | URL,
  callerSignal: AbortSignal | undefined,
  execute: (signal: AbortSignal | undefined) => Promise<Response>,
): Promise<Response> {
  if (callerSignal?.aborted) {
    return Promise.reject(abortReasonOf(callerSignal));
  }

  const now = Date.now();
  let entry = inFlightGets.get(key);
  if (entry && (now < entry.startedAt || now - entry.startedAt >= IN_FLIGHT_GET_MAX_JOIN_AGE_MS)) {
    entry = undefined;
  }

  let isOwner = false;
  if (!entry) {
    isOwner = true;
    entry = {
      path: pathForInvalidation(String(input)),
      startedAt: now,
      startedWhileActive: isDocumentActiveNow(),
      waiters: new Set(),
      // Only attach a shared AbortController when the initiating caller passed
      // a signal; if the initiator has no signal it can never abort, so the
      // underlying fetch will always run to completion for it.
      controller: callerSignal ? new AbortController() : null,
      settled: false,
    };
    inFlightGets.set(key, entry);
  }

  const activeEntry = entry;
  const waiterPromise = new Promise<Response>((resolve, reject) => {
    const waiter: Waiter = {
      signal: callerSignal,
      resolve,
      reject,
      cleanup: () => undefined,
    };
    if (callerSignal) {
      const onAbort = () => {
        if (!activeEntry.waiters.delete(waiter)) return;
        const reason = abortReasonOf(callerSignal);
        if (activeEntry.waiters.size === 0 && !activeEntry.settled) {
          activeEntry.settled = true;
          if (inFlightGets.get(key) === activeEntry) inFlightGets.delete(key);
          activeEntry.controller?.abort(reason);
        }
        reject(reason);
      };
      callerSignal.addEventListener('abort', onAbort, { once: true });
      waiter.cleanup = () => callerSignal.removeEventListener('abort', onAbort);
    }
    activeEntry.waiters.add(waiter);
  });

  if (isOwner) {
    void execute(activeEntry.controller?.signal).then(
      (response) => {
        if (inFlightGets.get(key) === activeEntry) inFlightGets.delete(key);
        if (activeEntry.settled) return;
        activeEntry.settled = true;
        const activeWaiters = Array.from(activeEntry.waiters);
        activeEntry.waiters.clear();
        // Clone synchronously for every extra waiter before any waiter's stream
        // wrapper or consumer can lock `response.body`.
        const canClone =
          typeof response.clone === 'function'
          && !response.bodyUsed
          && !response.body?.locked;
        const copies = activeWaiters.map((_, i) => (
          i < activeWaiters.length - 1 && canClone
            ? response.clone()
            : response
        ));
        let remainingBodyConsumers = activeWaiters.length;
        for (let i = 0; i < activeWaiters.length; i += 1) {
          const waiter = activeWaiters[i];
          waiter.cleanup();
          const copy = copies[i];
          const delivered = waiter.signal
            ? wrapAbortableResponse(copy, waiter.signal, (reason) => {
                remainingBodyConsumers -= 1;
                if (remainingBodyConsumers === 0) {
                  activeEntry.controller?.abort(reason);
                }
              })
            : copy;
          waiter.resolve(delivered);
        }
      },
      (error) => {
        if (inFlightGets.get(key) === activeEntry) inFlightGets.delete(key);
        if (activeEntry.settled) return;
        activeEntry.settled = true;
        const activeWaiters = Array.from(activeEntry.waiters);
        activeEntry.waiters.clear();
        for (const waiter of activeWaiters) {
          waiter.cleanup();
          waiter.reject(error);
        }
      },
    );
  }

  return waiterPromise;
}
