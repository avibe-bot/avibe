// Data hook for a partner's mailbox on its card (owner-only).
// Strictly gated on `/api/session`'s `letters: true` flag and owner role: when
// absent or false, makes zero requests and opens zero event subscriptions.
// Re-reads `GET /api/mail/mailboxes` on `mail.mailboxes.updated`, on stream
// reconnect (`onConnected`), and on return from an overlay route (`useRouteSurfaceActive`),
// guarding against stale out-of-order responses and transient `reason: "later"` blips.
import { useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react';

import { ApiContext } from '@/context/apiContextInstance';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { useRouteSurfaceActive } from '@/lib/routeSurfaceActivity';
import { useLatestRef } from '@/lib/useLatestRef';

import {
  createLettersGatheredRefresh,
  isDocumentHidden,
  isTransientUnavailable as isLettersTransientUnavailable,
  type LettersGatheredRefresh,
} from './lettersRefresh';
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
  /** True only when `/api/session` reported `letters: true` for the owner and GET has not returned 403. */
  enabled: boolean;
  /** Full snapshot from `GET /api/mail/mailboxes`, or null before the first response. */
  snapshot: PartnerMailboxesSnapshot | null;
  /** This partner's mailbox entry, or null when it has never had one. */
  entry: PartnerMailboxBot | null;
  /** True while the first `GET /api/mail/mailboxes` has not yet answered. */
  loading: boolean;
  /** True when the initial read failed (or answered `reason: "later"`) and no snapshot is available yet. */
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
  addName: (name: string, note: string) => Promise<MailboxActionResult>;
  restoreName: (name: string) => Promise<MailboxActionResult>;
  changeName: (input: { name: string; note?: string; writes_from?: boolean }) => Promise<MailboxActionResult>;
  closeName: (name: string) => Promise<MailboxActionResult>;
  closeMailbox: () => Promise<MailboxActionResult>;
}

interface ReadTicket {
  controller: AbortController;
  gen: number;
  lifecycle: number;
}

function mergeBotEntry(
  prev: PartnerMailboxesSnapshot | null,
  entry: PartnerMailboxBot,
): PartnerMailboxesSnapshot {
  const base: PartnerMailboxesSnapshot = prev ?? { available: true, avibe: null, bots: [] };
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
    || refusal.error === 'changed'
    || refusal.error === 'not_paired'
    || refusal.error === 'pair_again'
    || refusal.error === 'not_offered'
    || refusal.error === 'forbidden'
    || refusal.error === 'unknown'
  );
}

/** True when `GET /api/mail/mailboxes` reports a transient backend refusal rather than an actionable pairing state. */
function isTransientUnavailable(next: PartnerMailboxesSnapshot): boolean {
  return isLettersTransientUnavailable(next.available, next.reason);
}

export function usePartnerMailbox(bot: string): PartnerMailboxState {
  const api = useContext(ApiContext);
  const { letters, capabilities } = useInstanceAuthorization();
  const routeSurfaceActive = useRouteSurfaceActive();
  const lettersEnabled = letters === true && capabilities.is_instance_owner === true;

  const [rawSnapshot, setRawSnapshot] = useState<PartnerMailboxesSnapshot | null>(null);
  const [rawLoadError, setRawLoadError] = useState(false);
  const [rawForbidden, setRawForbidden] = useState(false);

  const snapshotRef = useRef<PartnerMailboxesSnapshot | null>(null);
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

  const handleListSuccess = useCallback(
    (ticket: ReadTicket, next: PartnerMailboxesSnapshot) => {
      if (!isTicketCurrent(ticket)) return;
      if (isTransientUnavailable(next)) {
        // Transient `reason: "later"` counts as a failed read: retain any last good
        // snapshot instead of replacing an open mailbox with "no mailbox yet".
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

  const handleListError = useCallback(
    (ticket: ReadTicket, err: unknown) => {
      if (!isTicketCurrent(ticket)) return;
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
    },
    [isTicketCurrent],
  );

  const runListRead = useCallback((): Promise<void> => {
    const ticket = prepareRead();
    if (!ticket) return Promise.resolve();
    return defaultPartnerMailboxClient
      .listMailboxes(ticket.controller.signal)
      .then(
        (next) => handleListSuccess(ticket, next),
        (err) => handleListError(ticket, err),
      );
  }, [handleListError, handleListSuccess, prepareRead]);

  const refresh = useCallback((): Promise<void> => {
    if (!lettersEnabledRef.current) return Promise.resolve();
    if (isDocumentHidden() || !routeSurfaceActiveRef.current) {
      gatherRef.current?.request();
      return Promise.resolve();
    }
    gatherRef.current?.noteDirectRun();
    return runListRead();
  }, [lettersEnabledRef, routeSurfaceActiveRef, runListRead]);

  // Shared gathered refresh scheduler (at most 1 read / 5s for events/reconnects,
  // trailing event never lost, silent while hidden, 1 read on visibility return).
  useEffect(() => {
    if (!lettersEnabled) {
      gatherRef.current = null;
      return;
    }
    const gather = createLettersGatheredRefresh(
      () => {
        void runListRead();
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
  }, [lettersEnabled, routeSurfaceActiveRef, runListRead]);

  // Initial read, flag-off abort, and re-read whenever returning from an overlay route (e.g. Settings).
  useEffect(() => {
    if (!lettersEnabled) {
      lifecycleRef.current += 1;
      generationRef.current += 1;
      abortRef.current?.abort();
      abortRef.current = null;
      return;
    }
    if (!routeSurfaceActive) {
      gatherRef.current?.request();
      return;
    }
    gatherRef.current?.noteDirectRun();
    const ticket = prepareRead();
    if (!ticket) return;
    void defaultPartnerMailboxClient
      .listMailboxes(ticket.controller.signal)
      .then(
        (next) => handleListSuccess(ticket, next),
        (err) => handleListError(ticket, err),
      );
  }, [handleListError, handleListSuccess, lettersEnabled, prepareRead, routeSurfaceActive]);

  // Live SSE (`mail.mailboxes.updated`) + reconnect catch-up (`onConnected`) + visibility return.
  useEffect(() => {
    if (!lettersEnabled) return;

    const disconnect = api
      ? api.connectWorkbenchEvents({
          onConnected: () => {
            gatherRef.current?.request();
          },
          onMailboxesUpdated: () => {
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

  const runMutation = useCallback(
    async (task: () => Promise<PartnerMailboxBot>): Promise<MailboxActionResult> => {
      if (!lettersEnabledRef.current) {
        return { ok: false, refusal: { error: 'later' } };
      }
      const startLifecycle = lifecycleRef.current;
      try {
        const entry = await task();
        if (
          mountedRef.current
          && lettersEnabledRef.current
          && startLifecycle === lifecycleRef.current
        ) {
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
        if (
          mountedRef.current
          && lettersEnabledRef.current
          && startLifecycle === lifecycleRef.current
          && shouldRefetchAfterRefusal(refusal)
        ) {
          // A 403 on POST (e.g. stale CSRF) does not hide the section directly:
          // surface the ordinary failure and re-read GET to confirm authority.
          void refresh();
        }
        return { ok: false, refusal };
      }
    },
    [lettersEnabledRef, refresh],
  );

  const suggestName = useCallback(
    async (signal?: AbortSignal): Promise<string | null> => {
      if (!lettersEnabledRef.current) return null;
      try {
        const suggested = await defaultPartnerMailboxClient.suggestName(bot, signal);
        return suggested || null;
      } catch {
        return null;
      }
    },
    [bot, lettersEnabledRef],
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
    (name: string, note: string) =>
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
