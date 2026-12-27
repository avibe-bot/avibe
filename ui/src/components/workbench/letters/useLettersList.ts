// The list of letters in pages, on `useLettersResource`: every refresh reads again what is shown, so a letter that
// came, went or moved to another box stands right at once and no page is ever shown twice.
import { useCallback, useEffect, useRef, useState } from 'react';

import { FriendsApiError, type FriendsRefusal } from './friendsApi';
import { getLetters, type LettersPage, type LettersQuery, type ListedLetter } from './lettersListApi';
import { useLettersResource } from './useLettersResource';

const NONE: ListedLetter[] = [];
/** A friend's letter, and how far one of ours got, have no event of their own: the open page asks its own computer. */
const AGAIN_MS = 15_000;

/** Mount one per `query` (`key`): what one card or tab shows is never drawn under another. */
export function useLettersList({ tab, card, bot }: LettersQuery) {
  const pages = useRef(1);
  const [loadingMore, setLoadingMore] = useState(false);
  const read = useCallback(
    async (signal?: AbortSignal): Promise<LettersPage & { cardGone?: boolean }> => {
      const letters: ListedLetter[] = [];
      let next: string | null = null;
      for (let page = 0; page < pages.current; page += 1) {
        let answer: LettersPage;
        try {
          answer = await getLetters({ tab, card, bot }, next, signal);
        } catch (err) {
          if (card && err instanceof FriendsApiError && err.refusal.error === 'changed') {
            return { available: true, letters: [], next: null, cardGone: true };
          }
          throw err;
        }
        if (!answer.available) return answer;
        letters.push(...answer.letters);
        next = answer.next;
        if (!next) break;
      }
      return { available: true, letters, next };
    },
    [bot, card, tab],
  );
  const resource = useLettersResource<LettersPage & { cardGone?: boolean }, FriendsRefusal>({ read, event: 'friends' });
  const { refresh, snapshot } = resource;
  useEffect(() => {
    const timer = window.setInterval(() => {
      if (document.visibilityState === 'visible') void refresh();
    }, AGAIN_MS);
    return () => window.clearInterval(timer);
  }, [refresh]);
  const more = useCallback(async () => {
    pages.current += 1;
    setLoadingMore(true);
    try {
      await refresh();
    } finally {
      setLoadingMore(false);
    }
  }, [refresh]);

  return {
    rows: snapshot?.letters ?? NONE,
    hasMore: Boolean(snapshot?.next),
    loadingMore,
    more,
    loading: resource.loading,
    loadError: resource.loadError,
    refreshError: resource.refreshError,
    refresh,
    /** The card this list was narrowed to is no more. */
    cardGone: snapshot?.cardGone === true,
    /** This Avibe has no such box, or no letters at all. */
    reason: resource.reason,
  };
}
