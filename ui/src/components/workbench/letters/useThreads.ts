// The list of threads in pages, and one open thread, both on `useLettersResource`: every refresh reads again what is shown,
// so a letter that came, went or moved to another box stands right at once.
import { useCallback, useEffect, useRef, useState } from 'react';

import { useLatestRef } from '@/lib/useLatestRef';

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
/** As many pages as the server takes in one question. */
const PAGES_MAX = 999;
const NAMED_PAGES = 5;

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

/** What was read: that many pages, and for which words. */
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
      const words = searchRef.current;
      const pages = wantedRef.current;
      reading.current += 1;
      try {
        return { ...(await getThreads({ tab, card, name, bot, like, q: words }, pages, signal)), pages, words };
      } catch (err) {
        if ((card || like) && err instanceof FriendsApiError && err.refusal.error === 'changed') {
          return { available: true, threads: [], more: false, strangers: true, of: null, pages, words, cardGone: true };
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
    wantedRef.current = Math.min(shown + 1, PAGES_MAX);
    setWanted(wantedRef.current);
    void refresh();
  }, [refresh, shown]);
  const hasMore = snapshot?.more === true;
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

/** What a hand does at a page it looks at. */
const HAND = ['pointerdown', 'pointermove', 'keydown', 'wheel', 'touchstart', 'scroll', 'focus'] as const;

const inSight = (letterId: string) => {
  const el = [...document.querySelectorAll<HTMLElement>('[data-letter]')].find((item) => item.dataset.letter === letterId);
  if (!el) return false;
  const box = el.getBoundingClientRect();
  if (box.height <= 0) return false;
  const pane = el.closest<HTMLElement>('[data-split-detail-scroll]');
  const paneBox = pane?.getBoundingClientRect();
  const clipTop = paneBox && paneBox.height > 0 ? Math.max(0, paneBox.top) : 0;
  const clipBottom = paneBox && paneBox.height > 0 ? Math.min(window.innerHeight, paneBox.bottom) : window.innerHeight;
  return box.top < clipBottom && box.bottom > clipTop;
};

/** The newest letter that came is seen when he opens the thread. One that comes while it lies open is not seen by that: only
 *  once he does something here and has it before his eyes. A window left open on a desk tells his phone nothing. */
function useSeen(loaded: boolean, last: string | null, seen: (letterId: string) => Promise<{ ok: boolean }>) {
  const seenRef = useLatestRef(seen);
  const told = useRef<string | null>(null);
  const opened = useRef(true);
  useEffect(() => {
    if (!loaded) return;
    // Opened is opened, also when nothing in it was new: whatever comes from now on comes while it lies open.
    const atOnce = opened.current;
    opened.current = false;
    if (!last) return;
    const tell = (anywhere: boolean) => {
      if (told.current === last || document.visibilityState !== 'visible' || !document.hasFocus() || !(anywhere || inSight(last))) return;
      told.current = last;
      void seenRef.current(last).then((result) => {
        if (!result.ok && told.current === last) told.current = null;
      });
    };
    const byHand = () => tell(false);
    if (atOnce) tell(true);
    for (const event of HAND) window.addEventListener(event, byHand, { capture: true, passive: true });
    return () => {
      for (const event of HAND) window.removeEventListener(event, byHand, { capture: true });
    };
  }, [last, loaded, seenRef]);
}

type Opened = { available: boolean; thread: MailThread | null; pages: number };

/** One thread, by any of its letters. Mount one per letter (`key`). `card`: one letter of it stands in a chat, where nobody reads
 *  the thread. So nothing counts as seen, and what changes there has an event. */
export function useThread(letterId: string, { card = false }: { card?: boolean } = {}) {
  const [wanted, setWanted] = useState(1);
  const wantedRef = useRef(wanted);
  const reading = useRef(0);
  const read = useCallback(
    async (signal?: AbortSignal): Promise<Opened> => {
      reading.current += 1;
      try {
        const first = await getThread(letterId, null, signal, card);
        if (!first.available) return { ...first, thread: null, pages: 0 };
        let { earlier, letters } = first.thread;
        let pages = 1;
        // A letter that something names (a quote in a chat) is looked for among the older ones too, so far as anybody scrolls. The
        // list names a thread by its oldest letter: that one is not meant.
        const missing = () => letterId !== first.thread.id && pages < NAMED_PAGES && !letters.some((letter: MailLetter) => letter.id === letterId);
        while (earlier && (pages < wantedRef.current || missing())) {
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
    [card, letterId],
  );
  const resource = useLettersResource<Opened, FriendsRefusal>({ read, event: 'friends' });
  const { act, refresh, refreshError, snapshot } = resource;
  const thread = snapshot?.thread ?? null;
  // The card in a chat is told of what changes, but not of how far a letter gets that goes to another Avibe.
  const far = card ? thread?.letters.find((letter: MailLetter) => letter.id === letterId)?.delivery : null;
  useAgain(refresh, reading, !card || far === 'waiting' || far === 'uncertain');
  const shown = snapshot?.pages ?? 0;
  const more = useCallback(() => {
    wantedRef.current = shown + 1;
    setWanted(shown + 1);
    void refresh();
  }, [refresh, shown]);

  const look = useCallback(() => {
    if (reading.current === 0) void refresh();
  }, [refresh]);

  useSeen(thread !== null, thread?.unread && !card ? thread.last ?? null : null, (id) => act({ dedupeKey: `seen:${id}`, mark: 'seen' }, () => seenThread(id)));

  return {
    thread,
    gone: snapshot !== null && snapshot.available && !thread,
    loading: resource.loading,
    loadError: resource.loadError,
    refreshError,
    /** This Avibe has no letters for him (any more), and why. */
    reason: resource.reason,
    loadingEarlier: Boolean(thread?.earlier) && wanted > shown && !refreshError,
    earlier: more,
    refresh,
    /** Whoever looks again and again (a file on its way) must not cut off a reading that is under way. */
    look,
  };
}
