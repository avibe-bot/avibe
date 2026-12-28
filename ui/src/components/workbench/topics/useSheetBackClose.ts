import { useEffect, useRef } from 'react';

import { useLatestRef } from '@/lib/useLatestRef';

const SHEET_HISTORY_KEY = '__avibeTopicSheet';
let sheetHistorySeq = 0;

// Deferred rewind state so React StrictMode's synchronous setup -> cleanup -> setup
// replay adopts the already-pushed history entry instead of scheduling a stray
// `history.back()` that would race and close the just-opened sheet.
let pendingRewind: { token: string; timer: ReturnType<typeof setTimeout> } | null = null;
// Capture-phase absorber for our own programmatic `history.back()` rewind so React
// Router's bubble-phase `popstate` handler never sees a 0-delta pop and never trips
// `UnsavedChangesProvider` (which would prompt or call `history.go(0)`).
let activeRewindAbsorber: (() => void) | null = null;
// Currently open sheet token (if any). If another route was pushed on top of an
// open sheet and the user later presses Back onto that orphaned sheet entry, we
// skip straight past it so no extra Back press is needed.
let activeOpenToken: string | null = null;
let orphanListenerInstalled = false;

function ensureOrphanSheetSkipper(): void {
  if (orphanListenerInstalled || typeof window === 'undefined') return;
  orphanListenerInstalled = true;
  window.addEventListener(
    'popstate',
    (event: PopStateEvent) => {
      const token = readSheetToken(window.history.state);
      if (!token) return;
      if (token === activeOpenToken || token === pendingRewind?.token) return;
      event.stopImmediatePropagation();
      window.history.back();
    },
    true,
  );
}

// From the start, not from the first sheet: a page the phone loaded again on the chat has the
// entry a sheet left behind in its history, and no sheet of its own yet.
ensureOrphanSheetSkipper();

function readSheetToken(state: unknown): string | null {
  if (typeof state !== 'object' || state === null) return null;
  const value = (state as Record<string, unknown>)[SHEET_HISTORY_KEY];
  return typeof value === 'string' ? value : null;
}

function pushSheetToken(token: string): boolean {
  const baseState =
    typeof window.history.state === 'object' && window.history.state !== null
      ? (window.history.state as Record<string, unknown>)
      : {};
  try {
    window.history.pushState({ ...baseState, [SHEET_HISTORY_KEY]: token }, '', window.location.href);
    return true;
  } catch {
    return false;
  }
}

function rewindSheetEntry(rewindToken: string): void {
  if (readSheetToken(window.history.state) !== rewindToken) return;
  activeRewindAbsorber?.();
  let cleaned = false;
  const cleanupAbsorber = () => {
    if (cleaned) return;
    cleaned = true;
    window.removeEventListener('popstate', absorbRewindPop, true);
    if (activeRewindAbsorber === cleanupAbsorber) activeRewindAbsorber = null;
  };
  const absorbRewindPop = (event: PopStateEvent) => {
    // Only absorb the pop that unwound our token (leaving us on the prior entry).
    if (readSheetToken(window.history.state) === rewindToken) return;
    event.stopImmediatePropagation();
    cleanupAbsorber();
  };
  activeRewindAbsorber = cleanupAbsorber;
  window.addEventListener('popstate', absorbRewindPop, true);
  // Fallback cleanup if the browser suppresses popstate (e.g., mocked history.back).
  setTimeout(cleanupAbsorber, 500);
  window.history.back();
}

/**
 * Lets the browser's Back button close an open sheet instead of leaving the page.
 *
 * - Pushes one history entry at the current URL when `open` rises.
 * - Handles `popstate` in the capture phase and calls `stopImmediatePropagation()`
 *   for both the user's Back and our programmatic rewind, so React Router never
 *   runs its bubble-phase `popstate` handler (preventing `UnsavedChangesProvider`
 *   prompts or `history.go(0)` reloads).
 * - If `onBackClose` returns `false` (for example, a move request is in flight),
 *   re-pushes the sheet's entry so a later Back still closes the sheet rather than
 *   leaving the page.
 * - Safe under React StrictMode effect replay.
 */
export function useSheetBackClose(open: boolean, onBackClose: () => boolean | void): void {
  const onBackCloseRef = useLatestRef(onBackClose);
  const pushedTokenRef = useRef<string | null>(null);
  const closedByPopRef = useRef(false);

  useEffect(() => {
    if (!open || typeof window === 'undefined' || typeof window.history?.pushState !== 'function') return;
    ensureOrphanSheetSkipper();

    let token: string;
    if (pendingRewind && readSheetToken(window.history.state) === pendingRewind.token) {
      clearTimeout(pendingRewind.timer);
      token = pendingRewind.token;
      pendingRewind = null;
    } else {
      token = `topic-sheet-${++sheetHistorySeq}`;
      if (!pushSheetToken(token)) {
        pushedTokenRef.current = null;
        return;
      }
    }

    activeOpenToken = token;
    pushedTokenRef.current = token;
    closedByPopRef.current = false;

    const handlePopState = (event: PopStateEvent) => {
      if (pushedTokenRef.current !== token) return;
      if (readSheetToken(window.history.state) === token) return;
      // Swallow the pop in capture phase so React Router and UnsavedChangesProvider
      // never interpret our sheet's synthetic Back as a route transition.
      event.stopImmediatePropagation();
      const closed = onBackCloseRef.current();
      if (closed === false) {
        // Busy (e.g. move in flight): restore the sheet's history entry so the next
        // Back (such as dismissing a subsequent shared-Project confirm) still closes
        // the sheet instead of leaving the page.
        pushSheetToken(token);
        return;
      }
      closedByPopRef.current = true;
      pushedTokenRef.current = null;
      if (activeOpenToken === token) activeOpenToken = null;
    };

    window.addEventListener('popstate', handlePopState, true);
    return () => {
      window.removeEventListener('popstate', handlePopState, true);
      if (activeOpenToken === token) activeOpenToken = null;
      if (!closedByPopRef.current && pushedTokenRef.current === token) {
        pushedTokenRef.current = null;
        if (readSheetToken(window.history.state) === token) {
          if (pendingRewind) {
            clearTimeout(pendingRewind.timer);
          }
          const rewindToken = token;
          const timer = setTimeout(() => {
            if (pendingRewind?.token === rewindToken) {
              pendingRewind = null;
            }
            rewindSheetEntry(rewindToken);
          }, 0);
          pendingRewind = { token: rewindToken, timer };
        }
      }
    };
  }, [open, onBackCloseRef]);
}
