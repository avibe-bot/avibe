import { useCallback, useEffect, useRef, useState, type RefObject } from 'react';

import { hasNativeCapability } from './native';
import {
  isSoftKeyboardOpen,
  isTextField,
  isTouchCapableDevice,
  SOFT_KEYBOARD_MIN_DELTA,
} from './softKeyboard';

const MOBILE_QUERY = '(max-width: 767px)';
const REDUCED_MOTION_QUERY = '(prefers-reduced-motion: reduce)';
const KEYBOARD_CLOSE_DELTA = 60;
const VIEWPORT_GEOMETRY_EPSILON = 2;
const VIEWPORT_SETTLE_MS = 140;
// Breathing room below the composer's action row above the keyboard (matches
// HomeLayout's min-h-2 bottom spacer).
const COMPOSER_BOTTOM_GAP = 8;
// Extra room above a visible fixed mobile tab bar (clears the 11px raised
// center Bot avatar plus a small gap, matching --mobile-nav-clearance).
const TAB_BAR_CLEARANCE = 16;

const viewportHeight = (viewport: VisualViewport | null): number =>
  viewport?.height ?? window.innerHeight;

const viewportScale = (viewport: VisualViewport | null): number =>
  viewport?.scale ?? 1;

const viewportLayoutWidth = (viewport: VisualViewport | null): number =>
  viewport ? viewport.width * viewport.scale : window.innerWidth;

const supportsSoftKeyboard = (): boolean =>
  hasNativeCapability('keyboardResizesViewport')
  || isTouchCapableDevice()
  || (typeof navigator !== 'undefined' && navigator.maxTouchPoints > 0);

const prefersReducedMotion = (): boolean =>
  typeof window !== 'undefined'
  && typeof window.matchMedia === 'function'
  && window.matchMedia(REDUCED_MOTION_QUERY).matches;

type ScrollPaddingOverride = {
  container: HTMLElement;
  previousPaddingBottom: string;
  naturalPadding: number;
};

type ScrollAncestor = {
  container: HTMLElement | null;
  insideFixed: boolean;
};

function findScrollContainer(target: HTMLElement): ScrollAncestor {
  let node = target.parentElement;
  while (node && node !== document.body && node !== document.documentElement) {
    const style = window.getComputedStyle(node);
    const overflowY = style.overflowY;
    if (overflowY === 'auto' || overflowY === 'scroll' || overflowY === 'overlay') {
      return { container: node, insideFixed: style.position === 'fixed' };
    }
    if (style.position === 'fixed') {
      return { container: null, insideFixed: true };
    }
    node = node.parentElement;
  }
  return { container: null, insideFixed: false };
}

function releaseScrollPadding(overrideRef: { current: ScrollPaddingOverride | null }): void {
  const active = overrideRef.current;
  if (!active) return;
  overrideRef.current = null;
  active.container.style.paddingBottom = active.previousPaddingBottom;
}

function applySafariScrollPadding(
  container: HTMLElement,
  requiredBottomPadding: number,
  overrideRef: { current: ScrollPaddingOverride | null },
): void {
  if (requiredBottomPadding <= 0) {
    releaseScrollPadding(overrideRef);
    return;
  }
  if (overrideRef.current && overrideRef.current.container !== container) {
    releaseScrollPadding(overrideRef);
  }
  if (!overrideRef.current) {
    const naturalPadding = Number.parseFloat(window.getComputedStyle(container).paddingBottom) || 0;
    if (requiredBottomPadding <= naturalPadding + 1) return;
    overrideRef.current = {
      container,
      previousPaddingBottom: container.style.paddingBottom,
      naturalPadding,
    };
  } else if (requiredBottomPadding <= overrideRef.current.naturalPadding + 1) {
    releaseScrollPadding(overrideRef);
    return;
  }
  const next = `${Math.ceil(requiredBottomPadding)}px`;
  if (container.style.paddingBottom !== next) {
    container.style.paddingBottom = next;
  }
}

/**
 * Scroll the focused composer's ancestor container so the whole composer box —
 * including its stacked action row (Attach, route picker, Voice, Send) — stays
 * inside the visible viewport above the soft keyboard (and above any visible
 * fixed bottom tab bar on browsers like Android Chrome).
 *
 * Works across all three mobile viewport models:
 * - Native iOS WKWebView (`keyboardResizesViewport`): shrinks the layout viewport
 *   and hides the tab bar; scrolling the ancestor container lifts the full box.
 * - Mobile Safari: shrinks `visualViewport` while keeping the locked shell at
 *   full layout height; temporarily adds bottom scroll padding for the keyboard
 *   overlap so the container can scroll without re-centering HomeLayout.
 * - Mobile Chrome (`interactive-widget=resizes-content`): shrinks the layout
 *   viewport while keeping the fixed tab bar; clears the tab bar as well.
 */
function revealComposerInViewport(
  target: HTMLElement,
  overrideRef: { current: ScrollPaddingOverride | null },
  options: { smooth: boolean; preservePadding?: boolean; pressingInside?: boolean },
): void {
  if (!target.isConnected) {
    releaseScrollPadding(overrideRef);
    return;
  }
  const focused = document.activeElement;
  if (!isTextField(focused) || !target.contains(focused)) {
    if (!options.preservePadding) {
      releaseScrollPadding(overrideRef);
      return;
    }
    // Preserve padding undisturbed while a press is active inside the composer;
    // once released onto a non-editable composer button (e.g. voice stop),
    // reconcile existing padding against viewport geometry so closing the
    // keyboard releases the temporary bottom space right away.
    if (!options.pressingInside && overrideRef.current) {
      const viewport = window.visualViewport;
      const visibleBottom = (viewport?.offsetTop ?? 0) + viewportHeight(viewport);
      const containerRect = overrideRef.current.container.getBoundingClientRect();
      const keyboardOverlap = Math.max(0, Math.round(containerRect.bottom - visibleBottom));
      applySafariScrollPadding(
        overrideRef.current.container,
        keyboardOverlap > 0 ? keyboardOverlap + COMPOSER_BOTTOM_GAP : 0,
        overrideRef,
      );
    }
    return;
  }

  const mobile = typeof window.matchMedia === 'function' && window.matchMedia(MOBILE_QUERY).matches;
  if (!mobile && !isSoftKeyboardOpen()) {
    releaseScrollPadding(overrideRef);
    return;
  }

  const viewport = window.visualViewport;
  const visibleTop = viewport?.offsetTop ?? 0;
  const visibleBottom = visibleTop + viewportHeight(viewport);

  const { container, insideFixed } = findScrollContainer(target);

  // A composer inside a non-scrolling fixed surface (ChatPage on mobile) is
  // positioned by that surface's own height (fixed bottom-0 / useIosKeyboardInset).
  // Without a scrollable ancestor, only fall back to document scrollIntoView in
  // the native WKWebView shell (preserving pre-existing native behavior without
  // scrolling wide tablet/landscape document flows that never reset on blur).
  if (!container) {
    releaseScrollPadding(overrideRef);
    if (insideFixed || !hasNativeCapability('keyboardResizesViewport')) return;
    const rect = target.getBoundingClientRect();
    if (rect.height <= 0 && rect.width <= 0) return;
    if (
      (rect.top < visibleTop - 1 || rect.bottom > visibleBottom + 1)
      && typeof target.scrollIntoView === 'function'
    ) {
      target.scrollIntoView({ block: 'end', inline: 'nearest' });
    }
    return;
  }

  const containerRect = container.getBoundingClientRect();
  // On mobile Safari, the locked shell keeps containerRect.bottom at full layout
  // height while the soft keyboard covers the bottom `keyboardOverlap` px.
  const keyboardOverlap = Math.max(0, Math.round(containerRect.bottom - visibleBottom));
  applySafariScrollPadding(
    container,
    keyboardOverlap > 0 ? keyboardOverlap + COMPOSER_BOTTOM_GAP : 0,
    overrideRef,
  );

  let safeBottom = visibleBottom;
  let bottomGap = COMPOSER_BOTTOM_GAP;
  // In native WKWebView, useNativeKeyboardOpen hides the bottom tab bar on
  // keyboard shrink; on mobile browsers (e.g. Android Chrome resizes-content),
  // the tab bar remains visible inside the shrunk viewport and must be cleared.
  if (!hasNativeCapability('keyboardResizesViewport')) {
    const tabBar = document.querySelector<HTMLElement>('[data-mobile-tab-bar]');
    if (tabBar && !tabBar.contains(target)) {
      const tabStyle = window.getComputedStyle(tabBar);
      if (tabStyle.display !== 'none' && tabStyle.visibility !== 'hidden') {
        const tabRect = tabBar.getBoundingClientRect();
        if (tabRect.height > 0 && tabRect.top > visibleTop && tabRect.top < safeBottom) {
          safeBottom = tabRect.top;
          bottomGap = TAB_BAR_CLEARANCE;
        }
      }
    }
  }

  const rect = target.getBoundingClientRect();
  if (rect.height <= 0 && rect.width <= 0) return;
  const visibleTopBound = Math.max(containerRect.top, visibleTop);
  const desiredBottom = safeBottom - bottomGap;
  let delta = 0;
  if (rect.bottom > desiredBottom + 1) {
    const needed = rect.bottom - desiredBottom;
    // Never push the top of the composer past the top of the visible scroll area.
    const maxDown = Math.max(0, rect.top - visibleTopBound);
    delta = Math.min(needed, maxDown);
  } else if (rect.top < visibleTopBound - 1) {
    delta = rect.top - visibleTopBound;
  }

  if (Math.abs(delta) <= 1) return;

  const nextTop = Math.max(0, container.scrollTop + delta);
  if (typeof container.scrollTo === 'function') {
    container.scrollTo({
      top: nextTop,
      behavior: options.smooth && !prefersReducedMotion() ? 'smooth' : 'auto',
    });
  } else {
    container.scrollTop = nextTop;
  }
}

/**
 * The native shell shrinks the whole WKWebView to `keyboardLayoutGuide`, so a
 * fixed phone tab bar would otherwise occupy the reduced viewport above the
 * keyboard. Hide that chrome only after a focused editor actually caused a
 * substantial viewport contraction. Focus alone is not enough: an attached
 * hardware keyboard leaves the tabs in place.
 */
export function useNativeKeyboardOpen(): boolean {
  const resizesViewport = hasNativeCapability('keyboardResizesViewport');
  const [open, setOpen] = useState(false);

  useEffect(() => {
    if (!resizesViewport) {
      return undefined;
    }

    const viewport = window.visualViewport;
    const mobile = window.matchMedia(MOBILE_QUERY);
    let baseline = viewportHeight(viewport);
    let baselineWidth = viewportLayoutWidth(viewport);
    let keyboardOpen = false;
    let syncFrame = 0;

    const sync = () => {
      syncFrame = 0;
      const height = viewportHeight(viewport);
      const width = viewportLayoutWidth(viewport);
      const editableFocused = isTextField(document.activeElement);

      if (!mobile.matches) {
        baseline = height;
        baselineWidth = width;
        keyboardOpen = false;
        setOpen(false);
        return;
      }

      if (Math.abs(width - baselineWidth) > VIEWPORT_GEOMETRY_EPSILON) {
        baselineWidth = width;
        // A known software keyboard can survive rotation. Keep that state until
        // the resized viewport recovers; a hardware-keyboard focus has no such
        // state and rebases without hiding the phone chrome.
        keyboardOpen = keyboardOpen && editableFocused;
        baseline = keyboardOpen
          ? height + SOFT_KEYBOARD_MIN_DELTA / viewportScale(viewport)
          : height;
        setOpen(keyboardOpen);
        return;
      }

      if (!editableFocused && !keyboardOpen) {
        baseline = height;
        baselineWidth = width;
        setOpen(false);
        return;
      }

      if (height > baseline) baseline = height;
      const delta = (baseline - height) * viewportScale(viewport);
      const next = delta > (keyboardOpen ? KEYBOARD_CLOSE_DELTA : SOFT_KEYBOARD_MIN_DELTA);
      keyboardOpen = next;
      if (!next && !editableFocused) baseline = height;
      setOpen(next);
    };

    const scheduleSync = () => {
      window.cancelAnimationFrame(syncFrame);
      syncFrame = window.requestAnimationFrame(sync);
    };

    viewport?.addEventListener('resize', scheduleSync);
    window.addEventListener('resize', scheduleSync);
    document.addEventListener('focusin', sync);
    document.addEventListener('focusout', sync);
    mobile.addEventListener('change', scheduleSync);
    sync();

    return () => {
      window.cancelAnimationFrame(syncFrame);
      viewport?.removeEventListener('resize', scheduleSync);
      window.removeEventListener('resize', scheduleSync);
      document.removeEventListener('focusin', sync);
      document.removeEventListener('focusout', sync);
      mobile.removeEventListener('change', scheduleSync);
    };
  }, [resizesViewport]);

  return resizesViewport && open;
}

/**
 * Keep the whole focused composer (including its bottom action row) above the
 * soft keyboard across native iOS WKWebView, mobile Safari, and mobile Chrome.
 *
 * No-op on non-touch desktop viewports. Returns a trigger callback so
 * programmatic focus (e.g. clicking a Home suggestion card while the composer
 * is already focused) re-runs the reveal without duplicating listeners.
 */
export function useKeepComposerAboveKeyboard(
  targetRef: RefObject<HTMLElement | null>,
): () => void {
  const triggerRef = useRef<() => void>(() => undefined);

  useEffect(() => {
    const target = targetRef.current;
    if (!target || !supportsSoftKeyboard()) {
      triggerRef.current = () => undefined;
      return undefined;
    }

    const viewport = window.visualViewport;
    const paddingOverride: { current: ScrollPaddingOverride | null } = { current: null };
    let tracking = false;
    let pressingInside = false;
    let raf = 0;
    let secondRaf = 0;
    let settleTimer = 0;
    let blurTimer = 0;
    let resizeObserver: ResizeObserver | null = null;

    const cancelPending = () => {
      window.cancelAnimationFrame(raf);
      window.cancelAnimationFrame(secondRaf);
      window.clearTimeout(settleTimer);
      raf = 0;
      secondRaf = 0;
      settleTimer = 0;
    };

    const staysInsideComposer = (node: EventTarget | null): boolean =>
      node instanceof Element && target.contains(node);

    const runReveal = (smooth: boolean) => {
      if (!target.isConnected) return;
      revealComposerInViewport(target, paddingOverride, {
        smooth,
        preservePadding: pressingInside || staysInsideComposer(document.activeElement),
        pressingInside,
      });
    };

    const scheduleImmediate = (smooth: boolean) => {
      window.cancelAnimationFrame(raf);
      window.cancelAnimationFrame(secondRaf);
      raf = window.requestAnimationFrame(() => {
        raf = 0;
        runReveal(smooth);
      });
    };

    const scheduleSettled = (smooth: boolean) => {
      window.clearTimeout(settleTimer);
      settleTimer = window.setTimeout(() => {
        settleTimer = 0;
        runReveal(smooth);
      }, VIEWPORT_SETTLE_MS);
    };

    const onViewportResize = () => {
      // Track rapid keyboard/WKWebView resize frames immediately without
      // smooth-scroll lag, then run one settled pass once animation lands.
      scheduleImmediate(false);
      scheduleSettled(true);
    };

    const onViewportScroll = () => {
      // Debounce visualViewport pan frames so we don't fight iOS mid-pan.
      scheduleSettled(true);
    };

    const onTargetResize = () => {
      // Typing wraps to a new line or staging an attachment grows the box:
      // keep the action row visible synchronously on the next frame.
      scheduleImmediate(false);
    };

    const startTracking = () => {
      window.clearTimeout(blurTimer);
      blurTimer = 0;
      if (!tracking) {
        tracking = true;
        viewport?.addEventListener('resize', onViewportResize);
        viewport?.addEventListener('scroll', onViewportScroll);
        window.addEventListener('resize', onViewportResize);
        if (typeof ResizeObserver !== 'undefined') {
          resizeObserver = new ResizeObserver(onTargetResize);
          resizeObserver.observe(target);
        }
      }
      window.cancelAnimationFrame(raf);
      window.cancelAnimationFrame(secondRaf);
      raf = window.requestAnimationFrame(() => {
        raf = 0;
        secondRaf = window.requestAnimationFrame(() => {
          secondRaf = 0;
          runReveal(true);
        });
      });
      scheduleSettled(true);
    };

    const stopTracking = () => {
      if (!tracking) {
        releaseScrollPadding(paddingOverride);
        return;
      }
      tracking = false;
      cancelPending();
      viewport?.removeEventListener('resize', onViewportResize);
      viewport?.removeEventListener('scroll', onViewportScroll);
      window.removeEventListener('resize', onViewportResize);
      resizeObserver?.disconnect();
      resizeObserver = null;
      releaseScrollPadding(paddingOverride);
    };

    const scheduleBlurRelease = () => {
      window.clearTimeout(blurTimer);
      blurTimer = window.setTimeout(() => {
        blurTimer = 0;
        if (pressingInside || staysInsideComposer(document.activeElement)) return;
        stopTracking();
      }, 120);
    };

    const onPressStart = () => {
      if (!tracking) return;
      pressingInside = true;
      window.clearTimeout(blurTimer);
      blurTimer = 0;
    };

    const onPressEnd = () => {
      if (!pressingInside) return;
      pressingInside = false;
      if (!staysInsideComposer(document.activeElement)) {
        scheduleBlurRelease();
      } else if (!isTextField(document.activeElement)) {
        runReveal(false);
      }
    };

    const onFocusIn = (event: FocusEvent) => {
      if (isTextField(event.target instanceof Element ? event.target : null)) {
        startTracking();
      } else if (tracking && staysInsideComposer(event.target)) {
        window.clearTimeout(blurTimer);
        blurTimer = 0;
      }
    };

    const onFocusOut = (event: FocusEvent) => {
      if (staysInsideComposer(event.relatedTarget)) return;
      if (pressingInside) return;
      scheduleBlurRelease();
    };

    triggerRef.current = () => {
      const active = document.activeElement;
      if (isTextField(active) && target.contains(active)) {
        startTracking();
      }
    };

    target.addEventListener('pointerdown', onPressStart, true);
    target.addEventListener('touchstart', onPressStart, true);
    window.addEventListener('pointerup', onPressEnd, true);
    window.addEventListener('pointercancel', onPressEnd, true);
    window.addEventListener('touchend', onPressEnd, true);
    window.addEventListener('touchcancel', onPressEnd, true);
    target.addEventListener('focusin', onFocusIn);
    target.addEventListener('focusout', onFocusOut);

    if (isTextField(document.activeElement) && target.contains(document.activeElement)) {
      startTracking();
    }

    return () => {
      triggerRef.current = () => undefined;
      pressingInside = false;
      window.clearTimeout(blurTimer);
      target.removeEventListener('pointerdown', onPressStart, true);
      target.removeEventListener('touchstart', onPressStart, true);
      window.removeEventListener('pointerup', onPressEnd, true);
      window.removeEventListener('pointercancel', onPressEnd, true);
      window.removeEventListener('touchend', onPressEnd, true);
      window.removeEventListener('touchcancel', onPressEnd, true);
      target.removeEventListener('focusin', onFocusIn);
      target.removeEventListener('focusout', onFocusOut);
      stopTracking();
    };
  }, [targetRef]);

  return useCallback(() => {
    triggerRef.current();
  }, []);
}
