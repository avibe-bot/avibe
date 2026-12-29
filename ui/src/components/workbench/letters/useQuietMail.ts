// One of the owner's two boxes (`GET /api/mail/quiet` or `/api/mail/strangers`, `POST /api/mail/quiet/hand_over`)
// and lightweight open-mailbox check (`useHasOpenMailbox`), built on `useLettersResource`.
// Code-only: returns refusal codes (with optional `timedOut` when no server answer arrived).
import { useCallback } from 'react';

import { LettersApiError } from './lettersWire';
import { defaultPartnerMailboxClient, hasAnyOpenMailbox, type MailboxRefusal, type PartnerMailboxesSnapshot } from './partnerMailboxApi';
import {
  defaultQuietMailClient,
  type QuietBoxKind,
  type QuietRefusal,
  type QuietSender,
  type QuietSnapshot,
} from './quietMailApi';
import { useLettersResource, type LettersActionResult } from './useLettersResource';

export type QuietActionResult<T = void> =
  | Extract<LettersActionResult<T, QuietRefusal>, { ok: true }>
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

  /** 「不是垃圾」, for what of this sender stands in the same thread, or for everything of his that lies there for the same reason. */
  const handOver = useCallback(
    async (id: string, more: 'thread' | 'all'): Promise<QuietActionResult<void>> => {
      let noServerAnswer = false;
      const res = await act({ dedupeKey: `hand_over:${more}:${id}`, mark: letterMark(id), serialize: true }, async () => {
        try {
          await defaultQuietMailClient.handOver(id, more);
        } catch (err) {
          if (!(err instanceof LettersApiError) || err.noServerAnswer) noServerAnswer = true;
          throw err;
        }
      });
      return !res.ok && noServerAnswer ? { ok: false, refusal: res.refusal, timedOut: true } : (res as QuietActionResult<void>);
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
    handOver,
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
