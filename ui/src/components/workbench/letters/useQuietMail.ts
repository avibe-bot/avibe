// One of the owner's two boxes (`GET /api/mail/quiet` or `/api/mail/strangers`, one letter of it, `POST /api/mail/quiet/hand_over`)
// and lightweight open-mailbox check (`useHasOpenMailbox`), built on `useLettersResource`.
// Code-only: returns refusal codes (with optional `timedOut` when no server answer arrived).
import { useCallback } from 'react';

import { LettersApiError } from './lettersWire';
import { defaultPartnerMailboxClient, hasAnyOpenMailbox, type MailboxRefusal, type PartnerMailboxesSnapshot } from './partnerMailboxApi';
import {
  defaultQuietMailClient,
  QuietMailApiError,
  type QuietBoxKind,
  type QuietLetter,
  type QuietRefusal,
  type QuietSender,
  type QuietSnapshot,
} from './quietMailApi';
import { useLettersResource, type LettersActionResult } from './useLettersResource';

export type QuietActionResult<T = void> =
  | Extract<LettersActionResult<T, QuietRefusal>, { ok: true }>
  | { ok: false; refusal: QuietRefusal; timedOut?: boolean };

export type QuietLetterResult =
  | { ok: true; data: QuietLetter }
  | { ok: false; refusal: QuietRefusal; timedOut?: boolean };

const EMPTY_SENDERS: QuietSender[] = [];
const REFETCH_REFUSALS: ReadonlySet<string> = new Set([
  'changed', 'no_partner', 'not_paired', 'pair_again', 'not_offered', 'forbidden', 'unknown',
]);
const letterMark = (id: string) => `letter:${id}`;

export function useQuietMail(box: QuietBoxKind = 'quiet') {
  const resource = useLettersResource<QuietSnapshot, QuietRefusal>({
    read: box === 'quiet' ? defaultQuietMailClient.getQuiet : defaultQuietMailClient.getStrangers,
    // `mail.friends.updated` fires on block, unblock, hand_over, expiry, and silent letter arrival.
    event: 'friends',
    shouldRefetchOnRefusal: (refusal) => REFETCH_REFUSALS.has(refusal.error),
  });
  const { act, enabled, pendingMarks, snapshot } = resource;

  const getLetter = useCallback(
    async (id: string, signal?: AbortSignal): Promise<QuietLetterResult> => {
      if (!enabled) return { ok: false, refusal: { error: 'forbidden' } };
      try {
        const data = await defaultQuietMailClient.getLetter(id, signal, box);
        return { ok: true, data };
      } catch (err) {
        if (signal?.aborted) throw err;
        if (err instanceof QuietMailApiError && !err.noServerAnswer) {
          return { ok: false, refusal: err.refusal };
        }
        return { ok: false, refusal: { error: 'later' }, timedOut: true };
      }
    },
    [box, enabled],
  );

  const handOver = useCallback(
    async (id: string, nextOlderId?: string | null): Promise<QuietActionResult<void>> => {
      let noServerAnswer = false;
      const res = await act(
        { dedupeKey: `hand_over:${JSON.stringify({ id })}`, mark: letterMark(id), serialize: true },
        async () => {
          try {
            await defaultQuietMailClient.handOver(id);
          } catch (err) {
            if (!(err instanceof LettersApiError) || err.noServerAnswer) noServerAnswer = true;
            throw err;
          }
        },
        (prev) => {
          const target = prev.senders.find((s) => s.newest === id);
          if (!target) return prev;
          const nextCount = Math.max(0, prev.count - 1);
          // Never leave `target.newest` pointing at the letter just handed over.
          const nextSenders =
            target.letters <= 1 || !nextOlderId
              ? prev.senders.filter((s) => s.id !== target.id)
              : prev.senders.map((s) =>
                  s.id === target.id
                    ? { ...s, letters: target.letters - 1, newest: nextOlderId }
                    : s,
                );
          return { ...prev, count: nextCount, senders: nextSenders };
        },
      );
      if (!res.ok && noServerAnswer) {
        return { ok: false, refusal: res.refusal, timedOut: true };
      }
      return res as QuietActionResult<void>;
    },
    [act],
  );

  /** 「不是垃圾」 in the list: everything of this sender that lies there for the same reason. */
  const handOverAll = useCallback(
    async (sender: QuietSender): Promise<QuietActionResult<void>> => {
      const res = await act(
        { dedupeKey: `hand_over_all:${sender.newest}`, mark: letterMark(sender.newest), serialize: true },
        () => defaultQuietMailClient.handOver(sender.newest, true),
        (prev) => ({
          ...prev,
          count: Math.max(0, prev.count - sender.letters),
          senders: prev.senders.filter((s) => s.id !== sender.id),
        }),
      );
      return res as QuietActionResult<void>;
    },
    [act],
  );

  const isHandingOver = useCallback((id: string): boolean => pendingMarks.has(letterMark(id)), [pendingMarks]);

  const live = snapshot?.available === true ? snapshot : null;
  return {
    enabled,
    available: resource.available,
    reason: resource.reason,
    count: live ? live.count : 0,
    senders: live ? live.senders : EMPTY_SENDERS,
    loaded: resource.loaded,
    loading: resource.loading,
    loadError: resource.loadError,
    refreshError: resource.refreshError,
    isHandingOver,
    refresh: resource.refresh,
    getLetter,
    handOver,
    handOverAll,
  };
}

export type UseQuietMailState = ReturnType<typeof useQuietMail>;

/**
 * Lightweight check for whether any partner on this Avibe has an open mailbox
 * (scene `book` #11: hide 「垃圾箱」 when no partner has a mailbox and 0 quiet letters exist).
 * Short-circuits with zero requests when `letters` is off or reader is non-owner.
 */
export function useHasOpenMailbox() {
  const resource = useLettersResource<PartnerMailboxesSnapshot, MailboxRefusal>({
    read: defaultPartnerMailboxClient.listMailboxes,
    event: 'mailboxes',
  });
  return {
    enabled: resource.enabled,
    loaded: resource.loaded,
    available: resource.available,
    hasOpen: hasAnyOpenMailbox(resource.snapshot),
  };
}
