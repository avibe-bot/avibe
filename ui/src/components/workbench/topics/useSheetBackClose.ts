import { useEffect, useRef } from 'react';

import { useLatestRef } from '@/lib/useLatestRef';

const SHEET_HISTORY_KEY = '__avibeTopicSheet';
let sheetHistorySeq = 0;

// Deferred rewind state so React StrictMode's synchronous setup -> cleanup -> setup
// replay adopts the already-pushed history entry instead of scheduling a stray
// `history.back()` that would race and close the just-opened sheet.
let pendingRewind: { token: string; timer: ReturnType<typeof setTimeout> } | null = null;

function readSheetToken(state: unknown): string | null {
  if (typeof state !== 'object' || state === null) return null;
  const value = (state as Record<string, unknown>)[SHEET_HISTORY_KEY];
  return typeof value === 'string' ? value : null;
}

/**
 * Lets the browser's Back button close an open sheet instead of leaving the page.
 *
 * Pushes one history entry at the current URL when `open` rises, closes on `popstate`
 * when that entry is popped, and rewinds the synthetic entry on normal dismissal
 * only while it is still the top entry (so a real route navigation made while closing
 * is never undone). Safe under React StrictMode effect replay.
 */
export function useSheetBackClose(open: boolean, onBackClose: () => void): void {
  const onBackCloseRef = useLatestRef(onBackClose);
  const pushedTokenRef = useRef<string | null>(null);
  const closedByPopRef = useRef(false);

  useEffect(() => {
    if (!open || typeof window === 'undefined' || typeof window.history?.pushState !== 'function') return;

    let token: string;
    if (pendingRewind && readSheetToken(window.history.state) === pendingRewind.token) {
      clearTimeout(pendingRewind.timer);
      token = pendingRewind.token;
      pendingRewind = null;
    } else {
      token = `topic-sheet-${++sheetHistorySeq}`;
      const baseState =
        typeof window.history.state === 'object' && window.history.state !== null
          ? (window.history.state as Record<string, unknown>)
          : {};
      try {
        window.history.pushState({ ...baseState, [SHEET_HISTORY_KEY]: token }, '', window.location.href);
      } catch {
        pushedTokenRef.current = null;
        return;
      }
    }

    pushedTokenRef.current = token;
    closedByPopRef.current = false;

    const handlePopState = () => {
      if (pushedTokenRef.current !== token) return;
      if (readSheetToken(window.history.state) === token) return;
      closedByPopRef.current = true;
      pushedTokenRef.current = null;
      onBackCloseRef.current();
    };

    window.addEventListener('popstate', handlePopState);
    return () => {
      window.removeEventListener('popstate', handlePopState);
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
            if (readSheetToken(window.history.state) === rewindToken) {
              window.history.back();
            }
          }, 0);
          pendingRewind = { token: rewindToken, timer };
        }
      }
    };
  }, [open, onBackCloseRef]);
}
