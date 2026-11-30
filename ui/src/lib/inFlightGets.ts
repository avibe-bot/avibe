/**
 * Single-flight in-flight GET de-duplication for `apiFetch`.
 *
 * Only idempotent GET requests join an already-in-flight entry with the same
 * canonical URL, credentials, request options, and normalized headers. Entries
 * are removed as soon as the underlying fetch settles (no post-response cache),
 * when every waiter aborts, or when invalidated by a mutation, stream event,
 * or connectivity gap.
 */

type Waiter = {
  resolve: (response: Response) => void;
  reject: (reason: unknown) => void;
  cleanup: () => void;
};

type InFlightGetEntry = {
  /** Pathname + search (or raw URL) for prefix-based invalidation. */
  path: string;
  startedAt: number;
  waiters: Set<Waiter>;
  controller: AbortController | null;
  settled: boolean;
};

const inFlightGets = new Map<string, InFlightGetEntry>();

const abortReasonOf = (signal: AbortSignal): unknown =>
  signal.reason ?? new DOMException('request aborted', 'AbortError');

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

/**
 * Evict matching in-flight GET entries so subsequent callers start a fresh
 * request instead of joining one launched before a mutation, SSE invalidation,
 * or connectivity gap. Existing waiters on evicted entries still settle cleanly.
 */
export function invalidateInFlightGets(
  predicate?: (path: string, startedAt: number) => boolean,
): void {
  if (!predicate) {
    inFlightGets.clear();
    return;
  }
  for (const [key, entry] of inFlightGets) {
    if (predicate(entry.path, entry.startedAt)) {
      inFlightGets.delete(key);
    }
  }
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

  let entry = inFlightGets.get(key);
  let isOwner = false;
  if (!entry) {
    isOwner = true;
    entry = {
      path: pathForInvalidation(String(input)),
      startedAt: Date.now(),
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
        // Clone synchronously for every extra waiter before resolving any
        // promise, so no consumer can lock `response.body` before another
        // waiter clones it.
        for (let i = 0; i < activeWaiters.length; i += 1) {
          const waiter = activeWaiters[i];
          waiter.cleanup();
          const delivered =
            i < activeWaiters.length - 1 && typeof response.clone === 'function'
              ? response.clone()
              : response;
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
