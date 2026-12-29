// Friends pages hook built directly on the shared `useLettersResource`.
// Code-only: returns refusal codes (with optional `timedOut` flag on deadline abort), never user-facing sentences.
import { useCallback, useMemo, useState } from 'react';

import {
  buildContactMentionEntries,
  type ContactMentionEntry,
} from '@/components/workbench/contacts/friendsModel';
import { LettersApiError } from './lettersWire';

import {
  defaultFriendsClient,
  FriendsApiError,
  type FriendFindResult,
  type FriendProposalAnswer,
  type FriendRequestAnswer,
  type FriendsRefusal,
  type FriendsSnapshot,
  type LetterBlockedEntry,
  type LetterFriend,
  type LetterFriendProposal,
  type LetterIncomingRequest,
  type LetterSentRequest,
  type OwnAnswer,
  type FriendSender,
  type OwnAvibe,
  type OwnAvibeAsk,
} from './friendsApi';
import { useLettersResource, type LettersActionResult } from './useLettersResource';

export type FriendsActionResult<T = void> =
  | (Extract<LettersActionResult<T, FriendsRefusal>, { ok: true }>)
  | { ok: false; refusal: FriendsRefusal; timedOut?: boolean };

export type FriendsFindActionResult =
  | { ok: true; data: FriendFindResult }
  | { ok: false; refusal: FriendsRefusal; timedOut?: boolean };

const ADD_MARK = 'add';
const idMark = (id: string) => `id:${id}`;

const EMPTY_FRIENDS: LetterFriend[] = [];
const EMPTY_REQUESTS: LetterIncomingRequest[] = [];
const EMPTY_PROPOSALS: LetterFriendProposal[] = [];
const EMPTY_SENT: LetterSentRequest[] = [];
const EMPTY_BLOCKED: LetterBlockedEntry[] = [];
const EMPTY_OWN: OwnAvibe[] = [];
const EMPTY_SENDERS: FriendSender[] = [];
const EMPTY_OWN_ASKS: OwnAvibeAsk[] = [];
const REFETCH_REFUSALS: ReadonlySet<string> = new Set([
  'changed', 'already_friend', 'already_asked', 'no_own_mailbox',
  'not_paired', 'pair_again', 'not_offered', 'forbidden', 'unknown',
]);

const upsertById = <T extends { id: string }>(list: T[], entry: T): T[] => {
  const index = list.findIndex((item) => item.id === entry.id);
  return index === -1 ? [entry, ...list] : list.map((item, i) => (i === index ? entry : item));
};
const removeById = <T extends { id: string }>(list: T[], id: string): T[] =>
  list.filter((item) => item.id !== id);

/** Merge an `edit` friend response without clobbering existing `with` / `last` when the server omits history. */
/** His name and remark for one partner, as he has just written them. */
function nameOwnPartner(own: OwnAvibe[] | undefined, id: string, partner: string, { name, remark }: { name?: string; remark?: string }) {
  return own?.map((avibe) =>
    avibe.id !== id
      ? avibe
      : {
          ...avibe,
          names: avibe.names.map((item) =>
            item.name !== partner
              ? item
              : { ...item, ...(name === undefined ? {} : { called: name || null }), ...(remark === undefined ? {} : { remark: remark || null }) },
          ),
        },
  );
}

function mergeEditedFriend(prevList: LetterFriend[], updated: LetterFriend): LetterFriend[] {
  const existing = prevList.find((item) => item.id === updated.id);
  const merged: LetterFriend = {
    ...updated,
    with:
      updated.with && updated.with.length > 0
        ? updated.with
        : existing?.with ?? updated.with ?? [],
    last: updated.last ?? existing?.last ?? null,
  };
  return upsertById(prevList, merged);
}

export function useFriends(options?: { enabled?: boolean }) {
  const resource = useLettersResource<FriendsSnapshot, FriendsRefusal>({
    read: defaultFriendsClient.getFriends,
    event: 'friends',
    namesMailboxes: true, // `senders`: from which address a request goes out.
    shouldRefetchOnRefusal: (refusal) => REFETCH_REFUSALS.has(refusal.error),
    enabled: options?.enabled,
  });
  const { act, enabled, pendingMarks, snapshot } = resource;
  // Remember the exact blocked-entry object (not its id) while restoring a blocked friend:
  // holds only while `blocked` still contains that exact object reference, so a fresh snapshot
  // (including another device re-blocking the friend) immediately clears the restoring state.
  const [restoringBlockedEntries, setRestoringBlockedEntries] = useState<readonly LetterBlockedEntry[]>([]);

  const live = snapshot?.available === true ? snapshot : null;
  const blockedList = live ? live.blocked : EMPTY_BLOCKED;

  const actWithTimeout = useCallback(
    async <TData,>(
      spec: Parameters<typeof act>[0],
      task: () => Promise<TData>,
      apply?: (prev: FriendsSnapshot, value: TData) => FriendsSnapshot,
    ): Promise<FriendsActionResult<TData>> => {
      let noServerAnswer = false;
      const res = await act(
        spec,
        async () => {
          try {
            return await task();
          } catch (err) {
            // Any failure without a structured server refusal (timeout, network drop, 502 HTML,
            // bare 503, 200 broken body) leaves outcome unknown.
            if (!(err instanceof LettersApiError) || err.noServerAnswer) noServerAnswer = true;
            throw err;
          }
        },
        apply,
      );
      if (!res.ok && noServerAnswer) {
        return { ok: false, refusal: res.refusal, timedOut: true };
      }
      return res as FriendsActionResult<TData>;
    },
    [act],
  );

  const findFriend = useCallback(
    async (address: string, signal?: AbortSignal): Promise<FriendsFindActionResult> => {
      if (!enabled) return { ok: false, refusal: { error: 'forbidden' } };
      try {
        const data = await defaultFriendsClient.findFriend({ address }, signal);
        return { ok: true, data };
      } catch (err) {
        if (signal?.aborted) throw err;
        if (err instanceof FriendsApiError && !err.noServerAnswer) {
          return { ok: false, refusal: err.refusal };
        }
        return { ok: false, refusal: { error: 'later' }, timedOut: true };
      }
    },
    [enabled],
  );

  const addFriend = useCallback(
    (input: { address: string; name?: string; note?: string; from?: string; confirmed?: boolean }) =>
      actWithTimeout(
        {
          dedupeKey: `add:${JSON.stringify({
            address: input.address,
            name: input.name ?? '',
            note: input.note ?? '',
            from: input.from ?? '',
            confirmed: input.confirmed === true,
          })}`,
          mark: ADD_MARK,
        },
        () => defaultFriendsClient.addFriend(input),
        (prev, entry) => ({
          ...prev,
          available: true,
          sent: upsertById(prev.sent, entry),
          blocked: prev.blocked.filter((b) => b.avibe !== entry.avibe && b.address !== entry.address),
        }),
      ),
    [actWithTimeout],
  );
  const addPerson = useCallback(
    (input: { address: string; name?: string }) =>
      actWithTimeout(
        { dedupeKey: `person:${JSON.stringify({ address: input.address, name: input.name ?? '' })}`, mark: ADD_MARK },
        () => defaultFriendsClient.addPerson(input),
        (prev, entry) => ({ ...prev, available: true, friends: upsertById(prev.friends, entry) }),
      ),
    [actWithTimeout],
  );
  const editFriend = useCallback(
    (input: { id: string; name?: string; remark?: string; partner?: string }) =>
      actWithTimeout(
        {
          dedupeKey: `edit:${JSON.stringify({
            id: input.id,
            name: input.name,
            remark: input.remark,
            partner: input.partner,
          })}`,
          mark: idMark(input.id),
          serialize: true,
        },
        () => defaultFriendsClient.editFriend(input),
        (prev, outcome) => ({
          ...prev,
          available: true,
          friends:
            outcome.kind === 'friend'
              ? mergeEditedFriend(prev.friends, outcome.entry)
              : prev.friends,
          sent: outcome.kind === 'sent' ? upsertById(prev.sent, outcome.entry) : prev.sent,
          own: input.partner === undefined ? prev.own : nameOwnPartner(prev.own, input.id, input.partner, input),
        }),
      ),
    [actWithTimeout],
  );
  const answerRequest = useCallback(
    (input: { id: string; answer: FriendRequestAnswer }) =>
      actWithTimeout(
        { dedupeKey: `answer:${JSON.stringify(input)}`, mark: idMark(input.id), serialize: true },
        () => defaultFriendsClient.answerRequest(input),
        (prev, outcome) => ({
          ...prev,
          available: true,
          requests: removeById(prev.requests, input.id),
          friends: outcome.kind === 'friend' ? upsertById(prev.friends, outcome.entry) : prev.friends,
          blocked: outcome.kind === 'blocked' ? upsertById(prev.blocked, outcome.entry) : prev.blocked,
        }),
      ),
    [actWithTimeout],
  );
  const answerProposal = useCallback(
    (input: { id: string; answer: FriendProposalAnswer; confirmed?: boolean }) =>
      actWithTimeout(
        {
          dedupeKey: `answer:${JSON.stringify({
            id: input.id,
            answer: input.answer,
            confirmed: input.confirmed === true,
          })}`,
          mark: idMark(input.id),
          serialize: true,
        },
        () => defaultFriendsClient.answerProposal(input),
        (prev, outcome) => ({
          ...prev,
          available: true,
          proposals: removeById(prev.proposals, input.id),
          sent: outcome.kind === 'sent' ? upsertById(prev.sent, outcome.entry) : prev.sent,
        }),
      ),
    [actWithTimeout],
  );
  const answerOwn = useCallback(
    (input: { id: string; answer: OwnAnswer }) =>
      actWithTimeout(
        { dedupeKey: `own:${JSON.stringify(input)}`, mark: idMark(input.id), serialize: true },
        () => defaultFriendsClient.answerOwn(input),
        // 「是我的」 brings it in with the next exchange: it stands nowhere until then.
        (prev, outcome) => ({
          ...prev,
          available: true,
          own: removeById(prev.own ?? EMPTY_OWN, input.id),
          own_asks: removeById(prev.own_asks ?? EMPTY_OWN_ASKS, input.id),
          friends: outcome.kind === 'friend' ? upsertById(prev.friends, outcome.entry) : prev.friends,
          blocked: outcome.kind === 'blocked' ? upsertById(prev.blocked, outcome.entry) : removeById(prev.blocked, input.id),
        }),
      ),
    [actWithTimeout],
  );
  const withdrawSent = useCallback(
    (id: string) =>
      actWithTimeout(
        { dedupeKey: `withdraw:${JSON.stringify({ id })}`, mark: idMark(id), serialize: true },
        () => defaultFriendsClient.withdrawSent(id),
        (prev) => ({ ...prev, sent: removeById(prev.sent, id) }),
      ),
    [actWithTimeout],
  );
  const againSent = useCallback(
    (input: { id: string; confirmed?: boolean }) =>
      actWithTimeout(
        {
          dedupeKey: `again:${JSON.stringify({ id: input.id, confirmed: input.confirmed === true })}`,
          mark: idMark(input.id),
          serialize: true,
        },
        () => defaultFriendsClient.againSent(input),
        (prev, entry) => ({ ...prev, available: true, sent: upsertById(prev.sent, entry) }),
      ),
    [actWithTimeout],
  );
  const removeFriend = useCallback(
    (id: string) =>
      actWithTimeout(
        { dedupeKey: `remove:${JSON.stringify({ id })}`, mark: idMark(id), serialize: true },
        () => defaultFriendsClient.removeFriend(id),
        (prev) => ({ ...prev, friends: removeById(prev.friends, id) }),
      ),
    [actWithTimeout],
  );
  const blockFriend = useCallback(
    (id: string) =>
      actWithTimeout(
        { dedupeKey: `block:${JSON.stringify({ id })}`, mark: idMark(id), serialize: true },
        () => defaultFriendsClient.blockFriend(id),
        (prev) => {
          const target = prev.friends.find((f) => f.id === id);
          if (!target) return prev;
          const blockedEntry: LetterBlockedEntry = {
            id: target.id,
            avibe: target.avibe,
            address: target.address,
            name: target.name,
            at: new Date().toISOString(),
            was: 'friend',
            quiet: 0,
          };
          return {
            ...prev,
            friends: removeById(prev.friends, id),
            blocked: upsertById(prev.blocked, blockedEntry),
          };
        },
      ),
    [actWithTimeout],
  );
  const unblockFriend = useCallback(
    async (id: string) => {
      const currentEntry = blockedList.find((b) => b.id === id) ?? null;
      const restoringEntry = currentEntry?.was === 'friend' ? currentEntry : null;
      const res = await actWithTimeout(
        { dedupeKey: `unblock:${JSON.stringify({ id })}`, mark: idMark(id), serialize: true },
        () => defaultFriendsClient.unblockFriend(id),
        (prev) => {
          if (restoringEntry && prev.blocked.includes(restoringEntry)) {
            // Keep that exact blocked-friend object in place until the next snapshot replaces it.
            return prev;
          }
          return { ...prev, blocked: removeById(prev.blocked, id) };
        },
      );
      if (res.ok && restoringEntry) {
        setRestoringBlockedEntries((prev) =>
          prev.includes(restoringEntry) ? prev : [...prev.slice(-19), restoringEntry],
        );
      }
      return res;
    },
    [actWithTimeout, blockedList],
  );
  const isRestoringBlocked = useCallback(
    (id: string): boolean => {
      if (!enabled || restoringBlockedEntries.length === 0) return false;
      const entry = blockedList.find((b) => b.id === id);
      return entry !== undefined && restoringBlockedEntries.includes(entry);
    },
    [blockedList, enabled, restoringBlockedEntries],
  );
  const isPending = useCallback(
    (id: string): boolean => pendingMarks.has(idMark(id)) || isRestoringBlocked(id),
    [isRestoringBlocked, pendingMarks],
  );

  return {
    enabled,
    available: resource.available,
    reason: resource.reason,
    cannotCheck: live?.cannot_check === true,
    friends: live ? live.friends : EMPTY_FRIENDS,
    requests: live ? live.requests : EMPTY_REQUESTS,
    proposals: live ? live.proposals : EMPTY_PROPOSALS,
    sent: live ? live.sent : EMPTY_SENT,
    blocked: blockedList,
    own: live?.own ?? EMPTY_OWN,
    senders: live?.senders ?? EMPTY_SENDERS,
    ownAsks: live?.own_asks ?? EMPTY_OWN_ASKS,
    loaded: resource.loaded,
    loading: resource.loading,
    loadError: resource.loadError,
    refreshError: resource.refreshError,
    adding: enabled && pendingMarks.has(ADD_MARK),
    isPending,
    isRestoringBlocked,
    refresh: resource.refresh,
    findFriend,
    addFriend,
    /** Only while ordinary mail comes in. */
    addPerson: live?.ordinary ? addPerson : undefined,
    editFriend,
    answerRequest,
    answerProposal,
    answerOwn,
    withdrawSent,
    againSent,
    removeFriend,
    blockFriend,
    unblockFriend,
  };
}

export type UseFriendsState = ReturnType<typeof useFriends>;

const EMPTY_CONTACT_MENTIONS: readonly ContactMentionEntry[] = [];

/** Contacts offered in the `@` picker of partner chats, loaded only while `enabled` is true. */
export function useContactMentionEntries(enabled: boolean): readonly ContactMentionEntry[] {
  const { friends, own } = useFriends({ enabled });
  return useMemo(
    () => (enabled ? buildContactMentionEntries(friends, own) : EMPTY_CONTACT_MENTIONS),
    [enabled, friends, own],
  );
}
