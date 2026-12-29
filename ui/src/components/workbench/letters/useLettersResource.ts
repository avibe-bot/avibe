// Shared resource hook for every letters read/write surface (partner mailboxes,
// friends list, and waiting-requests count): `letters` + owner gate, stale-read
// tickets, lifecycle aborts, 5s gathered SSE/reconnect/visibility reads, bounded
// retry on failed/`later` reads, immediate cross-hook refresh after own actions,
// single-flight dedupe by action+payload, and optional per-mark serial queuing.
import { useCallback, useContext, useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';

import { ApiContext } from '@/context/apiContextInstance';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { useRouteSurfaceActive } from '@/lib/routeSurfaceActivity';
import { useLatestRef } from '@/lib/useLatestRef';

import { createLettersGatheredRefresh, isDocumentHidden, type LettersGatheredRefresh } from './lettersRefresh';
import { isTransientUnavailable, LettersApiError, type LettersUnavailableReason } from './lettersWire';

export interface LettersAvailabilityShape {
  available: boolean;
  reason?: LettersUnavailableReason;
}

export type LettersActionResult<TData, TRefusal extends { error: string }> =
  | (TData extends void ? { ok: true } : { ok: true; data: TData })
  | { ok: false; refusal: TRefusal };

export interface LettersActionSpec {
  /** Single-flight dedupe key identifying the exact action + payload. */
  dedupeKey: string;
  /** Entity/surface mark tracked in `pendingMarks` (and serialized when `serialize` is true). */
  mark: string;
  /** Run distinct actions sharing the same `mark` strictly in tap order (never side by side). */
  serialize?: boolean;
}

export interface UseLettersResourceOptions<
  TSnapshot extends LettersAvailabilityShape,
  TRefusal extends { error: string },
> {
  read: (signal?: AbortSignal) => Promise<TSnapshot>;
  event: 'mailboxes' | 'friends';
  shouldRefetchOnRefusal?: (refusal: TRefusal) => boolean;
  /** Caller-side opt-out (e.g. skip fetching outside partner chats). Defaults to true. */
  enabled?: boolean;
}

interface ReadTicket {
  controller: AbortController;
  gen: number;
  lifecycle: number;
}

const MAX_FAILED_READ_RETRIES = 3;
const EMPTY_MARKS: ReadonlySet<string> = new Set();

interface PendingMarksStore {
  subscribe: (listener: () => void) => () => void;
  getSnapshot: () => ReadonlySet<string>;
  add: (mark: string) => void;
  remove: (mark: string) => void;
  clear: () => void;
}

function createPendingMarksStore(): PendingMarksStore {
  const counts = new Map<string, number>();
  const listeners = new Set<() => void>();
  let snapshot: ReadonlySet<string> = EMPTY_MARKS;
  const emit = () => {
    for (const listener of listeners) listener();
  };

  return {
    subscribe: (listener) => {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    getSnapshot: () => snapshot,
    add: (mark) => {
      const prev = counts.get(mark) ?? 0;
      counts.set(mark, prev + 1);
      if (prev === 0) {
        snapshot = new Set(counts.keys());
        emit();
      }
    },
    remove: (mark) => {
      const prev = counts.get(mark) ?? 0;
      if (prev <= 0) return;
      if (prev === 1) {
        counts.delete(mark);
        snapshot = counts.size === 0 ? EMPTY_MARKS : new Set(counts.keys());
        emit();
      } else {
        counts.set(mark, prev - 1);
      }
    },
    clear: () => {
      counts.clear();
      if (snapshot.size > 0) {
        snapshot = EMPTY_MARKS;
        emit();
      }
    },
  };
}

const mountedRefreshers: Record<'mailboxes' | 'friends', Set<() => Promise<void>>> = {
  mailboxes: new Set(),
  friends: new Set(),
};

function notifyMountedHooks(event: 'mailboxes' | 'friends'): void {
  for (const refreshFn of mountedRefreshers[event]) void refreshFn();
}

export function useMountedRef(): React.RefObject<boolean> {
  const ref = useRef(true);
  useEffect(() => {
    ref.current = true;
    return () => {
      ref.current = false;
    };
  }, []);
  return ref;
}

export function useLettersResource<
  TSnapshot extends LettersAvailabilityShape,
  TRefusal extends { error: string },
>({ read, event, shouldRefetchOnRefusal, enabled: callerEnabled = true }: UseLettersResourceOptions<TSnapshot, TRefusal>) {
  const api = useContext(ApiContext);
  const { letters, capabilities } = useInstanceAuthorization();
  const routeSurfaceActive = useRouteSurfaceActive();
  const lettersEnabled = callerEnabled && letters === true && capabilities.is_instance_owner === true;

  const [rawSnapshot, setRawSnapshot] = useState<TSnapshot | null>(null);
  const [rawSnapshotVersion, setRawSnapshotVersion] = useState(0);
  const [rawLoadError, setRawLoadError] = useState(false);
  const [rawRefreshError, setRawRefreshError] = useState(false);
  const [rawForbidden, setRawForbidden] = useState(false);
  const [pendingMarksStore] = useState(createPendingMarksStore);
  const pendingMarks = useSyncExternalStore(
    pendingMarksStore.subscribe,
    pendingMarksStore.getSnapshot,
    () => EMPTY_MARKS,
  );

  const readRef = useLatestRef(read);
  const shouldRefetchRef = useLatestRef(shouldRefetchOnRefusal);
  const lettersEnabledRef = useLatestRef(lettersEnabled);
  const routeSurfaceActiveRef = useLatestRef(routeSurfaceActive);
  const mountedRef = useMountedRef();
  const snapshotRef = useRef<TSnapshot | null>(null);
  const snapshotVersionRef = useRef(0);
  const freshReadRef = useRef<{ since: number } | null>(null);
  const lifecycleRef = useRef(0);
  const generationRef = useRef(0);
  const failedRetriesRef = useRef(0);
  const abortRef = useRef<AbortController | null>(null);
  const gatherRef = useRef<LettersGatheredRefresh | null>(null);
  const inFlightRef = useRef<Map<string, Promise<unknown>>>(new Map());
  const markQueuesRef = useRef<Map<string, Promise<unknown>>>(new Map());

  useEffect(() => () => {
    abortRef.current?.abort();
    abortRef.current = null;
    inFlightRef.current.clear();
    markQueuesRef.current.clear();
    pendingMarksStore.clear();
  }, [pendingMarksStore]);

  const snapshot = lettersEnabled ? rawSnapshot : null;
  const loadError = lettersEnabled ? rawLoadError : false;
  const refreshError = lettersEnabled ? rawRefreshError : false;
  const forbidden = lettersEnabled ? rawForbidden : false;
  const loading = lettersEnabled && snapshot === null && !loadError && !forbidden;
  const activePendingMarks = lettersEnabled ? pendingMarks : EMPTY_MARKS;

  useEffect(() => {
    snapshotRef.current = snapshot;
  }, [snapshot]);

  const isSameLifecycle = useCallback(
    (lifecycle: number): boolean =>
      lettersEnabledRef.current && lifecycle === lifecycleRef.current,
    [lettersEnabledRef],
  );

  const isCurrent = useCallback(
    (lifecycle: number, gen?: number): boolean =>
      mountedRef.current
      && isSameLifecycle(lifecycle)
      && (gen === undefined || gen === generationRef.current),
    [isSameLifecycle, mountedRef],
  );

  const prepareRead = useCallback((): ReadTicket | null => {
    if (!lettersEnabledRef.current || isDocumentHidden() || !routeSurfaceActiveRef.current) return null;
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    return { controller, gen: ++generationRef.current, lifecycle: lifecycleRef.current };
  }, [lettersEnabledRef, routeSurfaceActiveRef]);

  const scheduleFailedRetry = useCallback(() => {
    if (failedRetriesRef.current >= MAX_FAILED_READ_RETRIES) return;
    failedRetriesRef.current += 1;
    gatherRef.current?.request();
  }, []);

  const handleSuccess = useCallback(
    (ticket: ReadTicket, next: TSnapshot) => {
      if (!isCurrent(ticket.lifecycle, ticket.gen)) return;
      if (isTransientUnavailable(next.available, next.reason)) {
        if (snapshotRef.current === null) setRawLoadError(true);
        else setRawRefreshError(true);
        scheduleFailedRetry();
        return;
      }
      failedRetriesRef.current = 0;
      snapshotVersionRef.current += 1;
      setRawSnapshotVersion(snapshotVersionRef.current);
      setRawSnapshot(next);
      setRawLoadError(false);
      setRawRefreshError(false);
      setRawForbidden(false);
    },
    [isCurrent, scheduleFailedRetry],
  );

  const handleError = useCallback(
    (ticket: ReadTicket, err: unknown) => {
      if (!isCurrent(ticket.lifecycle, ticket.gen)) return;
      if (err instanceof DOMException && err.name === 'AbortError') return;
      if (err instanceof LettersApiError && err.refusal.error === 'forbidden') {
        failedRetriesRef.current = 0;
        setRawForbidden(true);
        setRawSnapshot(null);
        setRawLoadError(false);
        setRawRefreshError(false);
        return;
      }
      if (snapshotRef.current === null) setRawLoadError(true);
      else setRawRefreshError(true);
      scheduleFailedRetry();
    },
    [isCurrent, scheduleFailedRetry],
  );

  const runRead = useCallback((): Promise<void> => {
    const ticket = prepareRead();
    if (!ticket) return Promise.resolve();
    return readRef.current(ticket.controller.signal).then(
      (next) => handleSuccess(ticket, next),
      (err) => handleError(ticket, err),
    );
  }, [handleError, handleSuccess, prepareRead, readRef]);

  const refresh = useCallback((): Promise<void> => {
    if (!lettersEnabledRef.current) return Promise.resolve();
    failedRetriesRef.current = 0;
    if (isDocumentHidden() || !routeSurfaceActiveRef.current) {
      gatherRef.current?.request();
      return Promise.resolve();
    }
    gatherRef.current?.noteDirectRun();
    return runRead();
  }, [lettersEnabledRef, routeSurfaceActiveRef, runRead]);

  // Coalesced refresh for callers that appeared after `seenVersion`: one shared read
  // serves every waiting caller until an authoritative answer arrives or fails.
  const requestFreshAfter = useCallback((seenVersion: number): void => {
    if (!lettersEnabledRef.current) return;
    if (snapshotVersionRef.current > seenVersion) return;
    if (freshReadRef.current && freshReadRef.current.since >= seenVersion) return;
    const entry = { since: seenVersion };
    freshReadRef.current = entry;
    void refresh().finally(() => {
      if (freshReadRef.current === entry) freshReadRef.current = null;
    });
  }, [lettersEnabledRef, refresh]);

  // Register this hook's immediate `refresh` so own actions update sibling hooks at once.
  useEffect(() => {
    if (!lettersEnabled) return;
    const set = mountedRefreshers[event];
    set.add(refresh);
    return () => {
      set.delete(refresh);
    };
  }, [event, lettersEnabled, refresh]);

  useEffect(() => {
    if (!lettersEnabled) {
      gatherRef.current = null;
      return;
    }
    const gather = createLettersGatheredRefresh(() => void runRead(), {
      isHidden: () => isDocumentHidden() || !routeSurfaceActiveRef.current,
    });
    gatherRef.current = gather;
    return () => {
      gather.dispose();
      gatherRef.current = null;
    };
  }, [lettersEnabled, routeSurfaceActiveRef, runRead]);

  useEffect(() => {
    if (!lettersEnabled) {
      lifecycleRef.current += 1;
      generationRef.current += 1;
      failedRetriesRef.current = 0;
      snapshotVersionRef.current = 0;
      freshReadRef.current = null;
      abortRef.current?.abort();
      abortRef.current = null;
      inFlightRef.current.clear();
      markQueuesRef.current.clear();
      pendingMarksStore.clear();
      return;
    }
    failedRetriesRef.current = 0;
    if (!routeSurfaceActive || isDocumentHidden()) {
      gatherRef.current?.request();
      return;
    }
    gatherRef.current?.noteDirectRun();
    const ticket = prepareRead();
    if (!ticket) return;
    void readRef.current(ticket.controller.signal).then(
      (next) => handleSuccess(ticket, next),
      (err) => handleError(ticket, err),
    );
  }, [handleError, handleSuccess, lettersEnabled, pendingMarksStore, prepareRead, readRef, routeSurfaceActive]);

  useEffect(() => {
    if (!lettersEnabled) return;
    const onEvent = () => {
      failedRetriesRef.current = 0;
      gatherRef.current?.request();
    };
    const disconnect = api?.connectWorkbenchEvents({
      onConnected: onEvent,
      ...(event === 'mailboxes' ? { onMailboxesUpdated: onEvent } : { onFriendsUpdated: onEvent }),
    });
    const onVisibility = () => {
      if (!isDocumentHidden()) {
        failedRetriesRef.current = 0;
        gatherRef.current?.onVisible(true);
      }
    };
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      disconnect?.();
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [api, event, lettersEnabled]);

  const act = useCallback(
    <TData,>(
      spec: LettersActionSpec,
      task: () => Promise<TData>,
      apply?: (prev: TSnapshot, value: TData) => TSnapshot,
    ): Promise<LettersActionResult<TData, TRefusal>> => {
      if (!lettersEnabledRef.current) {
        return Promise.resolve({ ok: false, refusal: { error: 'later' } as TRefusal });
      }
      const existing = inFlightRef.current.get(spec.dedupeKey) as Promise<LettersActionResult<TData, TRefusal>> | undefined;
      if (existing) return existing;

      const startLifecycle = lifecycleRef.current;
      const predecessor = spec.serialize ? markQueuesRef.current.get(spec.mark) : undefined;
      pendingMarksStore.add(spec.mark);

      let inFlightPromise: Promise<LettersActionResult<TData, TRefusal>> | null = null;
      const promise = (async (): Promise<LettersActionResult<TData, TRefusal>> => {
        try {
          if (predecessor) {
            await predecessor.catch(() => undefined);
            // Stop a queued action only when the flag went off, not when the user left the page.
            if (!isSameLifecycle(startLifecycle)) {
              return { ok: false, refusal: { error: 'later' } as TRefusal };
            }
          }
          const value = await task();
          if (isSameLifecycle(startLifecycle)) {
            if (mountedRef.current) {
              generationRef.current += 1;
              abortRef.current?.abort();
              abortRef.current = null;
              // Without a loaded snapshot, do not apply into an invented empty list — only re-read.
              if (apply) {
                setRawSnapshot((prev) => (prev !== null ? apply(prev, value) : null));
              }
            }
            notifyMountedHooks(event);
          }
          return (value === undefined ? { ok: true } : { ok: true, data: value }) as LettersActionResult<TData, TRefusal>;
        } catch (err) {
          const isApiError = err instanceof LettersApiError;
          const isServerAnswer = isApiError && !err.noServerAnswer;
          const refusal: TRefusal =
            isApiError ? (err.refusal as TRefusal) : ({ error: 'later' } as TRefusal);
          // Re-read on refusal codes that stale local state, and on any failure without a server
          // refusal (timeout, network drop, 502 HTML, bare 503, broken 200).
          if (isSameLifecycle(startLifecycle) && (!isServerAnswer || shouldRefetchRef.current?.(refusal))) {
            notifyMountedHooks(event);
          }
          return { ok: false, refusal };
        } finally {
          if (startLifecycle === lifecycleRef.current) {
            if (inFlightRef.current.get(spec.dedupeKey) === inFlightPromise) {
              inFlightRef.current.delete(spec.dedupeKey);
            }
            if (spec.serialize && markQueuesRef.current.get(spec.mark) === inFlightPromise) {
              markQueuesRef.current.delete(spec.mark);
            }
            pendingMarksStore.remove(spec.mark);
          }
        }
      })();

      inFlightPromise = promise;
      inFlightRef.current.set(spec.dedupeKey, promise);
      if (spec.serialize) markQueuesRef.current.set(spec.mark, promise);
      return promise;
    },
    [event, isSameLifecycle, lettersEnabledRef, mountedRef, pendingMarksStore, shouldRefetchRef],
  );

  const reason = useMemo<Exclude<LettersUnavailableReason, 'later'> | null>(() => {
    if (!snapshot || snapshot.available) return null;
    return snapshot.reason === 'not_paired' || snapshot.reason === 'pair_again' || snapshot.reason === 'not_offered'
      ? snapshot.reason
      : null;
  }, [snapshot]);

  const enabled = lettersEnabled && !forbidden;
  return {
    enabled,
    available: enabled && (snapshot?.available ?? true),
    reason: enabled ? reason : null,
    snapshot: enabled ? snapshot : null,
    snapshotVersion: enabled ? rawSnapshotVersion : 0,
    loaded: enabled && snapshot !== null,
    loading,
    loadError,
    refreshError,
    pendingMarks: activePendingMarks,
    refresh,
    requestFreshAfter,
    act,
  };
}
