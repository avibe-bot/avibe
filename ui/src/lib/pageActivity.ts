import { useSyncExternalStore } from 'react';

import { invalidateInFlightGets } from './inFlightGets';
import { isNativeShell } from './native';

export type PageActivitySnapshot = {
  visibilityState: DocumentVisibilityState;
  hasFocus: boolean;
};

/** A page is actively presented only while its document is visible and focused. */
export function isPageActive(snapshot: PageActivitySnapshot): boolean {
  return snapshot.visibilityState === 'visible' && snapshot.hasFocus;
}

export function canMarkConversationRead({
  pageActive,
  routeSurfaceActive,
  sessionReady,
  viewResolved,
  historicalWindow,
  showPageActive,
  foregroundAppWindow,
}: {
  pageActive: boolean;
  routeSurfaceActive: boolean;
  sessionReady: boolean;
  viewResolved: boolean;
  historicalWindow: boolean;
  showPageActive: boolean;
  foregroundAppWindow: boolean;
}): boolean {
  return (
    pageActive &&
    routeSurfaceActive &&
    sessionReady &&
    viewResolved &&
    !historicalWindow &&
    !showPageActive &&
    !foregroundAppWindow
  );
}

export function readPageActivitySnapshot(): PageActivitySnapshot {
  if (typeof document === 'undefined') return { visibilityState: 'hidden', hasFocus: false };
  return {
    visibilityState: document.visibilityState,
    hasFocus: typeof document.hasFocus !== 'function' || document.hasFocus(),
  };
}

export function readPageActivity(): boolean {
  return isPageActive(readPageActivitySnapshot());
}

export type PageActivityTracker = {
  isActive: () => boolean;
  /** Fold one reading in; true only on the inactive -> active edge. */
  observe: (nextActive: boolean) => boolean;
};

/**
 * Edge detector over `isPageActive`. A reactivation is the moment a page that
 * really was away — hidden, or with window focus gone elsewhere — becomes
 * active again. A page that never left reports nothing.
 *
 * That distinction is what a raw `focus` listener cannot make. An embedded
 * browsing context (a Show Page iframe) is focused and blurred independently of
 * its parent, so clicking workbench chrome fires `blur`/`focus` on the parent
 * window while `document.visibilityState` stays `visible` and
 * `document.hasFocus()` stays `true` the whole time. Level-triggered listeners
 * read that as "the user came back" and each revalidate; this tracker sees no
 * transition at all.
 */
export function createPageActivityTracker(initialActive: boolean): PageActivityTracker {
  let active = initialActive;
  return {
    isActive: () => active,
    observe: (nextActive) => {
      const reactivated = nextActive && !active;
      active = nextActive;
      return reactivated;
    },
  };
}

// One sampler for the whole app. Consumers subscribe to the derived facts —
// "the page is active" and "the page just came back" — rather than each binding
// its own focus/visibility listeners and re-deriving them.

/**
 * Told when the page came back, and when it left. A gap has two ends, and a
 * listener revalidating across it needs both: evidence that it was away is only
 * evidence about the gap if it is dated inside it.
 *
 * `null` means the page is back from an away period this sampler never saw
 * begin, which nothing can be dated against. Listeners must read it as the
 * gap being unaccounted for rather than absent.
 */
export type PageReactivationListener = (awaySince: number | null) => void;

const activeListeners = new Set<() => void>();
const reactivationListeners = new Set<PageReactivationListener>();

/**
 * The ways a page stops being presented, each a different thing the browser
 * stops doing for it. Declared as a list rather than a bare union so a reason
 * added here has to be answered in the tests that walk it.
 */
export const AWAY_REASONS = ['hidden', 'blurred', 'out-of-sight'] as const;

export type AwayReason = (typeof AWAY_REASONS)[number];

const readAwayReasons = (
  snapshot: PageActivitySnapshot,
  outOfSight: boolean,
): Set<AwayReason> => {
  const reasons = new Set<AwayReason>();
  if (snapshot.visibilityState !== 'visible') reasons.add('hidden');
  if (!snapshot.hasFocus) reasons.add('blurred');
  if (outOfSight) reasons.add('out-of-sight');
  return reasons;
};

let tracker: PageActivityTracker | null = null;
let detach: (() => void) | null = null;
// When the current away period began, or null while the page is here. Only this
// sampler watches the page leave, so only it can date that end of the gap.
let awaySince: number | null = null;
// Why it was away as of the last reading, which is what makes a later reading a
// step further away rather than more of the same.
let awayReasons: Set<AwayReason> = new Set();

// Copy first: a listener may unsubscribe while the set is being walked.
const notify = (listeners: Set<() => void>) => {
  for (const listener of [...listeners]) listener();
};

const notifyReactivated = (gapStart: number | null) => {
  for (const listener of [...reactivationListeners]) listener(gapStart);
};

const sample = () => {
  if (!tracker) return;
  const wasActive = tracker.isActive();
  const wasOutOfSight = focusOutOfSight;
  const snapshot = readPageActivitySnapshot();
  const active = isPageActive(snapshot);
  // Re-walk before deciding: what makes an unobservable gap a return is
  // regaining sight of the page, not merely having lost it. An out-of-sight
  // frame reloading itself samples too, and it never left.
  syncFocusChain();
  const regainedSight = wasOutOfSight && !focusOutOfSight;
  // Either edge is a return: one this document watched happen, or one it could
  // only have missed while focus sat where it cannot look.
  const reactivated = tracker.observe(active) || (active && regainedSight);
  // Date the away period from the *latest* step further away, not the first sign
  // of it. Each new reason is the browser taking something else away, so it
  // opens an interval of its own that earlier evidence cannot speak for: a page
  // whose focus sits in an embedded frame is out of sight yet still executing,
  // and the heartbeats it keeps receiving there say nothing about the suspension
  // that begins when its tab is hidden afterwards. A reason merely going away
  // leaves the stamp alone, because evidence dated after it was collected in a
  // state at least this degraded. The stamp is when this sampler *saw* the step,
  // which is no earlier than the step itself -- a listener attaching mid-gap can
  // only date it from the reading it took.
  const reasons = readAwayReasons(snapshot, focusOutOfSight);
  const wentFurtherAway = [...reasons].some((reason) => !awayReasons.has(reason));
  awayReasons = reasons;
  if (tracker.isActive() !== wasActive) notify(activeListeners);
  if (reactivated) {
    const gapStart = awaySince;
    // A return ends the interval, and starts a new one only if this very reading
    // still shows a reason -- coming back to the page while focus stays inside
    // an embedded frame is proof of receiving now, and out of sight from now on.
    awaySince = reasons.size > 0 ? Date.now() : null;
    notifyReactivated(gapStart);
  } else if (wentFurtherAway) {
    awaySince = Date.now();
    // Evict pre-away in-flight GETs as soon as the page steps away so a later
    // return (even with a 0 ms timer gap) never joins a read from before it left.
    invalidateInFlightGets();
  }
};

// Focus events go to the window that holds focus, and Chrome hands focus to an
// embedded browsing context while blurring ours: from then on a system focus
// loss is delivered there and never here. Following focus one level down is not
// enough, because a frame can navigate, nest another frame, sit behind a shadow
// root, or be cross-origin — each a separate way for the page to lose focus out
// of this document's sight, and the list of embedding shapes has no end.
//
// So partition rather than enumerate. Walk the focus chain as far as this
// document is allowed to see and listen on every window in it; a chain that
// ends somewhere it cannot enter means the page went out of sight, and coming
// back from an unobservable context counts as a return by definition. Every
// topology is then either walkable, where the edge detector stays exact, or
// not, where it fails toward one redundant revalidation instead of toward
// silently stale data.
const FRAME_FOCUS_EVENTS = ['focus', 'blur', 'pagehide'] as const;

// A focus chain deeper than this is pathological. Stopping counts as losing
// sight, so the cap fails toward revalidating rather than toward silence.
const MAX_FOCUS_DEPTH = 10;

type FocusChain = {
  /** Same-origin windows along the chain, innermost last. */
  windows: Window[];
  /** The frame elements that own them, watched for navigation. */
  frames: Element[];
  /** The chain ended at a context this document cannot look into. */
  outOfSight: boolean;
};

const isFrameElement = (element: Element): boolean =>
  // Cross-realm elements fail `instanceof`, so compare the tag instead.
  element.tagName === 'IFRAME' || element.tagName === 'FRAME';

const walkFocusChain = (): FocusChain => {
  const windows: Window[] = [];
  const frames: Element[] = [];
  let root: Document | ShadowRoot = document;
  for (let depth = 0; depth < MAX_FOCUS_DEPTH; depth += 1) {
    // Annotated because the loop feeds `root` from this value, and inference
    // would otherwise chase its own tail through the narrowing of `root`.
    const focused: Element | null = root.activeElement;
    // No delegation left: focus rests on an element of this document.
    if (!focused) return { windows, frames, outOfSight: false };
    if (focused.shadowRoot) {
      root = focused.shadowRoot;
      continue;
    }
    if (!isFrameElement(focused)) return { windows, frames, outOfSight: false };
    frames.push(focused);
    let frameDocument: Document | null = null;
    let frameWindow: Window | null = null;
    try {
      frameDocument = (focused as HTMLIFrameElement).contentDocument;
      frameWindow = (focused as HTMLIFrameElement).contentWindow;
    } catch {
      // A cross-origin frame refuses both, which is the out-of-sight case.
    }
    if (!frameDocument || !frameWindow) return { windows, frames, outOfSight: true };
    windows.push(frameWindow);
    root = frameDocument;
  }
  return { windows, frames, outOfSight: true };
};

const boundWindows = new Set<Window>();
const boundFrames = new Set<Element>();
let focusOutOfSight = false;

const releaseFocusChain = () => {
  for (const frameWindow of boundWindows) {
    try {
      for (const type of FRAME_FOCUS_EVENTS) frameWindow.removeEventListener(type, sample);
    } catch {
      // The window was torn down with its frame; nothing left to detach.
    }
  }
  boundWindows.clear();
  for (const frame of boundFrames) frame.removeEventListener('load', sample);
  boundFrames.clear();
  focusOutOfSight = false;
};

const syncFocusChain = () => {
  const chain = walkFocusChain();
  const nextWindows = new Set(chain.windows);
  const nextFrames = new Set(chain.frames);

  for (const frameWindow of boundWindows) {
    if (nextWindows.has(frameWindow)) continue;
    try {
      for (const type of FRAME_FOCUS_EVENTS) frameWindow.removeEventListener(type, sample);
    } catch {
      // Same as above: a discarded window needs no detaching.
    }
    boundWindows.delete(frameWindow);
  }
  for (const frame of boundFrames) {
    if (nextFrames.has(frame)) continue;
    frame.removeEventListener('load', sample);
    boundFrames.delete(frame);
  }

  // Re-registering an identical listener is a no-op, so one pass both binds new
  // windows and reinstalls on a window whose document a navigation replaced —
  // navigation keeps the `WindowProxy` identity but empties its listener table.
  for (const frameWindow of nextWindows) {
    try {
      for (const type of FRAME_FOCUS_EVENTS) frameWindow.addEventListener(type, sample);
      boundWindows.add(frameWindow);
    } catch {
      // Lost same-origin access mid-walk; the chain reading below covers it.
    }
  }
  // `load` fires on the element for same-origin and cross-origin frames alike,
  // which is what makes a navigated frame rebind before it can be focused again.
  for (const frame of nextFrames) {
    frame.addEventListener('load', sample);
    boundFrames.add(frame);
  }

  focusOutOfSight = chain.outOfSight;
};

const attach = () => {
  tracker = createPageActivityTracker(readPageActivity());
  // `pageshow`/`pagehide` cover bfcache restores, which resume a page without
  // a visibility change.
  document.addEventListener('visibilitychange', sample);
  window.addEventListener('focus', sample);
  window.addEventListener('blur', sample);
  window.addEventListener('pageshow', sample);
  window.addEventListener('pagehide', sample);
  detach = () => {
    document.removeEventListener('visibilitychange', sample);
    window.removeEventListener('focus', sample);
    window.removeEventListener('blur', sample);
    window.removeEventListener('pageshow', sample);
    window.removeEventListener('pagehide', sample);
    releaseFocusChain();
    tracker = null;
    detach = null;
    // Nobody is watching the page leave any more, so the next attach cannot
    // date a gap from before it started looking.
    awaySince = null;
    awayReasons = new Set();
  };
  // Fold the current reading in once, so a page that mounts while an embedded
  // frame already holds focus starts watching that chain without waiting for an
  // event it would never receive.
  sample();
};

const subscribe = <Listener>(listeners: Set<Listener>, listener: Listener): (() => void) => {
  if (typeof document === 'undefined' || typeof window === 'undefined') return () => {};
  listeners.add(listener);
  if (!detach) attach();
  return () => {
    listeners.delete(listener);
    if (activeListeners.size === 0 && reactivationListeners.size === 0) detach?.();
  };
};

const getPageActive = (): boolean => (tracker ? tracker.isActive() : readPageActivity());

const subscribePageActive = (listener: () => void): (() => void) =>
  subscribe(activeListeners, listener);

/**
 * Run `listener` each time the page comes back after being hidden or after
 * losing window focus, and returns the unsubscribe. This is the trigger for
 * revalidating data that may have gone stale during the gap; a bare `focus`
 * listener over-fires because it cannot tell a return from a focus move that
 * never left the page.
 *
 * The listener is handed when the page left, for revalidation that can be
 * skipped on evidence: see `PageReactivationListener`. A listener that
 * revalidates unconditionally can keep ignoring it.
 */
export function onPageReactivated(listener: PageReactivationListener): () => void {
  return subscribe(reactivationListeners, listener);
}

/** Whether the page is presented right now, kept live by the shared sampler. */
export function usePageActive(): boolean {
  return useSyncExternalStore(subscribePageActive, getPageActive, () => false);
}

const readDocumentVisible = (): boolean =>
  typeof document === 'undefined' || document.visibilityState === 'visible';

const subscribeDocumentVisible = (listener: () => void): (() => void) => {
  if (typeof document === 'undefined') return () => {};
  document.addEventListener('visibilitychange', listener);
  return () => document.removeEventListener('visibilitychange', listener);
};

/**
 * Whether the document is shown at all, ignoring focus. This is the half of
 * page activity that decides whether work drawn on screen is seen: a visible
 * window the user has not clicked into is still in front of them. Read
 * `usePageActive` instead where the user's attention matters, and
 * `usePagePresented` for marking a conversation read.
 */
export function useDocumentVisible(): boolean {
  return useSyncExternalStore(subscribeDocumentVisible, readDocumentVisible, () => true);
}

// Whether the reader has touched the page since it was last shown. In a phone
// App's web view this stands in for focus, which the web view reports only once a
// tap has made it first responder: a push tap opens the conversation in a new web
// view, read by scrolling. Touches under App Lock or the account sheet land on
// those native windows, not here. Hiding the page, a blur (the App Lock taking
// focus away) and leaving it clear the touch.
let touchedSinceShown = false;
const touchListeners = new Set<() => void>();
let detachTouch: (() => void) | null = null;

const setTouched = (touched: boolean) => {
  if (touchedSinceShown === touched) return;
  touchedSinceShown = touched;
  notify(touchListeners);
};

const subscribeTouched = (listener: () => void): (() => void) => {
  if (typeof document === 'undefined' || typeof window === 'undefined' || !isNativeShell()) return () => {};
  touchListeners.add(listener);
  if (!detachTouch) {
    const touch = () => setTouched(document.visibilityState === 'visible');
    const away = () => setTouched(false);
    const visibility = () => {
      if (document.visibilityState !== 'visible') setTouched(false);
    };
    document.addEventListener('pointerdown', touch, true);
    document.addEventListener('touchstart', touch, { capture: true, passive: true });
    document.addEventListener('visibilitychange', visibility);
    window.addEventListener('blur', away);
    window.addEventListener('pagehide', away);
    detachTouch = () => {
      document.removeEventListener('pointerdown', touch, true);
      document.removeEventListener('touchstart', touch, true);
      document.removeEventListener('visibilitychange', visibility);
      window.removeEventListener('blur', away);
      window.removeEventListener('pagehide', away);
      detachTouch = null;
      touchedSinceShown = false;
    };
  }
  return () => {
    touchListeners.delete(listener);
    if (touchListeners.size === 0) detachTouch?.();
  };
};

/**
 * Whether the reader is looking at what the page shows, for marking it read. In
 * a browser that is `usePageActive`: a visible window the user has not focused
 * may not be looked at. In a phone App the page also counts once the reader has
 * touched it since it was shown, because the App's web view has no focus until
 * a tap makes it first responder (see `touchedSinceShown`).
 */
export function usePagePresented(): boolean {
  const active = usePageActive();
  const visible = useDocumentVisible();
  const touched = useSyncExternalStore(subscribeTouched, () => touchedSinceShown, () => false);
  return active || (isNativeShell() && visible && touched);
}
