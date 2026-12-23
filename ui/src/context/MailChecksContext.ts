import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

import {
  ApiError,
  MailCheckLostAnswerError,
  useApi,
  type MailCheckAnswer,
  type MailCheckAnswerRequest,
  type MailCheckCard,
} from './ApiContext';
import { useInstanceAuthorization } from './InstanceAuthorizationContext';
import { ToastContext } from './ToastContext';
import { useLatestRef } from '../lib/useLatestRef';

export type MailCheckNoticeKind = 'changed' | 'later';

export type MailCheckAnswerSnapshot = Pick<MailCheckCard, 'instance_id' | 'key_id' | 'address' | 'cause'>;

export interface MailChecksState {
  /** Whether mail checks are enabled for this viewer (owner + `experimental.mailbox` on). */
  enabled: boolean;
  /** All mail correspondent check cards for this pairing, newest `placed_at` first. */
  checks: MailCheckCard[];
  /** Open questions waiting for the owner's answer (Inbox count, pending list, composer bar). */
  openChecks: MailCheckCard[];
  /** In-flight answer by `instance_id` (both buttons disable across all surfaces while set). */
  pendingByInstance: Readonly<Record<string, MailCheckAnswer>>;
  /** Inline feedback notice by `instance_id` (`changed` after 409 open, `later` after 503). */
  noticeByInstance: Readonly<Record<string, MailCheckNoticeKind>>;
  /** Reload checks from `GET /api/mail/checks` (no-op when disabled). */
  refresh: () => void;
  /** Submit an answer using the exact four values that were on screen at the click. */
  answer: (snapshot: MailCheckAnswerSnapshot, choice: MailCheckAnswer) => Promise<void>;
}

interface StoredNotice {
  kind: MailCheckNoticeKind;
  stamp: string;
}

const cardStamp = (card: Pick<MailCheckCard, 'key_id' | 'address' | 'cause' | 'state' | 'can_confirm'>): string =>
  `${card.key_id}\0${card.address}\0${card.cause}\0${card.state}\0${card.can_confirm ? '1' : '0'}`;

const sameChecks = (a: MailCheckCard[], b: MailCheckCard[]): boolean => JSON.stringify(a) === JSON.stringify(b);

function sortChecksNewestFirst(checks: MailCheckCard[]): MailCheckCard[] {
  return [...checks].sort((a, b) => {
    const ta = Date.parse(a.placed_at);
    const tb = Date.parse(b.placed_at);
    if (!Number.isNaN(ta) && !Number.isNaN(tb) && ta !== tb) return tb - ta;
    if (a.placed_at !== b.placed_at) return b.placed_at.localeCompare(a.placed_at);
    return a.instance_id.localeCompare(b.instance_id);
  });
}

function upsertCheck(list: MailCheckCard[], card: MailCheckCard): MailCheckCard[] {
  const without = list.filter((item) => item.instance_id !== card.instance_id);
  return sortChecksNewestFirst([card, ...without]);
}

function removeCheck(list: MailCheckCard[], instanceId: string): MailCheckCard[] {
  if (!list.some((item) => item.instance_id === instanceId)) return list;
  return list.filter((item) => item.instance_id !== instanceId);
}

const EMPTY_CHECKS: MailCheckCard[] = [];
const EMPTY_PENDING: Readonly<Record<string, MailCheckAnswer>> = {};
const EMPTY_NOTICES: Readonly<Record<string, MailCheckNoticeKind>> = {};

const NONE: MailChecksState = {
  enabled: false,
  checks: EMPTY_CHECKS,
  openChecks: EMPTY_CHECKS,
  pendingByInstance: EMPTY_PENDING,
  noticeByInstance: EMPTY_NOTICES,
  refresh: () => {},
  answer: async () => {},
};

export const MailChecksContext = createContext<MailChecksState>(NONE);

/** The shell's single shared mail correspondent checks state across chat, bar, Inbox, and windows. */
export const useMailChecks = (): MailChecksState => useContext(MailChecksContext);

/**
 * Shell-owned source for `GET /api/mail/checks` and `POST /api/mail/checks/answer`.
 * Gated strictly on `capabilities.is_instance_owner && mailboxEnabled`: nothing is fetched,
 * subscribed, or shown while `experimental.mailbox` is off or for non-owners.
 */
export function useMailChecksSource(): MailChecksState {
  const api = useApi();
  const { t } = useTranslation();
  const toast = useContext(ToastContext);
  const { capabilities, mailboxEnabled } = useInstanceAuthorization();
  const enabled = capabilities.is_instance_owner === true && mailboxEnabled === true;
  const [checks, setChecks] = useState<MailCheckCard[]>([]);
  const [pendingByInstance, setPendingByInstance] = useState<Record<string, MailCheckAnswer>>({});
  const [storedNotices, setStoredNotices] = useState<Record<string, StoredNotice>>({});
  const seq = useRef(0);
  const readingCountRef = useRef(0);
  const retryTimerRef = useRef<number | null>(null);
  const inFlightRef = useRef<Set<string>>(new Set());
  const checksRef = useLatestRef(checks);

  const clearRetryTimer = useCallback(() => {
    if (retryTimerRef.current !== null) {
      window.clearTimeout(retryTimerRef.current);
      retryTimerRef.current = null;
    }
  }, []);

  const pruneNoticesFor = useCallback((nextChecks: MailCheckCard[]) => {
    setStoredNotices((prev) => {
      const keys = Object.keys(prev);
      if (keys.length === 0) return prev;
      const byId = new Map(nextChecks.map((card) => [card.instance_id, card]));
      let changed = false;
      const next: Record<string, StoredNotice> = {};
      for (const id of keys) {
        const card = byId.get(id);
        const notice = prev[id];
        if (card && card.state === 'open' && cardStamp(card) === notice.stamp) {
          next[id] = notice;
        } else {
          changed = true;
        }
      }
      return changed ? next : prev;
    });
  }, []);

  const read = useCallback(() => {
    if (typeof api.getMailChecks !== 'function') {
      return Promise.resolve<{ kind: 'ok'; checks: MailCheckCard[] } | { kind: 'forbidden' } | { kind: 'failed' } | { kind: 'stale' }>({
        kind: 'stale',
      });
    }
    const mine = (seq.current += 1);
    readingCountRef.current += 1;
    return api.getMailChecks({ handleError: false }).then(
      (res) => {
        if (mine !== seq.current) return { kind: 'stale' as const };
        if (Array.isArray(res?.checks)) {
          return { kind: 'ok' as const, checks: sortChecksNewestFirst(res.checks) };
        }
        return { kind: 'failed' as const };
      },
      (err: unknown) => {
        if (mine !== seq.current) return { kind: 'stale' as const };
        if (err instanceof ApiError && err.status === 403) {
          return { kind: 'forbidden' as const };
        }
        return { kind: 'failed' as const };
      },
    ).finally(() => {
      readingCountRef.current = Math.max(0, readingCountRef.current - 1);
    });
  }, [api]);

  const load = useCallback((allowRetry = true) => {
    const run = (retry: boolean) => {
      if (!enabled) return;
      clearRetryTimer();
      void read().then((outcome) => {
        if (outcome.kind === 'stale') return;
        if (outcome.kind === 'ok') {
          setChecks((prev) => (sameChecks(prev, outcome.checks) ? prev : outcome.checks));
          pruneNoticesFor(outcome.checks);
          return;
        }
        if (outcome.kind === 'forbidden') {
          setChecks([]);
          setStoredNotices({});
          return;
        }
        // Keep last known cards on transient read error, and retry once so a failed initial
        // or event-triggered read recovers without waiting for another event.
        if (retry && retryTimerRef.current === null) {
          retryTimerRef.current = window.setTimeout(() => {
            retryTimerRef.current = null;
            run(false);
          }, 3000);
        }
      });
    };
    run(allowRetry);
  }, [clearRetryTimer, enabled, pruneNoticesFor, read]);

  useEffect(() => {
    if (!enabled) {
      clearRetryTimer();
      seq.current += 1;
      inFlightRef.current.clear();
      return undefined;
    }
    load();
    if (typeof api.connectWorkbenchEvents !== 'function') {
      return () => clearRetryTimer();
    }
    const unsubscribe = api.connectWorkbenchEvents({
      onConnected: () => load(),
      onMailChecksUpdated: () => load(),
      // Keep existing cards until the new read answers (or rights disappear via `enabled`),
      // rather than blanking them ahead of a potentially failing read.
      onAuthorizationChanged: () => load(),
    });
    return () => {
      clearRetryTimer();
      unsubscribe();
    };
  }, [api, clearRetryTimer, enabled, load]);

  const answer = useCallback(
    async (snapshot: MailCheckAnswerSnapshot, choice: MailCheckAnswer): Promise<void> => {
      if (!enabled || typeof api.answerMailCheck !== 'function') return;
      const { instance_id } = snapshot;
      // Synchronous ref gate prevents double clicks within the same render frame.
      if (inFlightRef.current.has(instance_id)) return;
      inFlightRef.current.add(instance_id);
      setPendingByInstance((prev) => ({ ...prev, [instance_id]: choice }));
      setStoredNotices((prev) => {
        if (!(instance_id in prev)) return prev;
        const next = { ...prev };
        delete next[instance_id];
        return next;
      });

      const payload: MailCheckAnswerRequest = {
        instance_id: snapshot.instance_id,
        key_id: snapshot.key_id,
        address: snapshot.address,
        cause: snapshot.cause,
        answer: choice,
      };

      const startSeq = seq.current;
      try {
        const res = await api.answerMailCheck(payload);
        // Supersede any in-flight GET started before this answer landed. If ANY read was
        // active OR completed while the POST was in flight (`seq.current !== startSeq`),
        // schedule a replacement read after applying this card so neither an in-flight
        // event for another correspondent nor a newer question installed by a completed
        // event read can be lost or overwritten by a delayed POST response.
        const hadInterveningRead = readingCountRef.current > 0 || seq.current !== startSeq;
        seq.current += 1;
        if (res.status === 200) {
          if (res.card === null) {
            setChecks((prev) => removeCheck(prev, instance_id));
          } else {
            const updated = res.card;
            setChecks((prev) => upsertCheck(prev, updated));
          }
          setStoredNotices((prev) => {
            if (!(instance_id in prev)) return prev;
            const next = { ...prev };
            delete next[instance_id];
            return next;
          });
        } else if (res.status === 409) {
          if (res.card === null) {
            setChecks((prev) => removeCheck(prev, instance_id));
            setStoredNotices((prev) => {
              if (!(instance_id in prev)) return prev;
              const next = { ...prev };
              delete next[instance_id];
              return next;
            });
          } else {
            const updated = res.card;
            setChecks((prev) => upsertCheck(prev, updated));
            if (updated.state === 'open') {
              setStoredNotices((prev) => ({
                ...prev,
                [instance_id]: { kind: 'changed', stamp: cardStamp(updated) },
              }));
            } else {
              setStoredNotices((prev) => {
                if (!(instance_id in prev)) return prev;
                const next = { ...prev };
                delete next[instance_id];
                return next;
              });
            }
          }
        } else if (res.status === 503) {
          if (choice === 'yes') {
            // Leave card as it was; show the "try again later" line while keeping both buttons available.
            const current = checksRef.current.find((item) => item.instance_id === instance_id);
            if (current && current.state === 'open') {
              setStoredNotices((prev) => ({
                ...prev,
                [instance_id]: { kind: 'later', stamp: cardStamp(current) },
              }));
            }
          } else {
            // 503 to `no` or `allow_again` (e.g. busy database): never silence, announce via ordinary error notice.
            toast?.showToast(t('mailCheck.answerFailed'), 'error', undefined, {
              replaceKey: `mail-check-error:${instance_id}`,
            });
          }
        }
        if (hadInterveningRead) {
          load();
        }
      } catch (err: unknown) {
        // An instance HTTP error response (500, 403, etc.) proves the answer was not saved;
        // a lost connection, gateway error (502-504/520-530 without instance error), or
        // unreadable/foreign response body may still have delivered the click, so say
        // Avibe didn't answer and re-read.
        const isLostAnswer =
          err instanceof MailCheckLostAnswerError || !(err instanceof ApiError) || err.status <= 0;
        if (isLostAnswer) {
          toast?.showToast(t('mailCheck.answerNoResponse'), 'error', undefined, {
            replaceKey: `mail-check-error:${instance_id}`,
          });
          load();
        } else if (err.status !== 409) {
          toast?.showToast(t('mailCheck.answerFailed'), 'error', undefined, {
            replaceKey: `mail-check-error:${instance_id}`,
          });
        }
      } finally {
        inFlightRef.current.delete(instance_id);
        setPendingByInstance((prev) => {
          if (!(instance_id in prev)) return prev;
          const next = { ...prev };
          delete next[instance_id];
          return next;
        });
      }
    },
    [api, checksRef, enabled, load, t, toast],
  );

  const visibleChecks = enabled ? checks : EMPTY_CHECKS;
  const openChecks = useMemo(
    () => (visibleChecks.length === 0 ? EMPTY_CHECKS : visibleChecks.filter((card) => card.state === 'open')),
    [visibleChecks],
  );
  const noticeByInstance = useMemo<Readonly<Record<string, MailCheckNoticeKind>>>(() => {
    if (!enabled) return EMPTY_NOTICES;
    const keys = Object.keys(storedNotices);
    if (keys.length === 0) return EMPTY_NOTICES;
    const mapped: Record<string, MailCheckNoticeKind> = {};
    for (const id of keys) mapped[id] = storedNotices[id].kind;
    return mapped;
  }, [enabled, storedNotices]);

  return useMemo<MailChecksState>(
    () => ({
      enabled,
      checks: visibleChecks,
      openChecks,
      pendingByInstance: enabled ? pendingByInstance : EMPTY_PENDING,
      noticeByInstance,
      refresh: load,
      answer,
    }),
    [enabled, visibleChecks, openChecks, pendingByInstance, noticeByInstance, load, answer],
  );
}
