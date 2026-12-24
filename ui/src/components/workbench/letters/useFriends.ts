// Data hook for the friends pages (加好友, 好友申请, friend row and card).
// Strictly gated on `/api/session`'s `letters: true` flag and owner role: when
// absent or false, makes zero requests and opens zero event subscriptions.
// Code-only layer: returns refusal codes, never user-facing sentences.
import { useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react';

import { ApiContext } from '@/context/apiContextInstance';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { useRouteSurfaceActive } from '@/lib/routeSurfaceActivity';
import { useLatestRef } from '@/lib/useLatestRef';

import {
  defaultFriendsClient,
  FriendsApiError,
  type FriendProposalAnswer,
  type FriendRequestAnswer,
  type FriendsAnswerOutcome,
  type FriendsRefusal,
  type FriendsSnapshot,
  type LetterFriend,
  type LetterFriendProposal,
  type LetterIncomingRequest,
  type LetterSentRequest,
} from './friendsApi';
import {
  createLettersGatheredRefresh,
  isDocumentHidden,
  isTransientUnavailable,
  type LettersGatheredRefresh,
  type LettersUnavailableReason,
} from './lettersRefresh';

export type FriendsActionResult<T = void> =
  | (T extends void ? { ok: true } : { ok: true; data: T })
  | { ok: false; refusal: FriendsRefusal };

export interface UseFriendsState {
  /** True only when `/api/session` reported `letters: true` for the owner and GET has not returned 403. */
  enabled: boolean;
  /** True when the server can serve friends (`available !== false`). */
  available: boolean;
  /** Non-null when `available` is false (`not_paired` | `pair_again` | `not_offered`). */
  reason: Exclude<LettersUnavailableReason, 'later'> | null;
  /** True when the Avibe cannot currently check the public key ledger. */
  cannotCheck: boolean;
  friends: LetterFriend[];
  requests: LetterIncomingRequest[];
  proposals: LetterFriendProposal[];
  sent: LetterSentRequest[];
  /** True once at least one non-transient snapshot has answered. */
  loaded: boolean;
  /** True while the first read is in flight and no snapshot is loaded yet. */
  loading: boolean;
  /** True when the initial read failed (or answered `later`) and no snapshot is loaded yet. */
  loadError: boolean;
  /** True while `addFriend` is in flight. */
  adding: boolean;
  /** True while any action targeting `id` (`answer`, `withdraw`, `again`, `remove`) is in flight. */
  isPending: (id: string) => boolean;
  refresh: () => Promise<void>;
  addFriend: (input: {
    address: string;
    note?: string;
    confirmed?: boolean;
  }) => Promise<FriendsActionResult<LetterSentRequest>>;
  answerRequest: (input: {
    id: string;
    answer: FriendRequestAnswer;
  }) => Promise<FriendsActionResult<FriendsAnswerOutcome>>;
  answerProposal: (input: {
    id: string;
    answer: FriendProposalAnswer;
    confirmed?: boolean;
  }) => Promise<FriendsActionResult<FriendsAnswerOutcome>>;
  withdrawSent: (id: string) => Promise<FriendsActionResult<void>>;
  againSent: (input: {
    id: string;
    confirmed?: boolean;
  }) => Promise<FriendsActionResult<LetterSentRequest>>;
  removeFriend: (id: string) => Promise<FriendsActionResult<void>>;
}

interface ReadTicket {
  controller: AbortController;
  gen: number;
  lifecycle: number;
}

const EMPTY_FRIENDS: LetterFriend[] = [];
const EMPTY_REQUESTS: LetterIncomingRequest[] = [];
const EMPTY_PROPOSALS: LetterFriendProposal[] = [];
const EMPTY_SENT: LetterSentRequest[] = [];
const EMPTY_PENDING_KEYS: ReadonlySet<string> = new Set();

const EMPTY_SNAPSHOT: FriendsSnapshot = {
  available: true,
  cannot_check: false,
  friends: EMPTY_FRIENDS,
  requests: EMPTY_REQUESTS,
  proposals: EMPTY_PROPOSALS,
  sent: EMPTY_SENT,
};

function shouldRefetchAfterRefusal(refusal: FriendsRefusal): boolean {
  return (
    refusal.error === 'changed'
    || refusal.error === 'already_friend'
    || refusal.error === 'already_asked'
    || refusal.error === 'no_own_mailbox'
    || refusal.error === 'not_paired'
    || refusal.error === 'pair_again'
    || refusal.error === 'not_offered'
    || refusal.error === 'forbidden'
    || refusal.error === 'unknown'
  );
}

function upsertById<T extends { id: string }>(list: T[], entry: T): T[] {
  const index = list.findIndex((item) => item.id === entry.id);
  if (index === -1) return [entry, ...list];
  return list.map((item, i) => (i === index ? entry : item));
}

function removeById<T extends { id: string }>(list: T[], id: string): T[] {
  return list.filter((item) => item.id !== id);
}

export function useFriends(): UseFriendsState {
  const api = useContext(ApiContext);
  const { letters, capabilities } = useInstanceAuthorization();
  const routeSurfaceActive = useRouteSurfaceActive();
  const lettersEnabled = letters === true && capabilities.is_instance_owner === true;

  const [rawSnapshot, setRawSnapshot] = useState<FriendsSnapshot | null>(null);
  const [rawLoadError, setRawLoadError] = useState(false);
  const [rawForbidden, setRawForbidden] = useState(false);
  const [pendingKeys, setPendingKeys] = useState<ReadonlySet<string>>(() => new Set());

  const snapshotRef = useRef<FriendsSnapshot | null>(null);
  const lettersEnabledRef = useLatestRef(lettersEnabled);
  const routeSurfaceActiveRef = useLatestRef(routeSurfaceActive);
  const lifecycleRef = useRef(0);
  const generationRef = useRef(0);
  const abortRef = useRef<AbortController | null>(null);
  const gatherRef = useRef<LettersGatheredRefresh | null>(null);
  const inFlightRef = useRef<Map<string, Promise<unknown>>>(new Map());
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      abortRef.current?.abort();
      abortRef.current = null;
      inFlightRef.current.clear();
    };
  }, []);

  const snapshot = lettersEnabled ? rawSnapshot : null;
  const loadError = lettersEnabled ? rawLoadError : false;
  const forbidden = lettersEnabled ? rawForbidden : false;
  const loading = lettersEnabled && snapshot === null && !loadError && !forbidden;
  const activePendingKeys = lettersEnabled ? pendingKeys : EMPTY_PENDING_KEYS;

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
    (ticket: ReadTicket, next: FriendsSnapshot) => {
      if (!isTicketCurrent(ticket)) return;
      if (isTransientUnavailable(next.available, next.reason)) {
        // `reason: "later"` keeps whatever is already loaded; only marks error before first load.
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
      .getFriends(ticket.controller.signal)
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

  // Gathered refresh scheduler: at most 1 read / 5 s, trailing event never lost,
  // zero reads while hidden, one read when returning to visible.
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

  // Initial load, flag-off abort/reset, and overlay-route return read.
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
    void defaultFriendsClient
      .getFriends(ticket.controller.signal)
      .then(
        (next) => handleGetSuccess(ticket, next),
        (err) => handleGetError(ticket, err),
      );
  }, [handleGetError, handleGetSuccess, lettersEnabled, prepareRead, routeSurfaceActive]);

  // Live SSE (`mail.friends.updated`) + reconnect catch-up (`onConnected`) + visibility return.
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

  const setPendingFlag = useCallback((key: string, pending: boolean) => {
    if (!mountedRef.current) return;
    setPendingKeys((prev) => {
      const has = prev.has(key);
      if (pending === has) return prev;
      const next = new Set(prev);
      if (pending) next.add(key);
      else next.delete(key);
      return next;
    });
  }, []);

  // Single-flight action runner: at most one POST per action key at a time;
  // double taps while in flight reuse the running request instead of firing twice.
  const runAction = useCallback(
    <T,>(
      actionKey: string,
      task: () => Promise<T>,
      apply: (prev: FriendsSnapshot, value: T) => FriendsSnapshot,
    ): Promise<FriendsActionResult<T>> => {
      if (!lettersEnabledRef.current) {
        return Promise.resolve({ ok: false, refusal: { error: 'later' } });
      }
      const existing = inFlightRef.current.get(actionKey) as
        | Promise<FriendsActionResult<T>>
        | undefined;
      if (existing) return existing;

      const startLifecycle = lifecycleRef.current;
      setPendingFlag(actionKey, true);

      let inFlightPromise: Promise<FriendsActionResult<T>> | null = null;
      const promise = (async (): Promise<FriendsActionResult<T>> => {
        try {
          const value = await task();
          if (
            mountedRef.current
            && lettersEnabledRef.current
            && startLifecycle === lifecycleRef.current
          ) {
            generationRef.current += 1;
            abortRef.current?.abort();
            abortRef.current = null;
            setRawSnapshot((prev) => apply(prev ?? EMPTY_SNAPSHOT, value));
            setRawLoadError(false);
            void refresh();
          }
          return (
            value === undefined
              ? { ok: true }
              : { ok: true, data: value }
          ) as FriendsActionResult<T>;
        } catch (err) {
          const refusal: FriendsRefusal =
            err instanceof FriendsApiError ? err.refusal : { error: 'later' };
          if (
            mountedRef.current
            && lettersEnabledRef.current
            && startLifecycle === lifecycleRef.current
            && shouldRefetchAfterRefusal(refusal)
          ) {
            void refresh();
          }
          return { ok: false, refusal };
        } finally {
          if (inFlightRef.current.get(actionKey) === inFlightPromise) {
            inFlightRef.current.delete(actionKey);
          }
          setPendingFlag(actionKey, false);
        }
      })();

      inFlightPromise = promise;
      inFlightRef.current.set(actionKey, promise);
      return promise;
    },
    [lettersEnabledRef, refresh, setPendingFlag],
  );

  const addFriend = useCallback(
    (input: { address: string; note?: string; confirmed?: boolean }) =>
      runAction(
        'add',
        () => defaultFriendsClient.addFriend(input),
        (prev, entry) => ({
          ...prev,
          available: true,
          sent: upsertById(prev.sent, entry),
        }),
      ),
    [runAction],
  );

  const answerRequest = useCallback(
    (input: { id: string; answer: FriendRequestAnswer }) =>
      runAction(
        `answer:${input.id}`,
        () => defaultFriendsClient.answerRequest(input),
        (prev, outcome) => ({
          ...prev,
          available: true,
          requests: removeById(prev.requests, input.id),
          friends: outcome.kind === 'friend' ? upsertById(prev.friends, outcome.entry) : prev.friends,
        }),
      ),
    [runAction],
  );

  const answerProposal = useCallback(
    (input: { id: string; answer: FriendProposalAnswer; confirmed?: boolean }) =>
      runAction(
        `answer:${input.id}`,
        () => defaultFriendsClient.answerProposal(input),
        (prev, outcome) => ({
          ...prev,
          available: true,
          proposals: removeById(prev.proposals, input.id),
          sent: outcome.kind === 'sent' ? upsertById(prev.sent, outcome.entry) : prev.sent,
        }),
      ),
    [runAction],
  );

  const withdrawSent = useCallback(
    (id: string) =>
      runAction(
        `sent:${id}`,
        () => defaultFriendsClient.withdrawSent(id),
        (prev) => ({
          ...prev,
          sent: removeById(prev.sent, id),
        }),
      ),
    [runAction],
  );

  const againSent = useCallback(
    (input: { id: string; confirmed?: boolean }) =>
      runAction(
        `sent:${input.id}`,
        () => defaultFriendsClient.againSent(input),
        (prev, entry) => ({
          ...prev,
          available: true,
          sent: upsertById(prev.sent, entry),
        }),
      ),
    [runAction],
  );

  const removeFriend = useCallback(
    (id: string) =>
      runAction(
        `friend:${id}`,
        () => defaultFriendsClient.removeFriend(id),
        (prev) => ({
          ...prev,
          friends: removeById(prev.friends, id),
        }),
      ),
    [runAction],
  );

  const isPending = useCallback(
    (id: string): boolean =>
      activePendingKeys.has(`answer:${id}`)
      || activePendingKeys.has(`sent:${id}`)
      || activePendingKeys.has(`friend:${id}`),
    [activePendingKeys],
  );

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
    cannotCheck: enabled && snapshot?.available === true && snapshot.cannot_check,
    friends: enabled && snapshot?.available === true ? snapshot.friends : EMPTY_FRIENDS,
    requests: enabled && snapshot?.available === true ? snapshot.requests : EMPTY_REQUESTS,
    proposals: enabled && snapshot?.available === true ? snapshot.proposals : EMPTY_PROPOSALS,
    sent: enabled && snapshot?.available === true ? snapshot.sent : EMPTY_SENT,
    loaded: enabled && snapshot !== null,
    loading,
    loadError,
    adding: enabled && activePendingKeys.has('add'),
    isPending,
    refresh,
    addFriend,
    answerRequest,
    answerProposal,
    withdrawSent,
    againSent,
    removeFriend,
  };
}
