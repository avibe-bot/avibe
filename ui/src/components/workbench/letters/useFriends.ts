// Friends pages hook built directly on the shared `useLettersResource`.
// Code-only: returns refusal codes, never user-facing sentences.
import { useCallback } from 'react';

import {
  defaultFriendsClient,
  type FriendProposalAnswer,
  type FriendRequestAnswer,
  type FriendsRefusal,
  type FriendsSnapshot,
  type LetterFriend,
  type LetterFriendProposal,
  type LetterIncomingRequest,
  type LetterSentRequest,
} from './friendsApi';
import { useLettersResource, type LettersActionResult } from './useLettersResource';

export type FriendsActionResult<T = void> = LettersActionResult<T, FriendsRefusal>;

const ADD_MARK = 'add';
const idMark = (id: string) => `id:${id}`;

const EMPTY_FRIENDS: LetterFriend[] = [];
const EMPTY_REQUESTS: LetterIncomingRequest[] = [];
const EMPTY_PROPOSALS: LetterFriendProposal[] = [];
const EMPTY_SENT: LetterSentRequest[] = [];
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

  const addFriend = useCallback(
    (input: { address: string; note?: string; confirmed?: boolean }) =>
      act(
        {
          dedupeKey: `add:${JSON.stringify({
            address: input.address,
            note: input.note ?? '',
            confirmed: input.confirmed === true,
          })}`,
          mark: ADD_MARK,
        },
        () => defaultFriendsClient.addFriend(input),
        (prev, entry) => ({ ...prev, available: true, sent: upsertById(prev.sent, entry) }),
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
    loaded: resource.loaded,
    loading: resource.loading,
    loadError: resource.loadError,
    adding: enabled && pendingMarks.has(ADD_MARK),
    isPending,
    refresh: resource.refresh,
    addFriend,
    answerRequest,
    answerProposal,
    withdrawSent,
    againSent,
    removeFriend,
  };
}

export type UseFriendsState = ReturnType<typeof useFriends>;
