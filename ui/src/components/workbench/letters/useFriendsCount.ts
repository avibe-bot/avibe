// Lightweight hook for `GET /api/mail/friends/count` -> `{ waiting: N }`,
// so the row 「好友申请 · N」 in 通讯录 can stand without fetching the full friends read.
// Strictly gated on `/api/session`'s `letters: true` flag and owner role: when
// absent or false, makes zero requests and opens zero event subscriptions.
import { useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react';

import { ApiContext } from '@/context/apiContextInstance';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { useRouteSurfaceActive } from '@/lib/routeSurfaceActivity';
import { useLatestRef } from '@/lib/useLatestRef';

import {
  defaultFriendsClient,
  FriendsApiError,
  type FriendsCountSnapshot,
} from './friendsApi';
import {
  createLettersGatheredRefresh,
  isDocumentHidden,
  isTransientUnavailable,
  type LettersGatheredRefresh,
  type LettersUnavailableReason,
} from './lettersRefresh';

export interface UseFriendsCountState {
  /** True only when `/api/session` reported `letters: true` for the owner and GET has not returned 403. */
  enabled: boolean;
  /** True when the server can serve friends (`available !== false`). */
  available: boolean;
  /** Non-null when `available` is false (`not_paired` | `pair_again` | `not_offered`). */
  reason: Exclude<LettersUnavailableReason, 'later'> | null;
  /** Number of waiting incoming requests plus waiting Bot proposals (0 while unavailable/unloaded). */
  waiting: number;
  /** True once at least one non-transient count read has answered. */
  loaded: boolean;
  /** True while the first count read is in flight and nothing has loaded yet. */
  loading: boolean;
  /** True when the initial read failed (or answered `later`) and nothing has loaded yet. */
  loadError: boolean;
  refresh: () => Promise<void>;
}

interface ReadTicket {
  controller: AbortController;
  gen: number;
  lifecycle: number;
}

export function useFriendsCount(): UseFriendsCountState {
  const api = useContext(ApiContext);
  const { letters, capabilities } = useInstanceAuthorization();
  const routeSurfaceActive = useRouteSurfaceActive();
  const lettersEnabled = letters === true && capabilities.is_instance_owner === true;

  const [rawSnapshot, setRawSnapshot] = useState<FriendsCountSnapshot | null>(null);
  const [rawLoadError, setRawLoadError] = useState(false);
  const [rawForbidden, setRawForbidden] = useState(false);

  const snapshotRef = useRef<FriendsCountSnapshot | null>(null);
  const lettersEnabledRef = useLatestRef(lettersEnabled);
  const routeSurfaceActiveRef = useLatestRef(routeSurfaceActive);
  const lifecycleRef = useRef(0);
  const generationRef = useRef(0);
  const abortRef = useRef<AbortController | null>(null);
  const gatherRef = useRef<LettersGatheredRefresh | null>(null);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      abortRef.current?.abort();
      abortRef.current = null;
    };
  }, []);

  const snapshot = lettersEnabled ? rawSnapshot : null;
  const loadError = lettersEnabled ? rawLoadError : false;
  const forbidden = lettersEnabled ? rawForbidden : false;
  const loading = lettersEnabled && snapshot === null && !loadError && !forbidden;

  useEffect(() => {
    snapshotRef.current = snapshot;
  }, [snapshot]);

  const isTicketCurrent = useCallback(
    (ticket: ReadTicket): boolean =>
      mountedRef.current
      && lettersEnabledRef.current
      && ticket.lifecycle === lifecycleRef.current
      && ticket.gen === generationRef.current,
    [lettersEnabledRef],
  );

  const prepareRead = useCallback((): ReadTicket | null => {
    if (!lettersEnabledRef.current) return null;
    if (isDocumentHidden() || !routeSurfaceActiveRef.current) {
      return null;
    }
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    return {
      controller,
      gen: ++generationRef.current,
      lifecycle: lifecycleRef.current,
    };
  }, [lettersEnabledRef, routeSurfaceActiveRef]);

  const handleGetSuccess = useCallback(
    (ticket: ReadTicket, next: FriendsCountSnapshot) => {
      if (!isTicketCurrent(ticket)) return;
      if (isTransientUnavailable(next.available, next.reason)) {
        // Keep last known `waiting` count on `reason: "later"` blips.
        if (snapshotRef.current === null) {
          setRawLoadError(true);
        }
        return;
      }
      setRawSnapshot(next);
      setRawLoadError(false);
      setRawForbidden(false);
    },
    [isTicketCurrent],
  );

  const handleGetError = useCallback(
    (ticket: ReadTicket, err: unknown) => {
      if (!isTicketCurrent(ticket)) return;
      if (err instanceof DOMException && err.name === 'AbortError') return;
      if (err instanceof FriendsApiError && err.refusal.error === 'forbidden') {
        setRawForbidden(true);
        setRawSnapshot(null);
        setRawLoadError(false);
        return;
      }
      if (snapshotRef.current === null) {
        setRawLoadError(true);
      }
    },
    [isTicketCurrent],
  );

  const runRead = useCallback((): Promise<void> => {
    const ticket = prepareRead();
    if (!ticket) return Promise.resolve();
    return defaultFriendsClient
      .getCount(ticket.controller.signal)
      .then(
        (next) => handleGetSuccess(ticket, next),
        (err) => handleGetError(ticket, err),
      );
  }, [handleGetError, handleGetSuccess, prepareRead]);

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
    const gather = createLettersGatheredRefresh(
      () => {
        void runRead();
      },
      {
        isHidden: () => isDocumentHidden() || !routeSurfaceActiveRef.current,
      },
    );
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
      return;
    }
    if (!routeSurfaceActive || isDocumentHidden()) {
      gatherRef.current?.request();
      return;
    }
    gatherRef.current?.noteDirectRun();
    const ticket = prepareRead();
    if (!ticket) return;
    void defaultFriendsClient
      .getCount(ticket.controller.signal)
      .then(
        (next) => handleGetSuccess(ticket, next),
        (err) => handleGetError(ticket, err),
      );
  }, [handleGetError, handleGetSuccess, lettersEnabled, prepareRead, routeSurfaceActive]);

  useEffect(() => {
    if (!lettersEnabled) return;

    const disconnect = api
      ? api.connectWorkbenchEvents({
          onConnected: () => {
            gatherRef.current?.request();
          },
          onFriendsUpdated: () => {
            gatherRef.current?.request();
          },
        })
      : undefined;

    const onVisibilityChange = () => {
      if (!isDocumentHidden()) {
        gatherRef.current?.onVisible(true);
      }
    };
    document.addEventListener('visibilitychange', onVisibilityChange);

    return () => {
      disconnect?.();
      document.removeEventListener('visibilitychange', onVisibilityChange);
    };
  }, [api, lettersEnabled]);

  const unavailableReason = useMemo<Exclude<LettersUnavailableReason, 'later'> | null>(() => {
    if (!snapshot || snapshot.available) return null;
    if (
      snapshot.reason === 'not_paired'
      || snapshot.reason === 'pair_again'
      || snapshot.reason === 'not_offered'
    ) {
      return snapshot.reason;
    }
    return null;
  }, [snapshot]);

  const enabled = lettersEnabled && !forbidden;

  return {
    enabled,
    available: enabled && (snapshot?.available ?? true),
    reason: enabled ? unavailableReason : null,
    waiting: enabled && snapshot?.available === true ? snapshot.waiting : 0,
    loaded: enabled && snapshot !== null,
    loading,
    loadError,
    refresh,
  };
}
