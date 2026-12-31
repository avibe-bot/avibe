import { useCallback, useEffect, useRef, type MouseEvent, type PointerEvent } from 'react';

import { selectNothingWhileHeld } from '@/lib/fingerHold';
import { useLatestRef } from '@/lib/useLatestRef';

import { wasSwipeDismissedPointer, type CardSwipeHandle } from '../useCardSwipe';
import { swallowClickAfterLongPress } from './longPressGuard';
import { TOPIC_LONG_PRESS_MS } from './topicMenuTypes';

/** Pointer travel threshold (px) that cancels a pending long press (scroll/drag). */
const LONG_PRESS_MOVE_TOLERANCE_PX = 8;

export function isCoarseTouchDevice(): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return false;
  return Boolean(
    window.matchMedia('(pointer: coarse)')?.matches ||
    window.matchMedia('(hover: none)')?.matches,
  );
}

export type RowLongPressSwipe = Pick<CardSwipeHandle, 'open' | 'dragging' | 'isOpenNow' | 'cancel'>;

export interface RowLongPressOptions {
  /** Opens the row's menu once the hold completes. */
  onLongPress: () => void;
  /** Whether long press is currently allowed (default `true`). */
  enabled?: boolean;
  /** Which pointer types may start a hold: `'touch'` (default) or `'any'` (primary button + touch). */
  pointer?: 'touch' | 'any';
  /** The row's `useCardSwipe` handle, so an open/dragging/dismissed swipe and a hold never collide. */
  swipe?: RowLongPressSwipe;
}

/**
 * Shared long-press gesture for list rows (phone topics, sidebar topics, to-dos).
 * Bundles everything a row must not forget: `selectNothingWhileHeld`, 8 px travel
 * tolerance, capture-phase scroll cancellation, swipe coordination, selection clearing,
 * `swallowClickAfterLongPress` (disarmed on unmount), and double-fire suppression for
 * trailing `click` / `contextmenu` events.
 */
export function useRowLongPress({
  onLongPress,
  enabled = true,
  pointer = 'touch',
  swipe,
}: RowLongPressOptions) {
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const startRef = useRef<{ x: number; y: number } | null>(null);
  const longPressFiredRef = useRef(false);
  const contextMenuSuppressedRef = useRef(false);
  const scrollCleanupRef = useRef<(() => void) | null>(null);
  const clickSwallowCleanupRef = useRef<(() => void) | null>(null);
  const onLongPressRef = useLatestRef(onLongPress);
  const swipeRef = useLatestRef(swipe);

  const cancel = useCallback(() => {
    if (timerRef.current !== null) {
      clearTimeout(timerRef.current);
      timerRef.current = null;
    }
    startRef.current = null;
    scrollCleanupRef.current?.();
    scrollCleanupRef.current = null;
  }, []);

  const swipeDragging = swipe?.dragging ?? false;
  const swipeOpen = swipe?.open ?? false;
  useEffect(() => {
    if (!enabled || swipeDragging || swipeOpen) {
      cancel();
    }
  }, [cancel, enabled, swipeDragging, swipeOpen]);

  useEffect(
    () => () => {
      cancel();
      clickSwallowCleanupRef.current?.();
      clickSwallowCleanupRef.current = null;
    },
    [cancel],
  );

  const onPointerDown = (event: PointerEvent<HTMLElement>) => {
    // Always clear a prior long-press mark before any early return, so a subsequent
    // mouse click or right-click is never blocked by an earlier touch hold.
    longPressFiredRef.current = false;
    contextMenuSuppressedRef.current = false;
    if (!enabled) return;
    if (swipeRef.current?.isOpenNow() || wasSwipeDismissedPointer(event.pointerId)) return;
    if (event.button !== 0 && event.button !== undefined) return;
    if (pointer === 'touch') {
      const isTouch =
        event.pointerType === 'touch' ||
        (event.pointerType !== 'mouse' && isCoarseTouchDevice());
      if (!isTouch) return;
    }

    cancel();
    startRef.current = { x: event.clientX, y: event.clientY };
    selectNothingWhileHeld(event);

    const onAnyScroll = () => cancel();
    window.addEventListener('scroll', onAnyScroll, { capture: true, passive: true });
    scrollCleanupRef.current = () => {
      window.removeEventListener('scroll', onAnyScroll, { capture: true });
    };

    timerRef.current = setTimeout(() => {
      cancel();
      clickSwallowCleanupRef.current?.();
      longPressFiredRef.current = true;
      contextMenuSuppressedRef.current = true;
      swipeRef.current?.cancel();
      clickSwallowCleanupRef.current = swallowClickAfterLongPress(() => {
        contextMenuSuppressedRef.current = false;
      });
      try {
        window.getSelection?.()?.removeAllRanges?.();
      } catch {
        // Ignore selection clearing errors in restricted environments.
      }
      onLongPressRef.current();
    }, TOPIC_LONG_PRESS_MS);
  };

  const onPointerMove = (event: PointerEvent<HTMLElement>) => {
    const start = startRef.current;
    if (!start) return;
    if (Math.hypot(event.clientX - start.x, event.clientY - start.y) > LONG_PRESS_MOVE_TOLERANCE_PX) {
      cancel();
    }
  };

  const consumeClick = (event: MouseEvent<HTMLElement>): boolean => {
    if (!longPressFiredRef.current) return false;
    longPressFiredRef.current = false;
    event.preventDefault();
    event.stopPropagation();
    return true;
  };

  const shouldIgnoreContextMenu = (): boolean =>
    contextMenuSuppressedRef.current || timerRef.current !== null;

  return {
    handlers: {
      onPointerDown,
      onPointerMove,
      onPointerUp: cancel,
      onPointerCancel: cancel,
    },
    consumeClick,
    shouldIgnoreContextMenu,
  };
}
