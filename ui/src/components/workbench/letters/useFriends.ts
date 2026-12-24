// Friends pages hook built directly on the shared `useLettersResource`.
// Code-only: returns refusal codes, never user-facing sentences.
import { useCallback } from 'react';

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
} from './friendsApi';
import { useLettersResource, type LettersActionResult } from './useLettersResource';

export type FriendsActionResult<T = void> = LettersActionResult<T, FriendsRefusal>;
export type FriendsFindActionResult =
  | { ok: true; data: FriendFindResult }
  | { ok: false; refusal: FriendsRefusal };

const ADD_MARK = 'add';
const idMark = (id: string) => `id:${id}`;

const EMPTY_FRIENDS: LetterFriend[] = [];
const EMPTY_REQUESTS: LetterIncomingRequest[] = [];
const EMPTY_PROPOSALS: LetterFriendProposal[] = [];
const EMPTY_SENT: LetterSentRequest[] = [];
const EMPTY_BLOCKED: LetterBlockedEntry[] = [];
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

export function useFriends() {
  const resource = useLettersResource<FriendsSnapshot, FriendsRefusal>({
    read: defaultFriendsClient.getFriends,
    event: 'friends',
    shouldRefetchOnRefusal: (refusal) => REFETCH_REFUSALS.has(refusal.error),
  });
  const { act, enabled, pendingMarks, snapshot } = resource;

  const findFriend = useCallback(
    async (address: string, signal?: AbortSignal): Promise<FriendsFindActionResult> => {
      if (!enabled) return { ok: false, refusal: { error: 'forbidden' } };
      try {
        const data = await defaultFriendsClient.findFriend({ address }, signal);
        return { ok: true, data };
      } catch (err) {
        if (signal?.aborted) throw err;
        if (err instanceof FriendsApiError) return { ok: false, refusal: err.refusal };
        return { ok: false, refusal: { error: 'later' } };
      }
    },
    [enabled],
  );

  const addFriend = useCallback(
    (input: { address: string; name?: string; note?: string; confirmed?: boolean }) =>
      act(
        {
          dedupeKey: `add:${JSON.stringify({
            address: input.address,
            name: input.name ?? '',
            note: input.note ?? '',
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
    [act],
  );
  const editFriend = useCallback(
    (input: { id: string; name?: string; remark?: string }) =>
      act(
        {
          dedupeKey: `edit:${JSON.stringify({
            id: input.id,
            name: input.name,
            remark: input.remark,
          })}`,
          mark: idMark(input.id),
          serialize: true,
        },
        () => defaultFriendsClient.editFriend(input),
        (prev, outcome) => ({
          ...prev,
          available: true,
          friends: outcome.kind === 'friend' ? upsertById(prev.friends, outcome.entry) : prev.friends,
          sent: outcome.kind === 'sent' ? upsertById(prev.sent, outcome.entry) : prev.sent,
        }),
      ),
    [act],
  );
  const answerRequest = useCallback(
    (input: { id: string; answer: FriendRequestAnswer }) =>
      act(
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
    [act],
  );
  const answerProposal = useCallback(
    (input: { id: string; answer: FriendProposalAnswer; confirmed?: boolean }) =>
      act(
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
    [act],
  );
  const withdrawSent = useCallback(
    (id: string) =>
      act(
        { dedupeKey: `withdraw:${JSON.stringify({ id })}`, mark: idMark(id), serialize: true },
        () => defaultFriendsClient.withdrawSent(id),
        (prev) => ({ ...prev, sent: removeById(prev.sent, id) }),
      ),
    [act],
  );
  const againSent = useCallback(
    (input: { id: string; confirmed?: boolean }) =>
      act(
        {
          dedupeKey: `again:${JSON.stringify({ id: input.id, confirmed: input.confirmed === true })}`,
          mark: idMark(input.id),
          serialize: true,
        },
        () => defaultFriendsClient.againSent(input),
        (prev, entry) => ({ ...prev, available: true, sent: upsertById(prev.sent, entry) }),
      ),
    [act],
  );
  const removeFriend = useCallback(
    (id: string) =>
      act(
        { dedupeKey: `remove:${JSON.stringify({ id })}`, mark: idMark(id), serialize: true },
        () => defaultFriendsClient.removeFriend(id),
        (prev) => ({ ...prev, friends: removeById(prev.friends, id) }),
      ),
    [act],
  );
  const unblockFriend = useCallback(
    (id: string) =>
      act(
        { dedupeKey: `unblock:${JSON.stringify({ id })}`, mark: idMark(id), serialize: true },
        () => defaultFriendsClient.unblockFriend(id),
        (prev) => ({ ...prev, blocked: removeById(prev.blocked, id) }),
      ),
    [act],
  );
  const isPending = useCallback((id: string): boolean => pendingMarks.has(idMark(id)), [pendingMarks]);

  const live = snapshot?.available === true ? snapshot : null;
  return {
    enabled,
    available: resource.available,
    reason: resource.reason,
    cannotCheck: live?.cannot_check === true,
    friends: live ? live.friends : EMPTY_FRIENDS,
    requests: live ? live.requests : EMPTY_REQUESTS,
    proposals: live ? live.proposals : EMPTY_PROPOSALS,
    sent: live ? live.sent : EMPTY_SENT,
    blocked: live ? live.blocked : EMPTY_BLOCKED,
    loaded: resource.loaded,
    loading: resource.loading,
    loadError: resource.loadError,
    adding: enabled && pendingMarks.has(ADD_MARK),
    isPending,
    refresh: resource.refresh,
    findFriend,
    addFriend,
    editFriend,
    answerRequest,
    answerProposal,
    withdrawSent,
    againSent,
    removeFriend,
    unblockFriend,
  };
}

export type UseFriendsState = ReturnType<typeof useFriends>;
