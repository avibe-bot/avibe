// Shared resource hook for every letters read/write surface (partner mailboxes,
// friends list, and waiting-requests count): `letters` + owner gate, stale-read
// tickets, lifecycle aborts, 5s gathered SSE/reconnect/visibility reads, keeping
// the last good snapshot across failures/`later`, and single-flight actions.
import { useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react';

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

export interface UseLettersResourceOptions<
  TSnapshot extends LettersAvailabilityShape,
  TRefusal extends { error: string },
> {
  read: (signal?: AbortSignal) => Promise<TSnapshot>;
  event: 'mailboxes' | 'friends';
  empty: TSnapshot;
  shouldRefetchOnRefusal?: (refusal: TRefusal) => boolean;
}

interface ReadTicket {
  controller: AbortController;
  gen: number;
  lifecycle: number;
}

const EMPTY_PENDING_KEYS: ReadonlySet<string> = new Set();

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
>({ read, event, empty, shouldRefetchOnRefusal }: UseLettersResourceOptions<TSnapshot, TRefusal>) {
  const api = useContext(ApiContext);
  const { letters, capabilities } = useInstanceAuthorization();
  const routeSurfaceActive = useRouteSurfaceActive();
  const lettersEnabled = letters === true && capabilities.is_instance_owner === true;

  const [rawSnapshot, setRawSnapshot] = useState<TSnapshot | null>(null);
  const [rawLoadError, setRawLoadError] = useState(false);
  const [rawForbidden, setRawForbidden] = useState(false);
  const [pendingKeys, setPendingKeys] = useState<ReadonlySet<string>>(EMPTY_PENDING_KEYS);

  const readRef = useLatestRef(read);
  const emptyRef = useLatestRef(empty);
  const shouldRefetchRef = useLatestRef(shouldRefetchOnRefusal);
  const lettersEnabledRef = useLatestRef(lettersEnabled);
  const routeSurfaceActiveRef = useLatestRef(routeSurfaceActive);
  const mountedRef = useMountedRef();
  const snapshotRef = useRef<TSnapshot | null>(null);
  const lifecycleRef = useRef(0);
  const generationRef = useRef(0);
  const abortRef = useRef<AbortController | null>(null);
  const gatherRef = useRef<LettersGatheredRefresh | null>(null);
  const inFlightRef = useRef<Map<string, Promise<unknown>>>(new Map());

  useEffect(() => () => {
    abortRef.current?.abort();
    abortRef.current = null;
    inFlightRef.current.clear();
  }, []);

  const snapshot = lettersEnabled ? rawSnapshot : null;
  const loadError = lettersEnabled ? rawLoadError : false;
  const forbidden = lettersEnabled ? rawForbidden : false;
  const loading = lettersEnabled && snapshot === null && !loadError && !forbidden;
  const activePendingKeys = lettersEnabled ? pendingKeys : EMPTY_PENDING_KEYS;

  useEffect(() => {
    snapshotRef.current = snapshot;
  }, [snapshot]);

  const isCurrent = useCallback(
    (lifecycle: number, gen?: number): boolean =>
      mountedRef.current
      && lettersEnabledRef.current
      && lifecycle === lifecycleRef.current
      && (gen === undefined || gen === generationRef.current),
    [lettersEnabledRef, mountedRef],
  );

  const prepareRead = useCallback((): ReadTicket | null => {
    if (!lettersEnabledRef.current || isDocumentHidden() || !routeSurfaceActiveRef.current) return null;
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    return { controller, gen: ++generationRef.current, lifecycle: lifecycleRef.current };
  }, [lettersEnabledRef, routeSurfaceActiveRef]);

  const handleSuccess = useCallback(
    (ticket: ReadTicket, next: TSnapshot) => {
      if (!isCurrent(ticket.lifecycle, ticket.gen)) return;
      if (isTransientUnavailable(next.available, next.reason)) {
        if (snapshotRef.current === null) setRawLoadError(true);
        return;
      }
      setRawSnapshot(next);
      setRawLoadError(false);
      setRawForbidden(false);
    },
    [isCurrent],
  );

  const handleError = useCallback(
    (ticket: ReadTicket, err: unknown) => {
      if (!isCurrent(ticket.lifecycle, ticket.gen)) return;
      if (err instanceof DOMException && err.name === 'AbortError') return;
      if (err instanceof LettersApiError && err.refusal.error === 'forbidden') {
        setRawForbidden(true);
        setRawSnapshot(null);
        setRawLoadError(false);
        return;
      }
      if (snapshotRef.current === null) setRawLoadError(true);
    },
    [isCurrent],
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
    if (isDocumentHidden() || !routeSurfaceActiveRef.current) {
      gatherRef.current?.request();
      return Promise.resolve();
    }
    gatherRef.current?.noteDirectRun();
    return runRead();
  }, [lettersEnabledRef, routeSurfaceActiveRef, runRead]);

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
      abortRef.current?.abort();
      abortRef.current = null;
      inFlightRef.current.clear();
      return;
    }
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
  }, [handleError, handleSuccess, lettersEnabled, prepareRead, readRef, routeSurfaceActive]);

  useEffect(() => {
    if (!lettersEnabled) return;
    const onEvent = () => gatherRef.current?.request();
    const disconnect = api?.connectWorkbenchEvents({
      onConnected: onEvent,
      ...(event === 'mailboxes' ? { onMailboxesUpdated: onEvent } : { onFriendsUpdated: onEvent }),
    });
    const onVisibility = () => {
      if (!isDocumentHidden()) gatherRef.current?.onVisible(true);
    };
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      disconnect?.();
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [api, event, lettersEnabled]);

  const setPendingFlag = useCallback((key: string, pending: boolean) => {
    if (!mountedRef.current) return;
    setPendingKeys((prev) => {
      if (pending === prev.has(key)) return prev;
      const next = new Set(prev);
      if (pending) next.add(key);
      else next.delete(key);
      return next;
    });
  }, [mountedRef]);

  const act = useCallback(
    <TData,>(
      key: string,
      task: () => Promise<TData>,
      apply?: (prev: TSnapshot, value: TData) => TSnapshot,
    ): Promise<LettersActionResult<TData, TRefusal>> => {
      if (!lettersEnabledRef.current) {
        return Promise.resolve({ ok: false, refusal: { error: 'later' } as TRefusal });
      }
      const existing = inFlightRef.current.get(key) as Promise<LettersActionResult<TData, TRefusal>> | undefined;
      if (existing) return existing;

      const startLifecycle = lifecycleRef.current;
      setPendingFlag(key, true);
      let inFlightPromise: Promise<LettersActionResult<TData, TRefusal>> | null = null;

      const promise = (async (): Promise<LettersActionResult<TData, TRefusal>> => {
        try {
          const value = await task();
          if (isCurrent(startLifecycle)) {
            generationRef.current += 1;
            abortRef.current?.abort();
            abortRef.current = null;
            if (apply) setRawSnapshot((prev) => apply(prev ?? emptyRef.current, value));
            setRawLoadError(false);
            void refresh();
          }
          return (value === undefined ? { ok: true } : { ok: true, data: value }) as LettersActionResult<TData, TRefusal>;
        } catch (err) {
          const refusal: TRefusal =
            err instanceof LettersApiError ? (err.refusal as TRefusal) : ({ error: 'later' } as TRefusal);
          if (isCurrent(startLifecycle) && shouldRefetchRef.current?.(refusal)) void refresh();
          return { ok: false, refusal };
        } finally {
          if (inFlightRef.current.get(key) === inFlightPromise) inFlightRef.current.delete(key);
          setPendingFlag(key, false);
        }
      })();

      inFlightPromise = promise;
      inFlightRef.current.set(key, promise);
      return promise;
    },
    [emptyRef, isCurrent, lettersEnabledRef, refresh, setPendingFlag, shouldRefetchRef],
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
    loaded: enabled && snapshot !== null,
    loading,
    loadError,
    pendingKeys: activePendingKeys,
    refresh,
    act,
  };
}
