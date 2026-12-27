// Shared window-level dragging state for every drag handle (styles: index.css).
// One attribute (`data-drag-handle`) gives the open hand on any enabled handle;
// one attribute on `<html>` (`data-dragging`) gives the closed hand across the
// whole window and blocks text selection until the drag ends.
import { useCallback, useEffect, useRef } from 'react';

import { useLatestRef } from './useLatestRef';

/** Marks a drag handle whose cursor is governed by the single rule in index.css. */
export const DRAG_HANDLE_ATTRIBUTE = 'data-drag-handle';
/** Value for hold-to-drag handles (TouchSensor delay): a quick swipe scrolls or pulls a sheet,
 *  while a resting finger picks up the row and sets `data-dragging`. */
export const DRAG_HANDLE_HOLD = 'hold';
/** Set on `<html>` while any drag is in flight (styles: index.css). */
export const DRAGGING_ATTRIBUTE = 'data-dragging';

const activeDrags = new Set<() => void>();

/**
 * Mark a drag in flight on `document.documentElement`. Returns an idempotent
 * release function. Also releases (and invokes `onLost`) when the window loses
 * focus, the document becomes hidden, or the browser cancels the pointer/touch.
 */
export function beginWindowDrag(onLost?: () => void): () => void {
  if (typeof document === 'undefined' || typeof window === 'undefined') {
    return () => {};
  }
  const root = document.documentElement;
  const listening = new AbortController();

  const release = () => {
    if (!activeDrags.delete(release)) return;
    listening.abort();
    if (activeDrags.size === 0) {
      root.removeAttribute(DRAGGING_ATTRIBUTE);
    }
  };

  const lost = () => {
    if (!activeDrags.has(release)) return;
    release();
    onLost?.();
  };

  activeDrags.add(release);
  root.setAttribute(DRAGGING_ATTRIBUTE, '');

  // Non-capture `blur` on `window` fires only when the window itself loses focus.
  window.addEventListener('blur', lost, { signal: listening.signal });
  document.addEventListener(
    'visibilitychange',
    () => {
      if (document.hidden) lost();
    },
    { signal: listening.signal },
  );
  window.addEventListener('pointercancel', lost, { capture: true, signal: listening.signal });
  window.addEventListener('touchcancel', lost, { capture: true, signal: listening.signal });

  return release;
}

/**
 * Ask any active `@dnd-kit/core` sensor to cancel its drag. Both `AbstractPointerSensor`
 * and `KeyboardSensor` register a `visibilitychange` cancel listener on `window` (whereas
 * browsers dispatch real `visibilitychange` on `document`, without bubbling), so a
 * non-bubbling event on `window` cancels the sensor cleanly without triggering Escape
 * handlers or `document` visibility listeners.
 */
export function cancelActiveDndKitDrag(): void {
  if (typeof window === 'undefined') return;
  window.dispatchEvent(new Event('visibilitychange'));
}

/**
 * Manages the root `data-dragging` attribute for one drag surface, ensuring
 * cleanup on drop, cancel, unmount, and window pointer/focus loss.
 */
export function useWindowDragCursor(onLost?: () => void) {
  const onLostRef = useLatestRef(onLost);
  const releaseRef = useRef<(() => void) | null>(null);
  const activeRef = useRef(false);

  const end = useCallback(() => {
    activeRef.current = false;
    const release = releaseRef.current;
    releaseRef.current = null;
    release?.();
  }, []);

  const start = useCallback(() => {
    end();
    activeRef.current = true;
    releaseRef.current = beginWindowDrag(() => {
      activeRef.current = false;
      releaseRef.current = null;
      onLostRef.current?.();
    });
  }, [end, onLostRef]);

  useEffect(() => () => end(), [end]);

  return { start, end, activeRef };
}
