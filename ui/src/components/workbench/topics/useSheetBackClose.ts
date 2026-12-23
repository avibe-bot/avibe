import { useEffect, useRef } from 'react';

import { useLatestRef } from '@/lib/useLatestRef';

const SHEET_HISTORY_KEY = '__avibeTopicSheet';
let sheetHistorySeq = 0;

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
 * is never undone).
 */
export function useSheetBackClose(open: boolean, onBackClose: () => void): void {
  const onBackCloseRef = useLatestRef(onBackClose);
  const pushedTokenRef = useRef<string | null>(null);
  const closedByPopRef = useRef(false);

  useEffect(() => {
    if (!open || typeof window === 'undefined' || typeof window.history?.pushState !== 'function') return;

    const token = `topic-sheet-${++sheetHistorySeq}`;
    const baseState =
      typeof window.history.state === 'object' && window.history.state !== null
        ? (window.history.state as Record<string, unknown>)
        : {};
    pushedTokenRef.current = token;
    closedByPopRef.current = false;

    try {
      window.history.pushState({ ...baseState, [SHEET_HISTORY_KEY]: token }, '', window.location.href);
    } catch {
      pushedTokenRef.current = null;
      return;
    }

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
          window.history.back();
        }
      }
    };
  }, [open, onBackCloseRef]);
}
