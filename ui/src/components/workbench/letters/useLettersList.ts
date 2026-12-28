// The list of letters in pages, on `useLettersResource`: every refresh reads again what is shown, so a letter that
// came, went or moved to another box stands right at once and no page is ever shown twice.
import { useCallback, useEffect, useRef, useState } from 'react';

import { FriendsApiError, type FriendsRefusal } from './friendsApi';
import { getLetters, type LettersPage, type LettersQuery, type ListedLetter } from './lettersListApi';
import { useLettersResource } from './useLettersResource';

const NONE: ListedLetter[] = [];
/** A friend's letter, and how far one of ours got, have no event of their own: the open page asks its own computer. */
const AGAIN_MS = 15_000;
/** The longest search the server takes. */
export const LETTERS_SEARCH_MAX = 256;
const TYPING_MS = 250;

/** What was read: `pages` of them, unless the list ended before, and for which words. */
type Shown = LettersPage & { pages: number; words: string; cardGone?: boolean };

/** Mount one per tab and card (`key`), not per search: what one card or tab shows is never drawn under another. */
export function useLettersList({ tab, card, name, bot, like, q = '' }: LettersQuery) {
  // A pasted tab or line break is a space between two words.
  const search = q.replace(/[\s\p{Cc}]+/gu, ' ').trim().slice(0, LETTERS_SEARCH_MAX);
  const searchRef = useRef(search);
  const [wanted, setWanted] = useState(1);
  const wantedRef = useRef(wanted);
  const reading = useRef(0);
  const read = useCallback(
    async (signal?: AbortSignal): Promise<Shown> => {
      const letters: ListedLetter[] = [];
      let next: string | null = null;
      let pages = 0;
      let of: string | null;
      const words = searchRef.current;
      reading.current += 1;
      try {
        do {
          const answer: LettersPage = await getLetters({ tab, card, name, bot, like, q: words }, next, signal);
          if (!answer.available) return { ...answer, pages, words };
          letters.push(...answer.letters);
          next = answer.next;
          of = answer.of ?? null;
          pages += 1;
        } while (next && pages < wantedRef.current);
        return { available: true, letters, next, pages, words, of };
      } catch (err) {
        if ((card || like) && err instanceof FriendsApiError && err.refusal.error === 'changed') {
          return { available: true, letters: [], next: null, pages, words, cardGone: true };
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
    if (search) return; // No search by itself: one that finds nothing reads every letter there is.
    const timer = window.setInterval(() => {
      // Never into a read that is under way: a long list on a slow line would begin again and again.
      if (document.visibilityState === 'visible' && reading.current === 0) void refresh();
    }, AGAIN_MS);
    return () => window.clearInterval(timer);
  }, [refresh, search]);
  useEffect(() => {
    if (searchRef.current === search) return;
    // Another search begins at its own first page. What is shown stays until its answer is there; a read under way is given up.
    const timer = window.setTimeout(() => {
      searchRef.current = search;
      wantedRef.current = 1;
      setWanted(1);
      void refresh();
    }, TYPING_MS);
    return () => window.clearTimeout(timer);
  }, [refresh, search]);
  const shown = snapshot?.pages ?? 0;
  const more = useCallback(() => {
    // One page beyond what is there, however often it is tapped, and also after one that failed.
    wantedRef.current = shown + 1;
    setWanted(shown + 1);
    void refresh();
  }, [refresh, shown]);
  const hasMore = Boolean(snapshot?.next);
  const searched = snapshot?.words ?? '';

  return {
    rows: snapshot?.letters ?? NONE,
    hasMore,
    loadingMore: hasMore && wanted > shown && !refreshError,
    more,
    /** From a keystroke until the answer for these words is in, or has failed. */
    loading: resource.loading || (snapshot !== null && searched !== search && !refreshError),
    /** The words that `rows` were read for. */
    searched,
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
