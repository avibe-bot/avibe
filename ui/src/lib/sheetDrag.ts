// Drag a phone sheet down to dismiss it (docs/plans/web-ui-motion.md M6; ui/design: motion/sheets/phone-drag).
// The sheet follows the finger 1:1, with resistance above its resting place. Let go, it dismisses when
// pulled past 30% of its height or moving down faster than 500 px/s, leaving at the finger's speed; any
// other release springs it back on `spring-snappy`. A drag starts from anywhere on the sheet that is not
// scrolled: its handle and header at once, its content once that is scrolled to the top. The finger is
// followed from refs, writing the transform directly; nothing renders per frame.
//
// The dismissal itself is the sheet's closing animation (`motion-sheet-sink` in index.css), which starts
// from where the finger left the sheet (`--sheet-drag`) and takes the finger's speed
// (`--sheet-exit-duration`, `--sheet-exit-ease`).
import { useLayoutEffect } from 'react';

import { DRAG_HANDLE_ATTRIBUTE, DRAG_HANDLE_HOLD, DRAGGING_ATTRIBUTE } from './dragCursor';
import { canAnimate, motionTiming, prefersReducedMotion, readMotionMs, readMotionToken, releaseVelocity, springTiming, trackGesture, type GestureSample } from './motion';
import { useLatestRef } from './useLatestRef';

/** Past this share of its height, a released sheet dismisses. */
export const DISMISS_FRACTION = 0.3;
/** Faster than this downwards (px/ms, 500 px/s), a released sheet dismisses wherever it is. */
export const DISMISS_VELOCITY = 0.5;
/** How far the finger travels before the gesture is read as a drag or as something else. */
const SLOP = 6;
/** How `ease-enter` starts: its first control point's rise over run, the speed it leaves at (×distance/duration). */
const ENTER_INITIAL_SLOPE = 1 / 0.22;

/** Where a drag of `dy` px puts the sheet: with the finger downwards, against a resistance upwards. */
export function dragOffset(dy: number): number {
  if (dy >= 0) return dy;
  // Resistance: the further up, the less it gives, never more than about 24 px.
  return -24 * (1 - Math.exp(dy / 80));
}

/** Whether a sheet let go at `offset` px down (of `height`) moving at `velocity` px/ms dismisses. */
export function releaseDismisses(offset: number, height: number, velocity: number): boolean {
  if (offset <= 0) return false;
  return offset > height * DISMISS_FRACTION || velocity > DISMISS_VELOCITY;
}

/** How a dismissed sheet leaves from `offset` px down: at the finger's speed when it was flicked (the
 *  `enter` curve leaves at its start speed and settles), otherwise as a sheet closes (`base`, `exit`). */
export function exitTiming(offset: number, height: number, velocity: number): { duration: number; easing: string } {
  const close = motionTiming('base', 'exit');
  if (velocity <= DISMISS_VELOCITY) return close;
  const fast = readMotionMs('--motion-duration-fast');
  const distance = Math.max(0, height - offset);
  const duration = Math.min(close.duration, Math.max(fast, (ENTER_INITIAL_SLOPE * distance) / velocity));
  return { duration, easing: readMotionToken('--motion-ease-enter') || 'ease-out' };
}

/** Where a drag that dismissed the sheet hands its place and speed to the closing animation. */
const EXIT_PROPERTIES = ['--sheet-drag', '--sheet-exit-duration', '--sheet-exit-ease'];

/** Inputs and editors keep their own touch (selecting, scrolling a field). */
const OWN_TOUCH = 'input, textarea, select, [contenteditable=""], [contenteditable="true"], [data-sheet-no-drag]';
/** Hold-to-drag handles share touches with the sheet until a resting finger activates `data-dragging`. */
const HOLD_HANDLE = `[${DRAG_HANDLE_ATTRIBUTE}="${DRAG_HANDLE_HOLD}"]`;

/** Whether a `touch-action` leaves vertical moves to the browser, and so not to a gesture of the page's own
 *  (an image stage that pans and zooms, a drag handle: `none`). */
const browserPansVertically = (touchAction: string) =>
  touchAction === '' || touchAction === 'auto' || touchAction === 'manipulation' || touchAction.includes('pan-y');

/** Whether a touch at `target` inside `sheet` may drag it: `both` ways where nothing scrolls under it,
 *  only `down` from a scroller at its top, and `none` from a scroller scrolled down, from a field, or from
 *  anything that handles its own touch: a stage that pans (its `touch-action`), an active drag, or an
 *  immediate drag handle (its `grab` cursor). Hold-to-drag handles (`data-drag-handle="hold"`) and their
 *  descendants (which inherit `grab` / `:active` `grabbing`) share the touch: a quick swipe scrolls or
 *  pulls the sheet, while a resting finger activates `data-dragging` and hands off from sheet drag. */
function dragAllowance(target: Element, sheet: HTMLElement): 'both' | 'down' | 'none' {
  if (document.documentElement.hasAttribute(DRAGGING_ATTRIBUTE)) return 'none';
  if (target.closest(OWN_TOUCH)) return 'none';
  const holdHandle = target.closest(HOLD_HANDLE);
  let allowance: 'both' | 'down' = 'both';
  for (let node: Element | null = target; node && sheet.contains(node); node = node.parentElement) {
    if (!(node instanceof HTMLElement)) continue;
    const style = getComputedStyle(node);
    if (!browserPansVertically(style.touchAction)) return 'none';
    const inHoldHandle = holdHandle !== null && holdHandle.contains(node);
    if (!inHoldHandle && (style.cursor === 'grab' || style.cursor === 'grabbing')) return 'none';
    if (node.scrollHeight <= node.clientHeight + 1) continue;
    if (style.overflowY !== 'auto' && style.overflowY !== 'scroll') continue;
    if (node.scrollTop > 0) return 'none';
    allowance = 'down';
  }
  return allowance;
}

/**
 * Lets the phone `sheet` be dragged down to dismiss it while `enabled`. `onDismiss` closes it, and the
 * sheet's closing animation carries it the rest of the way; a sheet its owner keeps open springs back.
 */
export function useSheetDrag(sheet: HTMLElement | null, { enabled, onDismiss }: { enabled: boolean; onDismiss: () => void }) {
  // The newest close, read when the finger lets go: an owner re-rendering mid-drag (a status poll) must not
  // restart the listeners and drop the gesture.
  const dismissRef = useLatestRef(onDismiss);
  // Before paint, so a sheet reopened while it was still leaving (the Apps drawer keeps its element) never
  // shows where its last drag left it.
  useLayoutEffect(() => {
    if (!enabled || !sheet) return;
    type Gesture = { id: number; startX: number; startY: number; allowance: 'both' | 'down'; dragging: boolean; offset: number; samples: GestureSample[] };
    let gesture: Gesture | null = null;
    let settle: Animation | null = null;
    let check = 0;

    const touchOf = (event: TouchEvent, id: number) => [...event.changedTouches].find((touch) => touch.identifier === id);
    // The offset rides on `translate`, adding to any transform the sheet is placed with.
    const place = (offset: number) => {
      if (offset === 0) sheet.style.removeProperty('translate');
      else sheet.style.setProperty('translate', `0 ${offset}px`);
    };
    // A drag that dismissed the sheet stays on it through the closing animation; open again, it starts
    // at rest.
    place(0);
    for (const name of EXIT_PROPERTIES) sheet.style.removeProperty(name);

    const springBack = (from: number) => {
      place(0);
      if (from === 0 || prefersReducedMotion() || !canAnimate(sheet)) return;
      settle = sheet.animate([{ translate: `0 ${from}px` }, { translate: '0 0' }], springTiming('snappy'));
    };

    const onStart = (event: TouchEvent) => {
      if (gesture || event.touches.length !== 1 || !(event.target instanceof Element)) return;
      const allowance = dragAllowance(event.target, sheet);
      if (allowance === 'none') return;
      const touch = event.touches[0]!;
      settle?.cancel();
      settle = null;
      gesture = { id: touch.identifier, startX: touch.clientX, startY: touch.clientY, allowance, dragging: false, offset: 0, samples: [] };
    };

    const onMove = (event: TouchEvent) => {
      if (!gesture) return;
      // A hold-to-drag handle activated while the finger rested: yield to the row drag.
      if (document.documentElement.hasAttribute(DRAGGING_ATTRIBUTE)) {
        if (gesture.dragging) {
          place(0);
          sheet.style.removeProperty('will-change');
        }
        gesture = null;
        return;
      }
      const touch = touchOf(event, gesture.id);
      if (!touch) return;
      const dx = touch.clientX - gesture.startX;
      const dy = touch.clientY - gesture.startY;
      if (!gesture.dragging) {
        // Sideways, or upwards in content that scrolls: not a drag of the sheet.
        if (Math.abs(dx) > Math.abs(dy) || (dy < 0 && gesture.allowance === 'down')) {
          if (Math.max(Math.abs(dx), Math.abs(dy)) >= SLOP) gesture = null;
          return;
        }
        if (dy === 0) return;
        // Claimed from its first move: WebKit decides on the first touchmove whether a touch scrolls,
        // and content at its top would rubber-band under the sheet.
        if (event.cancelable) event.preventDefault();
        if (Math.abs(dy) < SLOP) return;
        gesture.dragging = true;
        gesture.startY = touch.clientY;
        sheet.style.setProperty('will-change', 'translate');
      }
      // The sheet, not the page or its content, moves under the finger.
      if (event.cancelable) event.preventDefault();
      gesture.offset = dragOffset(touch.clientY - gesture.startY);
      trackGesture(gesture.samples, { t: event.timeStamp, at: touch.clientY });
      place(gesture.offset);
    };

    const onEnd = (event: TouchEvent) => {
      if (!gesture || !touchOf(event, gesture.id)) return;
      const ended = gesture;
      gesture = null;
      if (!ended.dragging) return;
      sheet.style.removeProperty('will-change');
      if (document.documentElement.hasAttribute(DRAGGING_ATTRIBUTE)) {
        place(0);
        return;
      }
      const velocity = releaseVelocity(ended.samples, event.timeStamp);
      const height = sheet.getBoundingClientRect().height;
      if (event.type === 'touchend' && releaseDismisses(ended.offset, height, velocity)) {
        const timing = exitTiming(ended.offset, height, velocity);
        sheet.style.setProperty('--sheet-drag', `${ended.offset}px`);
        sheet.style.setProperty('--sheet-exit-duration', `${Math.round(timing.duration)}ms`);
        sheet.style.setProperty('--sheet-exit-ease', timing.easing);
        dismissRef.current();
        // An owner that keeps the sheet open (a form that will not lose its edits) gets it back.
        check = requestAnimationFrame(() => {
          if (sheet.dataset.state === 'closed') return;
          for (const name of EXIT_PROPERTIES) sheet.style.removeProperty(name);
          springBack(ended.offset);
        });
        return;
      }
      springBack(ended.offset);
    };

    sheet.addEventListener('touchstart', onStart, { passive: true });
    sheet.addEventListener('touchmove', onMove, { passive: false });
    sheet.addEventListener('touchend', onEnd);
    sheet.addEventListener('touchcancel', onEnd);
    return () => {
      // Gone mid-drag (the sheet unmounted, or dragging turned off): leave it where it rests.
      if (gesture?.dragging) {
        place(0);
        sheet.style.removeProperty('will-change');
      }
      sheet.removeEventListener('touchstart', onStart);
      sheet.removeEventListener('touchmove', onMove);
      sheet.removeEventListener('touchend', onEnd);
      sheet.removeEventListener('touchcancel', onEnd);
      settle?.cancel();
      cancelAnimationFrame(check);
    };
  }, [sheet, enabled, dismissRef]);
}
