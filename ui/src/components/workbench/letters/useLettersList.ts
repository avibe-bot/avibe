// The list of letters in pages, on `useLettersResource`: every refresh reads again what is shown, so a letter that
// came, went or moved to another box stands right at once and no page is ever shown twice.
import { useCallback, useEffect, useRef, useState } from 'react';

import { FriendsApiError, type FriendsRefusal } from './friendsApi';
import { getLetters, type LettersPage, type LettersQuery, type ListedLetter } from './lettersListApi';
import { useLettersResource } from './useLettersResource';

const NONE: ListedLetter[] = [];
/** A friend's letter, and how far one of ours got, have no event of their own: the open page asks its own computer. */
const AGAIN_MS = 15_000;

/** What was read: `pages` of them, unless the list ended before. */
type Shown = LettersPage & { pages: number; cardGone?: boolean };

/** Mount one per `query` (`key`): what one card or tab shows is never drawn under another. */
export function useLettersList({ tab, card, name, bot, like }: LettersQuery) {
  const [wanted, setWanted] = useState(1);
  const wantedRef = useRef(wanted);
  const reading = useRef(0);
  const read = useCallback(
    async (signal?: AbortSignal): Promise<Shown> => {
      const letters: ListedLetter[] = [];
      let next: string | null = null;
      let pages = 0;
      let of: string | null;
      reading.current += 1;
      try {
        do {
          const answer: LettersPage = await getLetters({ tab, card, name, bot, like }, next, signal);
          if (!answer.available) return { ...answer, pages };
          letters.push(...answer.letters);
          next = answer.next;
          of = answer.of ?? null;
          pages += 1;
        } while (next && pages < wantedRef.current);
        return { available: true, letters, next, pages, of };
      } catch (err) {
        if ((card || like) && err instanceof FriendsApiError && err.refusal.error === 'changed') {
          return { available: true, letters: [], next: null, pages, cardGone: true };
        }
        throw err;
      } finally {
        reading.current -= 1;
      }
    },
    [bot, card, like, name, tab],
  );
  const resource = useLettersResource<Shown, FriendsRefusal>({ read, event: 'friends' });
  const { refresh, refreshError, snapshot } = resource;
  useEffect(() => {
    const timer = window.setInterval(() => {
      // Never into a read that is under way: a long list on a slow line would begin again and again.
      if (document.visibilityState === 'visible' && reading.current === 0) void refresh();
    }, AGAIN_MS);
    return () => window.clearInterval(timer);
  }, [refresh]);
  const shown = snapshot?.pages ?? 0;
  const more = useCallback(() => {
    // One page beyond what is there, however often it is tapped, and also after one that failed.
    wantedRef.current = shown + 1;
    setWanted(shown + 1);
    void refresh();
  }, [refresh, shown]);
  const hasMore = Boolean(snapshot?.next);

  return {
    rows: snapshot?.letters ?? NONE,
    hasMore,
    loadingMore: hasMore && wanted > shown && !refreshError,
    more,
    loading: resource.loading,
    loadError: resource.loadError,
    refreshError,
    refresh,
    of: snapshot?.of ?? null,
    /** The card, or the letter, this list was narrowed by is no more. */
    cardGone: snapshot?.cardGone === true,
    /** This Avibe has no such box, or no letters at all. */
    reason: resource.reason,
  };
}
