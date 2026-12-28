// The list of threads in pages, and one open thread, both on `useLettersResource`: every refresh reads again what is shown,
// so a letter that came, went or moved to another box stands right at once and no thread is ever shown twice.
import { useCallback, useEffect, useRef, useState } from 'react';

import type { MailLetter, MailThread, MailThreadRow } from '../contacts/threads/threadsModel';
import { FriendsApiError, type FriendsRefusal } from './friendsApi';
import { getThread, getThreads, seenThread, type ThreadsPage, type ThreadsQuery } from './threadsApi';
import { useLettersResource } from './useLettersResource';

const NONE: MailThreadRow[] = [];
/** A friend's letter, and how far one of ours got, have no event of their own: the open page asks its own computer. */
const AGAIN_MS = 15_000;
/** The longest search the server takes. */
export const LETTERS_SEARCH_MAX = 256;
const TYPING_MS = 250;

/** Asks again while the page is looked at, and never into a read that is under way: on a slow line it would begin again and again. */
function useAgain(refresh: () => Promise<void>, reading: React.RefObject<number>, on: boolean) {
  useEffect(() => {
    if (!on) return;
    const timer = window.setInterval(() => {
      if (document.visibilityState === 'visible' && reading.current === 0) void refresh();
    }, AGAIN_MS);
    return () => window.clearInterval(timer);
  }, [on, reading, refresh]);
}

/** What was read: `pages` of them, unless the list ended before, and for which words. */
type Shown = ThreadsPage & { pages: number; words: string; cardGone?: boolean };

/** Mount one per tab and card (`key`), not per search: what one card or tab shows is never drawn under another. */
export function useThreads({ tab, card, name, bot, like, q = '' }: ThreadsQuery) {
  // A pasted tab or line break is a space between two words.
  const search = q.replace(/[\s\p{Cc}]+/gu, ' ').trim().slice(0, LETTERS_SEARCH_MAX);
  const searchRef = useRef(search);
  const [wanted, setWanted] = useState(1);
  const wantedRef = useRef(wanted);
  const reading = useRef(0);
  const read = useCallback(
    async (signal?: AbortSignal): Promise<Shown> => {
      // A thread that got a letter between two pages stands on both. The first one is the newer.
      const threads = new Map<string, MailThreadRow>();
      const words = searchRef.current;
      let more: string | null = null;
      let pages = 0;
      reading.current += 1;
      try {
        for (;;) {
          const answer: ThreadsPage = await getThreads({ tab, card, name, bot, like, q: words }, more, signal);
          if (!answer.available) return { ...answer, pages, words };
          for (const row of answer.threads) if (!threads.has(row.id)) threads.set(row.id, row);
          more = answer.more;
          pages += 1;
          if (!more || pages >= wantedRef.current) return { ...answer, threads: [...threads.values()], more, pages, words };
        }
      } catch (err) {
        if ((card || like) && err instanceof FriendsApiError && err.refusal.error === 'changed') {
          return { available: true, threads: [], more: null, strangers: true, of: null, pages, words, cardGone: true };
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
  // No search by itself: one that finds nothing reads every letter there is.
  useAgain(refresh, reading, !search);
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
  const hasMore = Boolean(snapshot?.more);
  const searched = snapshot?.words ?? '';

  return {
    threads: snapshot?.threads ?? NONE,
    strangers: snapshot?.strangers ?? tab === 'strangers',
    hasMore,
    loadingMore: hasMore && wanted > shown && !refreshError,
    more,
    /** From a keystroke until the answer for these words is in, or has failed. */
    loading: resource.loading || (snapshot !== null && searched !== search && !refreshError),
    /** The words that `threads` were read for. */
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

type Opened = { available: boolean; thread: MailThread | null; pages: number };

/** One thread, by any of its letters. Mount one per letter (`key`). */
export function useThread(letterId: string) {
  const [wanted, setWanted] = useState(1);
  const wantedRef = useRef(wanted);
  const reading = useRef(0);
  const read = useCallback(
    async (signal?: AbortSignal): Promise<Opened> => {
      reading.current += 1;
      try {
        const first = await getThread(letterId, null, signal);
        if (!first.available) return { ...first, thread: null, pages: 0 };
        let { earlier, letters } = first.thread;
        let pages = 1;
        while (earlier && pages < wantedRef.current) {
          const above = await getThread(letterId, earlier, signal);
          if (!above.available) break;
          const known = new Set(letters.map((letter: MailLetter) => letter.id));
          letters = [...above.thread.letters.filter((letter) => !known.has(letter.id)), ...letters];
          earlier = above.thread.earlier;
          pages += 1;
        }
        return { available: true, thread: { ...first.thread, letters, earlier }, pages };
      } catch (err) {
        // It was deleted, or it is not his to read any more.
        if (err instanceof FriendsApiError && err.refusal.error === 'changed') return { available: true, thread: null, pages: 0 };
        throw err;
      } finally {
        reading.current -= 1;
      }
    },
    [letterId],
  );
  const resource = useLettersResource<Opened, FriendsRefusal>({ read, event: 'friends' });
  const { act, refresh, refreshError, snapshot } = resource;
  useAgain(refresh, reading, true);
  const thread = snapshot?.thread ?? null;
  const shown = snapshot?.pages ?? 0;
  const more = useCallback(() => {
    wantedRef.current = shown + 1;
    setWanted(shown + 1);
    void refresh();
  }, [refresh, shown]);

  const look = useCallback(() => {
    if (reading.current === 0) void refresh();
  }, [refresh]);

  // It lies open before him: read up to the last one that came. Only while he looks at it, and once for each.
  const last = thread?.unread ? thread.last ?? null : null;
  const told = useRef<string | null>(null);
  useEffect(() => {
    if (!last || told.current === last || document.visibilityState !== 'visible') return;
    told.current = last;
    void act({ dedupeKey: `seen:${last}`, mark: 'seen' }, () => seenThread(last)).then((result) => {
      if (!result.ok && told.current === last) told.current = null;
    });
  }, [act, last, snapshot]);

  return {
    thread,
    gone: snapshot !== null && snapshot.available && !thread,
    loading: resource.loading,
    loadError: resource.loadError,
    loadingEarlier: Boolean(thread?.earlier) && wanted > shown && !refreshError,
    earlier: more,
    refresh,
    /** Whoever looks again and again (a file on its way) must not cut off a reading that is under way. */
    look,
  };
}
