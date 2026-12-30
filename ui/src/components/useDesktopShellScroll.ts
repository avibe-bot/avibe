import { useCallback, useEffect, useLayoutEffect, useRef, type RefObject } from 'react';
import { isConversationShortcutBlocked } from './workbench/chatShortcuts';
import { useRouteSurfaceWindowEvent } from '../lib/routeSurfaceActivity';
import {
  readDesktopShellScroll,
  writeDesktopShellScroll,
} from './desktopShellScrollMemory';
import { consumeInboxScrollClaim } from './workbench/useInboxScrollRestoration';

const LINE_STEP_PX = 72;
const WHEEL_LINE_PX = 40;
const RESTORE_TIMEOUT_MS = 2500;
const HASH_SCROLL_TIMEOUT_MS = 2500;
const HASH_TOP_GAP_PX = 12;

const INTERACTIVE_SELECTOR = [
  'input',
  'textarea',
  'select',
  'button',
  'a[href]',
  'summary',
  '[role="tab"]',
  '[role="tablist"]',
  '[role="listbox"]',
  '[role="option"]',
  '[role="menu"]',
  '[role="menuitem"]',
  '[role="combobox"]',
  '[role="slider"]',
  '[role="switch"]',
  '[role="checkbox"]',
  '[role="radio"]',
  '[role="textbox"]',
  '[role="spinbutton"]',
].join(',');

export interface UseDesktopShellScrollOptions {
  mainRef: RefObject<HTMLElement | null>;
  dragRegionRef: RefObject<HTMLElement | null>;
  /** True when `<main id="app-shell-scroll">` owns desktop scrolling (decided from `surfaceLocation`). */
  active: boolean;
  /** True on desktop widths (`md+`, `>= 768px`). */
  isDesktop: boolean;
  /** True while Settings overlays the retained surface (suspends background keyboard scroll). */
  settingsOpen: boolean;
  /** `surfaceLocation.key` — stable while Settings opens and closes over the page. */
  historyKey: string;
  /** `surfaceLocation.pathname`. */
  pathname: string;
  /** `surfaceLocation.hash` (e.g. `#row-42`) for deep-linked rows. */
  hash: string;
}

interface PendingRestore {
  key: string;
  target: number;
  cleanup: () => void;
}

function isScrollableOverflow(value: string): boolean {
  return value === 'auto' || value === 'scroll' || value === 'overlay';
}

function hasScrollableAncestorBetween(node: HTMLElement, stopAt: HTMLElement): boolean {
  let cursor: HTMLElement | null = node;
  while (cursor && cursor !== stopAt) {
    const style = getComputedStyle(cursor);
    if (
      (isScrollableOverflow(style.overflowY) && cursor.scrollHeight > cursor.clientHeight + 1)
      || (isScrollableOverflow(style.overflowX) && cursor.scrollWidth > cursor.clientWidth + 1)
    ) {
      return true;
    }
    cursor = cursor.parentElement;
  }
  return false;
}

function hasOpenInteractiveMenu(doc: Document): boolean {
  for (const overlay of doc.querySelectorAll<HTMLElement>('[role="menu"], [role="dialog"]:not([data-window-id])')) {
    if (overlay.closest('[inert], [aria-hidden="true"]')) continue;
    if (overlay.dataset.state === 'closed') continue;
    const style = getComputedStyle(overlay);
    if (style.display !== 'none' && style.visibility !== 'hidden') {
      return true;
    }
  }
  return false;
}

function readTitlebarInsetPx(el: HTMLElement): number {
  const raw = getComputedStyle(el).getPropertyValue('--shell-titlebar-inset').trim();
  const parsed = Number.parseFloat(raw);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : 0;
}

function findHashTarget(main: HTMLElement, hash: string): HTMLElement | null {
  const raw = hash.startsWith('#') ? hash.slice(1) : hash;
  if (!raw) return null;
  let decoded = raw;
  try {
    decoded = decodeURIComponent(raw);
  } catch {
    // Keep raw fragment when malformed percent-encoding appears in the URL.
  }
  const doc = main.ownerDocument;
  const byId = doc.getElementById(decoded);
  if (byId && main.contains(byId)) return byId;
  if (typeof CSS !== 'undefined' && typeof CSS.escape === 'function') {
    const escaped = CSS.escape(decoded);
    const byName = main.querySelector<HTMLElement>(`[name="${escaped}"]`);
    if (byName) return byName;
  }
  return null;
}

function scrollHashTargetIntoMain(main: HTMLElement, target: HTMLElement): number {
  const mainRect = main.getBoundingClientRect();
  const targetRect = target.getBoundingClientRect();
  const titlebarInset = readTitlebarInsetPx(main);
  const scrollMarginTop = Number.parseFloat(getComputedStyle(target).scrollMarginTop) || 0;
  const clearance = Math.max(scrollMarginTop, titlebarInset + HASH_TOP_GAP_PX);
  const desired = Math.max(0, Math.round(main.scrollTop + targetRect.top - mainRect.top - clearance));
  const maxScroll = Math.max(0, main.scrollHeight - main.clientHeight);
  const clamped = Math.min(desired, maxScroll);
  main.scrollTop = clamped;
  return clamped;
}

function isBareModifierKey(key: string): boolean {
  return key === 'Shift' || key === 'Control' || key === 'Alt' || key === 'Meta';
}

function normalizeWheelDeltaY(event: WheelEvent, pageHeight: number): number {
  if (event.deltaMode === WheelEvent.DOM_DELTA_LINE) return event.deltaY * WHEEL_LINE_PX;
  if (event.deltaMode === WheelEvent.DOM_DELTA_PAGE) return event.deltaY * Math.max(120, pageHeight);
  return event.deltaY;
}

/**
 * Coordinates desktop `<main id="app-shell-scroll">` scrolling across
 * `/agents`, `/skills`, `/vaults`, and `/inbox`:
 * - Locks `html`/`body`/`#root` via `data-desktop-shell-scroll` (`@media (min-width: 768px)`)
 *   so `window` has `maxY=0` and phones (`< 768px`) stay untouched.
 * - Restores per-`surfaceLocation.key` scroll position on Back/Forward (yielding
 *   to `useInboxScrollRestoration` on Inbox -> Chat returns) and resets new
 *   entries to `0` (or scrolls `#hash` targets into view).
 * - Handles focus-less keyboard scrolling (`Space`, `PageDown`/`PageUp`,
 *   `ArrowDown`/`ArrowUp`, `Home`/`End`) without fighting inputs, buttons,
 *   dialogs, menus, Settings, sidebar focus, or nested scrollers.
 * - Forwards vertical wheel gestures over the fixed macOS `DesktopDragRegion`
 *   into `<main>` while leaving `<main>` itself free of non-passive wheel listeners.
 */
export function useDesktopShellScroll({
  mainRef,
  dragRegionRef,
  active,
  isDesktop,
  settingsOpen,
  historyKey,
  pathname,
  hash,
}: UseDesktopShellScrollOptions): void {
  const enabled = active && isDesktop;
  const activeKeyRef = useRef<string | null>(null);
  const liveScrollRef = useRef<{ key: string; top: number } | null>(null);
  const pendingRestoreRef = useRef<PendingRestore | null>(null);
  const pendingHashCleanupRef = useRef<(() => void) | null>(null);
  const prevHashForKeyRef = useRef<{ key: string; hash: string } | null>(null);
  const prevSettingsOpenRef = useRef(settingsOpen);
  const settingsSavedScrollRef = useRef<{ key: string; top: number } | null>(null);

  const cancelPendingRestore = useCallback(() => {
    const pending = pendingRestoreRef.current;
    if (!pending) return;
    pendingRestoreRef.current = null;
    pending.cleanup();
  }, []);

  const cancelPendingHash = useCallback(() => {
    const cleanup = pendingHashCleanupRef.current;
    if (!cleanup) return;
    pendingHashCleanupRef.current = null;
    cleanup();
  }, []);

  const startRestore = useCallback((main: HTMLElement, entryKey: string, target: number) => {
    cancelPendingRestore();
    if (target <= 0) {
      main.scrollTop = 0;
      liveScrollRef.current = { key: entryKey, top: 0 };
      return;
    }

    let cancelled = false;
    let rafId = 0;
    let timerId = 0;
    let resizeObserver: ResizeObserver | null = null;
    let mutationObserver: MutationObserver | null = null;
    const doc = main.ownerDocument;
    const ownerInputs = ['wheel', 'touchstart', 'pointerdown'] as const;

    const onDocKeyDown = (event: KeyboardEvent) => {
      if (isBareModifierKey(event.key)) return;
      stop();
    };

    const stop = () => {
      if (cancelled) return;
      cancelled = true;
      cancelAnimationFrame(rafId);
      window.clearTimeout(timerId);
      resizeObserver?.disconnect();
      mutationObserver?.disconnect();
      ownerInputs.forEach((event) => main.removeEventListener(event, stop, true));
      doc.removeEventListener('keydown', onDocKeyDown, true);
      if (pendingRestoreRef.current?.key === entryKey) {
        pendingRestoreRef.current = null;
      }
    };

    const apply = () => {
      if (cancelled) return;
      const maxScroll = Math.max(0, main.scrollHeight - main.clientHeight);
      if (maxScroll <= 0) return;
      const next = Math.min(target, maxScroll);
      main.scrollTop = next;
      if (maxScroll >= target) {
        liveScrollRef.current = { key: entryKey, top: target };
        writeDesktopShellScroll(entryKey, target);
        stop();
      }
    };

    pendingRestoreRef.current = { key: entryKey, target, cleanup: stop };
    ownerInputs.forEach((event) => main.addEventListener(event, stop, { passive: true, capture: true }));
    doc.addEventListener('keydown', onDocKeyDown, { passive: true, capture: true });

    if (typeof ResizeObserver !== 'undefined') {
      resizeObserver = new ResizeObserver(apply);
      resizeObserver.observe(main);
      const firstChild = main.firstElementChild;
      if (firstChild) resizeObserver.observe(firstChild);
    }
    if (typeof MutationObserver !== 'undefined') {
      mutationObserver = new MutationObserver(apply);
      mutationObserver.observe(main, { childList: true, subtree: true });
    }
    timerId = window.setTimeout(stop, RESTORE_TIMEOUT_MS);
    apply();
    if (!cancelled) {
      rafId = requestAnimationFrame(apply);
    }
  }, [cancelPendingRestore]);

  const startHashScroll = useCallback((main: HTMLElement, entryKey: string, targetHash: string) => {
    cancelPendingHash();
    if (!targetHash) return;

    let cancelled = false;
    let rafId = 0;
    let followUpRafId = 0;
    let timerId = 0;
    let resizeObserver: ResizeObserver | null = null;
    let mutationObserver: MutationObserver | null = null;
    const doc = main.ownerDocument;
    const ownerInputs = ['wheel', 'touchstart', 'pointerdown'] as const;

    const onDocKeyDown = (event: KeyboardEvent) => {
      if (isBareModifierKey(event.key)) return;
      finish();
    };

    const finish = () => {
      if (cancelled) return;
      cancelled = true;
      cancelAnimationFrame(rafId);
      cancelAnimationFrame(followUpRafId);
      window.clearTimeout(timerId);
      resizeObserver?.disconnect();
      mutationObserver?.disconnect();
      ownerInputs.forEach((event) => main.removeEventListener(event, finish, true));
      doc.removeEventListener('keydown', onDocKeyDown, true);
      if (pendingHashCleanupRef.current === finish) {
        pendingHashCleanupRef.current = null;
      }
    };

    const attempt = () => {
      if (cancelled) return;
      const target = findHashTarget(main, targetHash);
      if (!target) return;
      const top = scrollHashTargetIntoMain(main, target);
      liveScrollRef.current = { key: entryKey, top };
      writeDesktopShellScroll(entryKey, top);
      cancelAnimationFrame(followUpRafId);
      followUpRafId = requestAnimationFrame(() => {
        if (cancelled) return;
        const settledTarget = findHashTarget(main, targetHash);
        if (settledTarget) {
          const settledTop = scrollHashTargetIntoMain(main, settledTarget);
          liveScrollRef.current = { key: entryKey, top: settledTop };
          writeDesktopShellScroll(entryKey, settledTop);
        }
        finish();
      });
    };

    pendingHashCleanupRef.current = finish;
    ownerInputs.forEach((event) => main.addEventListener(event, finish, { passive: true, capture: true }));
    doc.addEventListener('keydown', onDocKeyDown, { passive: true, capture: true });

    if (typeof ResizeObserver !== 'undefined') {
      resizeObserver = new ResizeObserver(attempt);
      resizeObserver.observe(main);
    }
    if (typeof MutationObserver !== 'undefined') {
      mutationObserver = new MutationObserver(attempt);
      mutationObserver.observe(main, { childList: true, subtree: true });
    }
    timerId = window.setTimeout(finish, HASH_SCROLL_TIMEOUT_MS);
    attempt();
    if (!cancelled) {
      rafId = requestAnimationFrame(attempt);
    }
  }, [cancelPendingHash]);

  // Keep `data-desktop-shell-scroll` synced on <html> whenever this shell is on
  // a desktop inner-scroll route. CSS gates the lock with `@media (min-width: 768px)`
  // so phones and phone widths are never affected even before media-query hydration.
  useLayoutEffect(() => {
    if (!active) return;
    const root = document.documentElement;
    root.setAttribute('data-desktop-shell-scroll', '');
    return () => {
      root.removeAttribute('data-desktop-shell-scroll');
    };
  }, [active]);

  // Track live scroll positions passively on <main> while active on desktop.
  // Suspended while Settings overlays the retained route: SettingsOverlayRouteSurface
  // hides the background `<Routes>` wrapper with `display: none`, which collapses
  // `<main>`'s scrollHeight and causes the browser to clamp `scrollTop` to 0.
  useEffect(() => {
    const main = mainRef.current;
    if (!enabled || settingsOpen || !main) return;
    const onScroll = () => {
      const key = activeKeyRef.current;
      if (!key) return;
      if (pendingRestoreRef.current?.key === key) return;
      const top = Math.max(0, Math.round(main.scrollTop));
      liveScrollRef.current = { key, top };
      writeDesktopShellScroll(key, top);
    };
    main.addEventListener('scroll', onScroll, { passive: true });
    return () => {
      main.removeEventListener('scroll', onScroll);
    };
  }, [enabled, mainRef, settingsOpen]);

  // Save outgoing entry position, restore Back/Forward position, reset fresh
  // routes to 0, recover scroll after Settings overlay closes, or land on a
  // `#hash` row target.
  useLayoutEffect(() => {
    const main = mainRef.current;
    const wasSettingsOpen = prevSettingsOpenRef.current;
    prevSettingsOpenRef.current = settingsOpen;

    if (!enabled || !main) {
      const outgoingKey = activeKeyRef.current;
      if (outgoingKey) {
        const outgoingTop = settingsSavedScrollRef.current?.key === outgoingKey
          ? settingsSavedScrollRef.current.top
          : pendingRestoreRef.current?.key === outgoingKey
            ? pendingRestoreRef.current.target
            : liveScrollRef.current?.key === outgoingKey
              ? liveScrollRef.current.top
              : main
                ? Math.max(0, Math.round(main.scrollTop))
                : 0;
        writeDesktopShellScroll(outgoingKey, outgoingTop);
      }
      cancelPendingRestore();
      cancelPendingHash();
      activeKeyRef.current = null;
      liveScrollRef.current = null;
      prevHashForKeyRef.current = null;
      settingsSavedScrollRef.current = null;
      return;
    }

    const prevKey = activeKeyRef.current;
    const keyChanged = prevKey !== historyKey;

    if (keyChanged) {
      if (prevKey) {
        const outgoingTop = settingsSavedScrollRef.current?.key === prevKey
          ? settingsSavedScrollRef.current.top
          : pendingRestoreRef.current?.key === prevKey
            ? pendingRestoreRef.current.target
            : liveScrollRef.current?.key === prevKey
              ? liveScrollRef.current.top
              : Math.max(0, Math.round(main.scrollTop));
        writeDesktopShellScroll(prevKey, outgoingTop);
      }

      cancelPendingRestore();
      cancelPendingHash();
      settingsSavedScrollRef.current = null;
      activeKeyRef.current = historyKey;
      liveScrollRef.current = null;
      prevHashForKeyRef.current = { key: historyKey, hash };

      // Yield 100% to Inbox's row-anchored restoration when returning from Chat
      // or a First-letter route so the two scroll restorers never fight.
      if (pathname === '/inbox' && consumeInboxScrollClaim(historyKey)) {
        return;
      }

      const saved = readDesktopShellScroll(historyKey);
      if (saved === null) {
        // Fresh navigation: reset the shared <main> container to 0, then land
        // on any `#hash` row anchor if present.
        main.scrollTop = 0;
        liveScrollRef.current = { key: historyKey, top: 0 };
        writeDesktopShellScroll(historyKey, 0);
        if (hash) {
          startHashScroll(main, historyKey, hash);
        }
        return;
      }

      if (settingsOpen) {
        settingsSavedScrollRef.current = { key: historyKey, top: saved };
        return;
      }

      startRestore(main, historyKey, saved);
      return;
    }

    // Same surface history entry: Settings opened over the page — snapshot the
    // pre-overlay scroll offset before SettingsOverlayRouteSurface's `display: none`
    // wrapper collapses `<main>`'s scrollHeight to 0.
    if (!wasSettingsOpen && settingsOpen) {
      const savedTop = pendingRestoreRef.current?.key === historyKey
        ? pendingRestoreRef.current.target
        : liveScrollRef.current?.key === historyKey
          ? liveScrollRef.current.top
          : Math.max(0, Math.round(main.scrollTop));
      settingsSavedScrollRef.current = { key: historyKey, top: savedTop };
      writeDesktopShellScroll(historyKey, savedTop);
      cancelPendingRestore();
      cancelPendingHash();
      return;
    }

    // Same surface history entry: Settings closed — restore the exact scroll
    // offset once the retained route wrapper switches back from `display: none`.
    if (wasSettingsOpen && !settingsOpen) {
      const saved = settingsSavedScrollRef.current?.key === historyKey
        ? settingsSavedScrollRef.current.top
        : readDesktopShellScroll(historyKey);
      settingsSavedScrollRef.current = null;
      if (saved !== null) {
        startRestore(main, historyKey, saved);
      }
      return;
    }

    // Same history entry: handle in-page `#hash` changes cleanly.
    const prevHash = prevHashForKeyRef.current;
    if (!prevHash || prevHash.key !== historyKey || prevHash.hash !== hash) {
      prevHashForKeyRef.current = { key: historyKey, hash };
      if (hash) {
        cancelPendingRestore();
        startHashScroll(main, historyKey, hash);
      }
    }
  }, [
    cancelPendingHash,
    cancelPendingRestore,
    enabled,
    hash,
    historyKey,
    mainRef,
    pathname,
    settingsOpen,
    startHashScroll,
    startRestore,
  ]);

  // Preserve unfinished restore target or live offset if AppShell itself unmounts.
  useLayoutEffect(() => () => {
    const outgoingKey = activeKeyRef.current;
    if (outgoingKey) {
      const main = mainRef.current;
      const outgoingTop = settingsSavedScrollRef.current?.key === outgoingKey
        ? settingsSavedScrollRef.current.top
        : pendingRestoreRef.current?.key === outgoingKey
          ? pendingRestoreRef.current.target
          : liveScrollRef.current?.key === outgoingKey
            ? liveScrollRef.current.top
            : main
              ? Math.max(0, Math.round(main.scrollTop))
              : 0;
      writeDesktopShellScroll(outgoingKey, outgoingTop);
    }
    cancelPendingRestore();
    cancelPendingHash();
  }, [cancelPendingHash, cancelPendingRestore, mainRef]);

  // Focus-less keyboard scrolling on `<main id="app-shell-scroll">`.
  const handleKeyDown = useCallback((event: KeyboardEvent) => {
    const main = mainRef.current;
    if (!main) return;
    if (event.defaultPrevented || event.metaKey || event.ctrlKey || event.altKey) return;
    if (event.shiftKey && event.key !== ' ') return;

    const isScrollKey =
      event.key === ' '
      || event.key === 'PageDown'
      || event.key === 'PageUp'
      || event.key === 'ArrowDown'
      || event.key === 'ArrowUp'
      || event.key === 'Home'
      || event.key === 'End';
    if (!isScrollKey) return;

    if (isConversationShortcutBlocked(event.target instanceof Element ? event.target : null)) return;
    const doc = main.ownerDocument;
    if (hasOpenInteractiveMenu(doc)) return;
    // Never double-handle keys on a page whose own split shell manages them.
    if (main.querySelector('[data-split-shell]')) return;

    const activeEl = doc.activeElement;
    if (activeEl instanceof HTMLElement && activeEl !== doc.body && activeEl !== doc.documentElement) {
      if (
        activeEl.isContentEditable
        || activeEl.matches(INTERACTIVE_SELECTOR)
        || activeEl.closest(INTERACTIVE_SELECTOR)
      ) {
        return;
      }
      if (!main.contains(activeEl)) return;
      if (hasScrollableAncestorBetween(activeEl, main)) return;
    }

    const maxScroll = Math.max(0, main.scrollHeight - main.clientHeight);
    if (maxScroll <= 1) return;

    const pageStep = Math.max(120, Math.round(main.clientHeight * 0.85));
    let nextTop: number;
    switch (event.key) {
      case ' ':
        nextTop = event.shiftKey ? main.scrollTop - pageStep : main.scrollTop + pageStep;
        break;
      case 'PageDown':
        nextTop = main.scrollTop + pageStep;
        break;
      case 'PageUp':
        nextTop = main.scrollTop - pageStep;
        break;
      case 'ArrowDown':
        nextTop = main.scrollTop + LINE_STEP_PX;
        break;
      case 'ArrowUp':
        nextTop = main.scrollTop - LINE_STEP_PX;
        break;
      case 'Home':
        nextTop = 0;
        break;
      case 'End':
        nextTop = maxScroll;
        break;
      default:
        return;
    }

    event.preventDefault();
    cancelPendingRestore();
    cancelPendingHash();
    const clamped = Math.max(0, Math.min(maxScroll, Math.round(nextTop)));
    main.scrollTop = clamped;
    const key = activeKeyRef.current;
    if (key) {
      liveScrollRef.current = { key, top: clamped };
      writeDesktopShellScroll(key, clamped);
    }
  }, [cancelPendingHash, cancelPendingRestore, mainRef]);

  useRouteSurfaceWindowEvent('keydown', handleKeyDown, enabled && !settingsOpen);

  // Handle native `hashchange` events (e.g. plain `<a href="#row">` links or
  // direct `window.location.hash` updates) so targets also clear the titlebar.
  useEffect(() => {
    const main = mainRef.current;
    if (!enabled || settingsOpen || !main) return;
    const onHashChange = () => {
      const nextHash = window.location.hash;
      const key = activeKeyRef.current;
      if (!nextHash || !key) return;
      cancelPendingRestore();
      startHashScroll(main, key, nextHash);
    };
    window.addEventListener('hashchange', onHashChange);
    return () => {
      window.removeEventListener('hashchange', onHashChange);
    };
  }, [cancelPendingRestore, enabled, mainRef, settingsOpen, startHashScroll]);

  // Forward vertical wheel events over the fixed top macOS drag strip into
  // `<main id="app-shell-scroll">` without putting any non-passive listener on `<main>`.
  useEffect(() => {
    const dragRegion = dragRegionRef.current;
    if (!enabled || settingsOpen || !dragRegion) return;
    const onWheel = (event: WheelEvent) => {
      const main = mainRef.current;
      if (!main) return;
      if (event.ctrlKey || event.defaultPrevented) return;
      const dy = normalizeWheelDeltaY(event, main.clientHeight);
      if (dy === 0 || Math.abs(event.deltaX) > Math.abs(event.deltaY)) return;
      const maxScroll = Math.max(0, main.scrollHeight - main.clientHeight);
      if (maxScroll <= 1) return;
      const nextTop = Math.max(0, Math.min(maxScroll, main.scrollTop + dy));
      event.preventDefault();
      cancelPendingRestore();
      cancelPendingHash();
      main.scrollTop = nextTop;
    };
    dragRegion.addEventListener('wheel', onWheel, { passive: false });
    return () => {
      dragRegion.removeEventListener('wheel', onWheel);
    };
  }, [cancelPendingHash, cancelPendingRestore, dragRegionRef, enabled, mainRef, settingsOpen]);
}
