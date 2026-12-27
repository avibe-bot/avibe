import { useCallback, useEffect, useRef, useState, type MouseEvent, type PointerEvent, type RefObject } from 'react';

import { releaseFingerHold } from '../../lib/fingerHold';
import { canAnimate, prefersReducedMotion, releaseVelocity, springTiming, trackGesture, type GestureSample } from '../../lib/motion';
import { useLatestRef } from '../../lib/useLatestRef';

// A finger swipes a row sideways:
// - `commit` (Inbox rows, ui/design: motion/inbox/phone-swipe-*): the card follows the finger and
//   the side it uncovers fills once letting go would commit it (past 30% of the card's width, or
//   flicked that way). Letting go commits and returns the card to rest; any other release springs back.
// - `open` (topic rows, ui/design: topics/swipe/*): pulling toward an enabled side uncovers a button
//   of a given `width` and stays open once released past half that width or flicked that way; pulling
//   beyond `width` follows with rising resistance and never commits. From open it can be pulled back,
//   and at most one row stays open at a time (closing on tap on itself/another row/elsewhere, scroll,
//   pulling another row, pagehide/background, unmount, or Escape).
//
// Shared gesture rules:
// - Touch only. A mouse or a pen drags as it always did (it selects text).
// - Sideways first: it starts once the finger has gone 10 px across and further across than down. A
//   touch that goes down first is the page's scroll, which `touch-action: pan-y` on the row keeps the
//   browser's, so scrolling feels as it did.
// - Not from the left edge of the screen (24 px), which belongs to the system's Back.
// - Never also a press: a row that moved under the finger (or was tapped to close) does not open.
// The finger is followed from refs, writing transforms directly; nothing renders per frame.

/** How far the finger travels before the touch is read as a swipe or as something else. */
const LOCK = 10;
/** Past this share of the card's width, a released `commit` swipe commits. */
const COMMIT_FRACTION = 0.3;
/** Faster than this sideways (px/ms, 500 px/s), a released swipe counts as a flick ... */
const FLICK_VELOCITY = 0.5;
/** ... once it has moved at least this far, so a twitch is not a flick. */
const FLICK_MIN = 24;
/** A touch that starts this close to the left edge of the screen is the system's Back. */
const BACK_EDGE = 24;
/** Grace window (ms) after pointerup for swallowing the synthetic click of a dismiss tap on another row. */
const DISMISS_CLICK_GRACE_MS = 100;

export type SwipeSide = 'start' | 'end';

export type SwipeSideBehavior =
  | { mode: 'commit'; onCommit: () => void }
  | { mode: 'open'; width: number };

export interface CardSwipeOptions {
  /** Uncovered when pulled to the right (`offset > 0`). */
  start?: SwipeSideBehavior | null;
  /** Uncovered when pulled to the left (`offset < 0`). */
  end?: SwipeSideBehavior | null;
}

export interface CardSwipeHandle {
  sliderRef: RefObject<HTMLDivElement | null>;
  actionRef: RefObject<HTMLDivElement | null>;
  /** True while a committed card springs back to rest, so its action stays drawn beside it. */
  settling: boolean;
  /** Which side is currently held open (`mode: 'open'`), or `null` when closed. */
  openSide: SwipeSide | null;
  /** True while either side is held open (`openSide !== null`). */
  open: boolean;
  /** True while a touch drag has locked sideways and is in flight. */
  dragging: boolean;
  /** Close an open row (or snap it shut immediately when `immediate` is true). */
  close: (options?: { immediate?: boolean }) => void;
  /** Drop any pending or active touch gesture (for example once a long press takes over). */
  cancel: () => void;
  /** Synchronous read of whether this row is currently open (safe for double-tap guards). */
  isOpenNow: () => boolean;
  /** Spread on the row's outer element. */
  row: {
    onPointerDown: (event: PointerEvent<HTMLElement>) => void;
    onPointerMove: (event: PointerEvent<HTMLElement>) => void;
    onPointerUp: (event: PointerEvent<HTMLElement>) => void;
    onPointerCancel: (event: PointerEvent<HTMLElement>) => void;
    onClickCapture: (event: MouseEvent<HTMLElement>) => void;
  };
}

type Gesture = {
  pointer: number;
  /** Where the finger is measured from (where the swipe started, once it has). */
  x: number;
  y: number;
  /** Where the row was when the finger took it: 0, open width, or partway back from an earlier swipe. */
  base: number;
  offset: number;
  active: boolean;
  width: number;
  /** Letting go here would commit a `commit` side. */
  armed: boolean;
  samples: GestureSample[];
};

type OpenEntry = {
  rowElement: () => HTMLElement | null;
  actionElement: () => HTMLElement | null;
  close: (options?: { immediate?: boolean }) => void;
};

let activeOpen: OpenEntry | null = null;
let globalCleanup: (() => void) | null = null;
let dismissedPointerId: number | null = null;
let rowClickSwallowCleanup: (() => void) | null = null;

function clearRowClickSwallow(): void {
  rowClickSwallowCleanup?.();
  rowClickSwallowCleanup = null;
}

function armRowClickSwallow(): void {
  if (typeof window === 'undefined') return;
  clearRowClickSwallow();
  let active = true;
  let timer: ReturnType<typeof setTimeout> | null = null;

  const disarm = () => {
    if (!active) return;
    active = false;
    if (timer !== null) {
      clearTimeout(timer);
      timer = null;
    }
    window.removeEventListener('click', onClickCapture, true);
    window.removeEventListener('pointerdown', onNextPointerDown, true);
    window.removeEventListener('pointerup', onPointerEnd, true);
    window.removeEventListener('pointercancel', onPointerEnd, true);
    window.removeEventListener('keydown', disarm, true);
    if (rowClickSwallowCleanup === disarm) rowClickSwallowCleanup = null;
  };

  const onNextPointerDown = () => {
    dismissedPointerId = null;
    disarm();
  };

  const onPointerEnd = () => {
    dismissedPointerId = null;
    if (!active || timer !== null) return;
    timer = setTimeout(disarm, DISMISS_CLICK_GRACE_MS);
  };

  const onClickCapture = (event: globalThis.MouseEvent) => {
    // Keyboard activation (detail === 0) is never the synthetic click of a touch dismiss.
    if (event.detail === 0) {
      disarm();
      return;
    }
    event.preventDefault();
    event.stopPropagation();
    event.stopImmediatePropagation();
    disarm();
  };

  rowClickSwallowCleanup = disarm;
  window.addEventListener('click', onClickCapture, true);
  window.addEventListener('pointerdown', onNextPointerDown, true);
  window.addEventListener('pointerup', onPointerEnd, true);
  window.addEventListener('pointercancel', onPointerEnd, true);
  window.addEventListener('keydown', disarm, true);
}

function ensureGlobalListeners(): void {
  if (globalCleanup || typeof window === 'undefined') return;

  const onPointerDown = (event: globalThis.PointerEvent) => {
    const entry = activeOpen;
    if (!entry) return;
    const target = event.target as Node | null;
    if (target && entry.actionElement()?.contains(target)) return;
    if (target && entry.rowElement()?.contains(target)) return;
    entry.close();
    const otherRow = target instanceof Element ? target.closest('[data-topic]') : null;
    if (otherRow) {
      // Tapping another row only closes the open one (as on iPhone), without opening it or starting a hold.
      dismissedPointerId = event.pointerId;
      armRowClickSwallow();
    }
  };

  const onClickCapture = (event: globalThis.MouseEvent) => {
    const entry = activeOpen;
    if (!entry) return;
    const target = event.target as Node | null;
    if (target && entry.actionElement()?.contains(target)) return;
    if (target && entry.rowElement()?.contains(target)) {
      entry.close();
      event.preventDefault();
      event.stopPropagation();
      return;
    }
    entry.close();
    const otherRow = target instanceof Element ? target.closest('[data-topic]') : null;
    if (otherRow) {
      event.preventDefault();
      event.stopPropagation();
    }
  };

  const onScroll = () => {
    activeOpen?.close();
  };

  const onKeyDown = (event: globalThis.KeyboardEvent) => {
    if (event.key === 'Escape') {
      activeOpen?.close();
    }
  };

  const onVisibilityChange = () => {
    if (typeof document !== 'undefined' && document.visibilityState === 'hidden') {
      activeOpen?.close({ immediate: true });
    }
  };

  const onPageHide = () => {
    activeOpen?.close({ immediate: true });
  };

  window.addEventListener('pointerdown', onPointerDown, true);
  window.addEventListener('click', onClickCapture, true);
  window.addEventListener('scroll', onScroll, { capture: true, passive: true });
  window.addEventListener('keydown', onKeyDown, true);
  window.addEventListener('pagehide', onPageHide);
  if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', onVisibilityChange);
  }

  globalCleanup = () => {
    window.removeEventListener('pointerdown', onPointerDown, true);
    window.removeEventListener('click', onClickCapture, true);
    window.removeEventListener('scroll', onScroll, true);
    window.removeEventListener('keydown', onKeyDown, true);
    window.removeEventListener('pagehide', onPageHide);
    if (typeof document !== 'undefined') {
      document.removeEventListener('visibilitychange', onVisibilityChange);
    }
    globalCleanup = null;
  };
}

function registerOpen(entry: OpenEntry): void {
  if (activeOpen && activeOpen !== entry) {
    activeOpen.close();
  }
  activeOpen = entry;
  ensureGlobalListeners();
}

function unregisterOpen(entry: OpenEntry | null): void {
  if (!entry || activeOpen !== entry) return;
  activeOpen = null;
  globalCleanup?.();
}

/** Close any currently open swipe row (except `except`, when provided). */
export function closeActiveSwipe(except?: OpenEntry | null): void {
  if (activeOpen && activeOpen !== except) {
    activeOpen.close();
  }
}

/** True if any swipe row on the page is currently open. */
export function isAnySwipeRowOpen(): boolean {
  return activeOpen !== null;
}

/** True when this pointer press just closed another open swipe row and should not start a long press. */
export function wasSwipeDismissedPointer(pointerId: number): boolean {
  return dismissedPointerId !== null && dismissedPointerId === pointerId;
}

/** Where the card and each side of the action sit for a card `offset` px across. A side rests just
 *  beyond its edge of the row (`translateX(∓100%)`) and comes in with the card, so it only ever fills
 *  the room the card left. */
const poses = (offset: number) => ({
  card: `translateX(${offset}px)`,
  start: `translateX(calc(${Math.max(offset, 0)}px - 100%))`,
  end: `translateX(calc(100% + ${Math.min(offset, 0)}px))`,
});

/** The card's offset where a running animation or resting open pose has carried it. */
function currentOffset(element: HTMLElement): number {
  const transform = getComputedStyle(element).transform;
  const matrix = /matrix\(([^)]+)\)/.exec(transform);
  if (matrix) {
    const tx = Number(matrix[1].split(',')[4]);
    return Number.isFinite(tx) ? tx : 0;
  }
  const translate = /translateX\(([-\d.]+)px\)/.exec(transform);
  if (translate) {
    const tx = Number(translate[1]);
    return Number.isFinite(tx) ? tx : 0;
  }
  return 0;
}

/** Apply direction enablement and rising rubber-band resistance past an `open` side's width. */
function applyResistance(raw: number, start: SwipeSideBehavior | null, end: SwipeSideBehavior | null): number {
  if (raw === 0) return 0;
  const behavior = raw > 0 ? start : end;
  if (!behavior) return 0;
  if (behavior.mode === 'commit') return raw;
  const sign = raw < 0 ? -1 : 1;
  const mag = Math.abs(raw);
  const limit = behavior.width;
  if (mag <= limit) return raw;
  const extra = mag - limit;
  // Rising resistance beyond the button's width (smoothly bounded, never commits).
  const damped = limit + (0.55 * extra * limit) / (0.55 * extra + limit);
  return sign * damped;
}

/**
 * Lets a finger swipe the card in `sliderRef` sideways. Accepts either the legacy `(enabled, onCommit)`
 * signature (both sides commit on release, as Inbox uses) or per-side `{ start, end }` behaviors where
 * each side can be `{ mode: 'commit', onCommit }`, `{ mode: 'open', width }`, or `null` (does not move).
 * Spread `row` on the element that holds the slider (`sliderRef`) and the action (`actionRef`, whose
 * sides are marked `data-swipe-side="start" | "end"`).
 */
export function useCardSwipe(enabled: boolean, onCommit: () => void): CardSwipeHandle;
export function useCardSwipe(options: CardSwipeOptions): CardSwipeHandle;
export function useCardSwipe(
  enabledOrOptions: boolean | CardSwipeOptions,
  legacyOnCommit?: () => void,
): CardSwipeHandle {
  const startBehavior: SwipeSideBehavior | null =
    typeof enabledOrOptions === 'boolean'
      ? enabledOrOptions && legacyOnCommit
        ? { mode: 'commit', onCommit: legacyOnCommit }
        : null
      : (enabledOrOptions.start ?? null);
  const endBehavior: SwipeSideBehavior | null =
    typeof enabledOrOptions === 'boolean'
      ? enabledOrOptions && legacyOnCommit
        ? { mode: 'commit', onCommit: legacyOnCommit }
        : null
      : (enabledOrOptions.end ?? null);

  const slider = useRef<HTMLDivElement>(null);
  const action = useRef<HTMLDivElement>(null);
  const outerRef = useRef<HTMLElement | null>(null);
  const [settling, setSettling] = useState(false);
  const [openSide, setOpenSide] = useState<SwipeSide | null>(null);
  const [dragging, setDragging] = useState(false);

  const startRef = useLatestRef(startBehavior);
  const endRef = useLatestRef(endBehavior);
  const openSideRef = useRef<SwipeSide | null>(null);
  const gesture = useRef<Gesture | null>(null);
  /** The spring under way, so a finger can take the card back from where it is. */
  const settle = useRef<Animation[]>([]);
  /** The last touch moved the card (or tapped it to close), so the click it may end with is not a press. */
  const swiped = useRef(false);
  const entryRef = useRef<OpenEntry | null>(null);

  const sides = () => [...(action.current?.querySelectorAll<HTMLElement>('[data-swipe-side]') ?? [])];
  const sideOf = (element: HTMLElement) => (element.dataset.swipeSide === 'start' ? 'start' : 'end');

  const place = (offset: number) => {
    const pose = poses(offset);
    if (slider.current) slider.current.style.transform = pose.card;
    for (const side of sides()) side.style.transform = pose[sideOf(side)];
  };

  const clearWillChange = () => {
    for (const element of [slider.current, ...sides()]) {
      element?.style.removeProperty('will-change');
    }
  };

  /** Whether letting go now would commit a `commit` side: the action fills (`--swipe-armed`). */
  const arm = (armed: boolean) => {
    action.current?.style.setProperty('--swipe-armed', armed ? '1' : '0');
  };

  /** At rest: nothing written by the gesture is left on the card or its action. */
  const rest = () => {
    for (const element of [slider.current, ...sides()]) {
      element?.style.removeProperty('transform');
      element?.style.removeProperty('will-change');
    }
    action.current?.style.removeProperty('--swipe-armed');
  };

  const stopSettling = () => {
    for (const animation of settle.current) animation.cancel();
    settle.current = [];
  };

  /** Spring from `fromOffset` to `targetOffset` on `spring-snappy` (reduced motion / jsdom: at once).
   *  When settling to `0`, removes all inline styles on finish; when settling to an open offset,
   *  writes the resting open transform and drops `will-change`. */
  const animateTo = (fromOffset: number, targetOffset: number, done?: () => void) => {
    stopSettling();
    const card = slider.current;
    const finish = () => {
      if (targetOffset === 0) {
        rest();
      } else {
        place(targetOffset);
        clearWillChange();
      }
      stopSettling();
      done?.();
    };
    if (fromOffset === targetOffset || prefersReducedMotion() || !canAnimate(card)) {
      finish();
      return;
    }
    // Keep the resting pose underneath the animation when opening, or keep `fromOffset` written
    // while returning to 0 so a list that drops the card meanwhile draws its leaving copy where it was.
    if (targetOffset !== 0) {
      place(targetOffset);
    }
    const timing = { ...springTiming('snappy'), fill: 'forwards' as const };
    const from = poses(fromOffset);
    const to = poses(targetOffset);
    const moves = [card.animate([{ transform: from.card }, { transform: to.card }], timing)];
    for (const side of sides()) {
      moves.push(side.animate([{ transform: from[sideOf(side)] }, { transform: to[sideOf(side)] }], timing));
    }
    settle.current = moves;
    Promise.all(moves.map((move) => move.finished)).then(() => {
      finish();
    }, () => {
      // Taken back by a finger (it owns the pose now) or gone with the card.
    });
  };

  const openOffsetFor = (side: SwipeSide | null): number => {
    if (side === 'start' && startRef.current?.mode === 'open') return startRef.current.width;
    if (side === 'end' && endRef.current?.mode === 'open') return -endRef.current.width;
    return 0;
  };

  const closeImpl = (options?: { immediate?: boolean }) => {
    const prevSide = openSideRef.current;
    const from = slider.current ? currentOffset(slider.current) : openOffsetFor(prevSide);
    openSideRef.current = null;
    setOpenSide(null);
    unregisterOpen(entryRef.current);
    arm(false);
    if (options?.immediate) {
      stopSettling();
      rest();
      return;
    }
    animateTo(from, 0);
  };
  const closeImplRef = useLatestRef(closeImpl);

  const getEntry = (): OpenEntry => {
    if (!entryRef.current) {
      entryRef.current = {
        rowElement: () => outerRef.current ?? slider.current?.parentElement ?? null,
        actionElement: () => action.current,
        close: (options) => closeImplRef.current(options),
      };
    }
    return entryRef.current;
  };

  const close = useCallback((options?: { immediate?: boolean }) => {
    closeImplRef.current(options);
  }, [closeImplRef]);

  const cancelImpl = () => {
    const current = gesture.current;
    if (!current) return;
    gesture.current = null;
    if (current.active) {
      setDragging(false);
      (slider.current?.firstElementChild as HTMLElement | null)?.style.removeProperty('--press-scale');
      closeFrom(current.offset);
    } else if (current.base !== 0 && openSideRef.current === null) {
      animateTo(current.base, 0);
    }
  };
  const cancelImplRef = useLatestRef(cancelImpl);
  const cancel = useCallback(() => {
    cancelImplRef.current();
  }, [cancelImplRef]);

  const openTo = (side: SwipeSide, fromOffset: number, targetOffset: number) => {
    openSideRef.current = side;
    setOpenSide(side);
    registerOpen(getEntry());
    animateTo(fromOffset, targetOffset);
  };

  const closeFrom = (fromOffset: number) => {
    openSideRef.current = null;
    setOpenSide(null);
    unregisterOpen(entryRef.current);
    arm(false);
    animateTo(fromOffset, 0);
  };

  // Close immediately if the open side is disabled (for example, topic became read-only or archived).
  const startMode = startBehavior?.mode ?? null;
  const endMode = endBehavior?.mode ?? null;
  useEffect(() => {
    if (openSide === 'start' && startMode !== 'open') close({ immediate: true });
    if (openSide === 'end' && endMode !== 'open') close({ immediate: true });
  }, [close, endMode, openSide, startMode]);

  useEffect(() => () => {
    for (const animation of settle.current) animation.cancel();
    settle.current = [];
    gesture.current = null;
    openSideRef.current = null;
    unregisterOpen(entryRef.current);
  }, []);

  const onPointerDown = (event: PointerEvent<HTMLElement>) => {
    swiped.current = false;
    outerRef.current = event.currentTarget;
    if (action.current?.contains(event.target as Node)) return;

    if (event.pointerType !== 'touch') {
      // Mouse/pen never drags, but clicking an open row's slider closes it without opening the chat.
      if (openSideRef.current !== null) {
        close();
        swiped.current = true;
      }
      return;
    }

    const anyEnabled = Boolean(startRef.current || endRef.current);
    if ((!anyEnabled && openSideRef.current === null) || !event.isPrimary || gesture.current) return;
    if (event.clientX < BACK_EDGE && openSideRef.current === null) return;

    let base = openOffsetFor(openSideRef.current);
    if (settle.current.length > 0 && slider.current) {
      // Caught on its way back or open: the finger takes it from where it is.
      base = currentOffset(slider.current);
      stopSettling();
      place(base);
    } else if (base !== 0 && slider.current) {
      const live = currentOffset(slider.current);
      if (live !== 0) base = live;
    }

    gesture.current = {
      pointer: event.pointerId,
      x: event.clientX,
      y: event.clientY,
      base,
      offset: base,
      active: false,
      width: 0,
      armed: false,
      samples: [],
    };
  };

  const onPointerMove = (event: PointerEvent<HTMLElement>) => {
    const current = gesture.current;
    if (!current || current.pointer !== event.pointerId) return;
    if (!current.active) {
      const rawDx = event.clientX - current.x;
      const dx = Math.abs(rawDx);
      const dy = Math.abs(event.clientY - current.y);
      if (dy >= LOCK && dy >= dx) {
        // Down first: the page scrolls, and this touch never swipes.
        gesture.current = null;
        if (openSideRef.current !== null) {
          close();
        } else if (current.base !== 0) {
          animateTo(current.base, 0);
        }
        return;
      }
      if (dx < LOCK || dx <= dy) return;
      const movingRight = rawDx > 0;
      const canMove = current.base !== 0 || (movingRight ? Boolean(startRef.current) : Boolean(endRef.current));
      if (!canMove) {
        // Pulling toward a disabled side from rest: abandon so the row does not move at all.
        gesture.current = null;
        return;
      }
      current.active = true;
      current.x = event.clientX;
      current.width = event.currentTarget.getBoundingClientRect().width;
      swiped.current = true;
      // This touch is now a swipe on this row: close any other open row, release any finger-hold
      // selection guard, and disarm any pending cross-row dismiss click swallower.
      closeActiveSwipe(entryRef.current);
      releaseFingerHold();
      clearRowClickSwallow();
      setDragging(true);
      event.currentTarget.setPointerCapture?.(event.pointerId);
      // The card is carried, not pressed: it does not sink under the finger while it moves.
      (slider.current?.firstElementChild as HTMLElement | null)?.style.setProperty('--press-scale', '1');
      for (const element of [slider.current, ...sides()]) element?.style.setProperty('will-change', 'transform');
    }

    const raw = current.base + event.clientX - current.x;
    current.offset = applyResistance(raw, startRef.current, endRef.current);
    trackGesture(current.samples, { t: event.timeStamp, at: event.clientX });
    place(current.offset);

    const activeBehavior = current.offset > 0 ? startRef.current : current.offset < 0 ? endRef.current : null;
    const armed = activeBehavior?.mode === 'commit' && Math.abs(current.offset) >= current.width * COMMIT_FRACTION;
    if (armed !== current.armed) {
      current.armed = armed;
      arm(armed);
    }
  };

  const onPointerEnd = (event: PointerEvent<HTMLElement>) => {
    const ended = gesture.current;
    if (!ended || ended.pointer !== event.pointerId) return;
    gesture.current = null;

    if (!ended.active) {
      if (openSideRef.current !== null) {
        // A tap on the open row itself closes it without opening the chat.
        close();
        swiped.current = true;
      } else if (ended.base !== 0) {
        animateTo(ended.base, 0);
      }
      return;
    }

    setDragging(false);
    (slider.current?.firstElementChild as HTMLElement | null)?.style.removeProperty('--press-scale');

    const side: SwipeSide | null = ended.offset < 0 ? 'end' : ended.offset > 0 ? 'start' : null;
    const behavior = side === 'start' ? startRef.current : side === 'end' ? endRef.current : null;

    if (event.type !== 'pointerup' || !side || !behavior) {
      closeFrom(ended.offset);
      return;
    }

    const distance = Math.abs(ended.offset);
    const velocity = releaseVelocity(ended.samples, event.timeStamp);

    if (behavior.mode === 'commit') {
      const flung =
        Math.abs(velocity) > FLICK_VELOCITY &&
        Math.sign(velocity) === Math.sign(ended.offset) &&
        distance >= FLICK_MIN;
      const commits = distance > 0 && (distance >= ended.width * COMMIT_FRACTION || flung);
      if (!commits) {
        closeFrom(ended.offset);
        return;
      }
      // Committed: the action shows it filled while the card goes back, and stays beside the card until
      // it is at rest, after the card has stopped being markable.
      arm(true);
      setSettling(true);
      behavior.onCommit();
      animateTo(ended.offset, 0, () => setSettling(false));
      return;
    }

    // `mode === 'open'`: past half the button's width, or flicked toward open, stays open;
    // flicked back toward rest, or released short of half, springs closed.
    const sign = side === 'end' ? -1 : 1;
    const width = behavior.width;
    const travel = Math.abs(ended.offset - ended.base);
    const flickMin = Math.min(FLICK_MIN, width * 0.35);
    const flungOpen = velocity * sign > FLICK_VELOCITY && travel >= flickMin;
    const flungClosed = velocity * sign < -FLICK_VELOCITY && travel >= flickMin;
    const shouldOpen = !flungClosed && (flungOpen || distance >= width * 0.5);

    if (shouldOpen) {
      openTo(side, ended.offset, sign * width);
    } else {
      closeFrom(ended.offset);
    }
  };

  const isOpenNow = useCallback(() => openSideRef.current !== null, []);

  return {
    sliderRef: slider,
    actionRef: action,
    settling,
    openSide,
    open: openSide !== null,
    dragging,
    close,
    cancel,
    isOpenNow,
    /** Spread on the row. */
    row: {
      onPointerDown,
      onPointerMove,
      onPointerUp: onPointerEnd,
      onPointerCancel: onPointerEnd,
      // A touch that moved the card (or tapped an open row) is not a press on it, nor on anything
      // inside its slider. Taps on the revealed action button (`actionRef`) pass through.
      // A click from the keyboard (detail 0) is never swallowed after a swipe.
      onClickCapture: (event: MouseEvent<HTMLElement>) => {
        if (action.current?.contains(event.target as Node)) return;
        if (openSideRef.current !== null) {
          close();
          event.preventDefault();
          event.stopPropagation();
          return;
        }
        if (!swiped.current || event.detail === 0) return;
        swiped.current = false;
        event.preventDefault();
        event.stopPropagation();
      },
    },
  };
}
