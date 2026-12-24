// Data hook for a partner's mailbox on its card.
// Strictly gated on `/api/session`'s `letters: true` flag: when absent or false,
// makes zero requests and opens zero event subscriptions.
// Re-reads `GET /api/mail/mailboxes` on `mail.mailboxes.updated` and on stream
// reconnect (`onConnected`), guarding against stale out-of-order responses.
import { useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react';

import { ApiContext } from '@/context/apiContextInstance';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';

import {
  defaultPartnerMailboxClient,
  hasAnyOpenMailbox,
  isLastOpenMailbox,
  PartnerMailboxApiError,
  type MailboxRefusal,
  type PartnerMailboxBot,
  type PartnerMailboxesSnapshot,
} from './partnerMailboxApi';

export type MailboxActionResult =
  | { ok: true; entry: PartnerMailboxBot }
  | { ok: false; refusal: MailboxRefusal };

export interface PartnerMailboxState {
  /** True only when `/api/session` reported `letters: true` and server has not returned 403. */
  enabled: boolean;
  /** True when the current reader is the instance owner (can open, edit, close). */
  canManage: boolean;
  /** Full snapshot from `GET /api/mail/mailboxes`, or null before the first response. */
  snapshot: PartnerMailboxesSnapshot | null;
  /** This partner's mailbox entry, or null when it has never had one. */
  entry: PartnerMailboxBot | null;
  /** True while the first `GET /api/mail/mailboxes` has not yet answered. */
  loading: boolean;
  /** True when the initial read failed and no snapshot is available yet. */
  loadError: boolean;
  /** True while no partner on this Avibe currently has an open mailbox. */
  isFirstMailbox: boolean;
  /** True when this partner is the only open mailbox on this Avibe. */
  isLastMailbox: boolean;
  /** True when the first mailbox is open locally but not yet registered at avibe.bot. */
  registering: boolean;
  refresh: () => Promise<void>;
  suggestName: (signal?: AbortSignal) => Promise<string | null>;
  openMailbox: (name: string) => Promise<MailboxActionResult>;
  reopenMailbox: () => Promise<MailboxActionResult>;
  addName: (name: string, note?: string) => Promise<MailboxActionResult>;
  restoreName: (name: string) => Promise<MailboxActionResult>;
  changeName: (input: { name: string; note?: string; writes_from?: boolean }) => Promise<MailboxActionResult>;
  closeName: (name: string) => Promise<MailboxActionResult>;
  closeMailbox: () => Promise<MailboxActionResult>;
}

function isPageHidden(): boolean {
  return typeof document !== 'undefined' && document.visibilityState === 'hidden';
}

function mergeBotEntry(
  prev: PartnerMailboxesSnapshot | null,
  entry: PartnerMailboxBot,
): PartnerMailboxesSnapshot {
  const base: PartnerMailboxesSnapshot = prev ?? { avibe: null, bots: [] };
  const idx = base.bots.findIndex((item) => item.bot === entry.bot);
  const nextBots = idx === -1
    ? [...base.bots, entry]
    : base.bots.map((item, i) => (i === idx ? entry : item));
  return { ...base, bots: nextBots };
}

function shouldRefetchAfterRefusal(refusal: MailboxRefusal): boolean {
  return (
    refusal.error === 'name_taken'
    || refusal.error === 'name_kept'
    || refusal.error === 'last_name'
    || refusal.error === 'writes_from'
    || refusal.error === 'not_paired'
    || refusal.error === 'pair_again'
    || refusal.error === 'not_offered'
  );
}

export function usePartnerMailbox(bot: string): PartnerMailboxState {
  const api = useContext(ApiContext);
  const { letters, capabilities } = useInstanceAuthorization();
  const lettersEnabled = letters === true;
  const canManage = capabilities.is_instance_owner === true;

  const [rawSnapshot, setRawSnapshot] = useState<PartnerMailboxesSnapshot | null>(null);
  const [rawLoadError, setRawLoadError] = useState(false);
  const [rawForbidden, setRawForbidden] = useState(false);

  const snapshotRef = useRef<PartnerMailboxesSnapshot | null>(null);
  const generationRef = useRef(0);
  const abortRef = useRef<AbortController | null>(null);
  const deferredRefreshRef = useRef(false);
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

  const startListRequest = useCallback((): Promise<void> => {
    if (!lettersEnabled) return Promise.resolve();
    if (isPageHidden()) {
      deferredRefreshRef.current = true;
      return Promise.resolve();
    }
    deferredRefreshRef.current = false;
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const gen = ++generationRef.current;

    return defaultPartnerMailboxClient
      .listMailboxes(controller.signal)
      .then((next) => {
        if (!mountedRef.current || gen !== generationRef.current) return;
        setRawSnapshot(next);
        setRawLoadError(false);
        setRawForbidden(false);
      })
      .catch((err) => {
        if (!mountedRef.current || gen !== generationRef.current) return;
        if (err instanceof DOMException && err.name === 'AbortError') return;
        if (err instanceof PartnerMailboxApiError && err.refusal.error === 'forbidden') {
          setRawForbidden(true);
          setRawSnapshot(null);
          setRawLoadError(false);
          return;
        }
        if (snapshotRef.current === null) {
          setRawLoadError(true);
        }
      });
  }, [lettersEnabled]);

  const refresh = startListRequest;

  // Initial read & abort any in-flight read when `letters` flag turns off.
  useEffect(() => {
    if (!lettersEnabled) {
      generationRef.current += 1;
      abortRef.current?.abort();
      abortRef.current = null;
      deferredRefreshRef.current = false;
      return;
    }
    if (isPageHidden()) {
      deferredRefreshRef.current = true;
      return;
    }
    deferredRefreshRef.current = false;
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const gen = ++generationRef.current;

    void defaultPartnerMailboxClient
      .listMailboxes(controller.signal)
      .then((next) => {
        if (!mountedRef.current || gen !== generationRef.current) return;
        setRawSnapshot(next);
        setRawLoadError(false);
        setRawForbidden(false);
      })
      .catch((err) => {
        if (!mountedRef.current || gen !== generationRef.current) return;
        if (err instanceof DOMException && err.name === 'AbortError') return;
        if (err instanceof PartnerMailboxApiError && err.refusal.error === 'forbidden') {
          setRawForbidden(true);
          setRawSnapshot(null);
          setRawLoadError(false);
          return;
        }
        if (snapshotRef.current === null) {
          setRawLoadError(true);
        }
      });
  }, [lettersEnabled]);

  // Live SSE (`mail.mailboxes.updated`) + reconnect catch-up (`onConnected`) + visibility return.
  useEffect(() => {
    if (!lettersEnabled) return;

    const disconnect = api
      ? api.connectWorkbenchEvents({
          onConnected: () => {
            void refresh();
          },
          onMailboxesUpdated: () => {
            void refresh();
          },
        })
      : undefined;

    const onVisibilityChange = () => {
      if (!isPageHidden() && deferredRefreshRef.current) {
        void refresh();
      }
    };
    document.addEventListener('visibilitychange', onVisibilityChange);

    return () => {
      disconnect?.();
      document.removeEventListener('visibilitychange', onVisibilityChange);
    };
  }, [api, lettersEnabled, refresh]);

  const runMutation = useCallback(
    async (task: () => Promise<PartnerMailboxBot>): Promise<MailboxActionResult> => {
      try {
        const entry = await task();
        if (mountedRef.current) {
          // Advance generation so any older in-flight GET cannot clobber this result.
          generationRef.current += 1;
          abortRef.current?.abort();
          abortRef.current = null;
          setRawSnapshot((prev) => mergeBotEntry(prev, entry));
          setRawLoadError(false);
          // Re-read in background to converge `avibe`, `registering`, and sibling Bots.
          void refresh();
        }
        return { ok: true, entry };
      } catch (err) {
        const refusal: MailboxRefusal =
          err instanceof PartnerMailboxApiError ? err.refusal : { error: 'later' };
        if (mountedRef.current) {
          if (refusal.error === 'forbidden') {
            setRawForbidden(true);
            setRawSnapshot(null);
          } else if (shouldRefetchAfterRefusal(refusal)) {
            void refresh();
          }
        }
        return { ok: false, refusal };
      }
    },
    [refresh],
  );

  const suggestName = useCallback(
    async (signal?: AbortSignal): Promise<string | null> => {
      if (!lettersEnabled) return null;
      try {
        const suggested = await defaultPartnerMailboxClient.suggestName(bot, signal);
        return suggested || null;
      } catch {
        return null;
      }
    },
    [bot, lettersEnabled],
  );

  const openMailbox = useCallback(
    (name: string) => runMutation(() => defaultPartnerMailboxClient.openMailbox({ bot, name })),
    [bot, runMutation],
  );

  const reopenMailbox = useCallback(
    () => runMutation(() => defaultPartnerMailboxClient.openMailbox({ bot })),
    [bot, runMutation],
  );

  const addName = useCallback(
    (name: string, note?: string) =>
      runMutation(() => defaultPartnerMailboxClient.addName({ bot, name, note })),
    [bot, runMutation],
  );

  const restoreName = useCallback(
    (name: string) => runMutation(() => defaultPartnerMailboxClient.addName({ bot, name })),
    [bot, runMutation],
  );

  const changeName = useCallback(
    (input: { name: string; note?: string; writes_from?: boolean }) =>
      runMutation(() => defaultPartnerMailboxClient.changeName({ bot, ...input })),
    [bot, runMutation],
  );

  const closeName = useCallback(
    (name: string) => runMutation(() => defaultPartnerMailboxClient.closeMailbox({ bot, name })),
    [bot, runMutation],
  );

  const closeMailbox = useCallback(
    () => runMutation(() => defaultPartnerMailboxClient.closeMailbox({ bot })),
    [bot, runMutation],
  );

  const entry = useMemo(
    () => snapshot?.bots.find((item) => item.bot === bot) ?? null,
    [snapshot, bot],
  );

  const isFirstMailbox = useMemo(() => !hasAnyOpenMailbox(snapshot), [snapshot]);
  const isLastMailbox = useMemo(() => isLastOpenMailbox(snapshot, bot), [snapshot, bot]);
  const registering = snapshot?.registering === true || entry?.registering === true;

  return {
    enabled: lettersEnabled && !forbidden,
    canManage,
    snapshot,
    entry,
    loading,
    loadError,
    isFirstMailbox,
    isLastMailbox,
    registering,
    refresh,
    suggestName,
    openMailbox,
    reopenMailbox,
    addName,
    restoreName,
    changeName,
    closeName,
    closeMailbox,
  };
}
