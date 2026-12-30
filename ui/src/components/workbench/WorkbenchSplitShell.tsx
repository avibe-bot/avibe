// Shared desktop two-column independent-scroll shell for Workbench pages
// (Contacts, Mail, Intelligence, Skills, Waits/Harness).
//
// Below `splitAt` (phone or narrow desktop when `splitAt === 'lg'`), this shell
// renders as ordinary single-column document flow so mobile `#app-shell-scroll`,
// sticky headers, and single-column narrow desktop windows stay untouched.
// At and above `splitAt`, the header stays pinned, each column owns its own
// independent scroll box (`overscroll-behavior-y: contain`) extending natively
// into its outer horizontal gutter, Back/Forward restores both scroll offsets,
// header wheel events forward to the column beneath the cursor, and keyboard
// scroll keys work without clicking a column first.
import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  type CSSProperties,
  type HTMLAttributes,
  type ReactNode,
} from 'react';
import clsx from 'clsx';

import { desktopDragRegion } from '@/lib/desktopShell';
import { useRouteSurfaceWindowEvent } from '@/lib/routeSurfaceActivity';

import { isConversationShortcutBlocked } from './chatShortcuts';
import { readSplitScroll, rememberSplitScroll } from './workbenchSplitScrollMemory';
import './WorkbenchSplitShell.css';

export type SplitShellColumns = 'single' | 'equal' | 'mail' | 'detail-400' | 'detail-440';

export interface SplitAnchorTarget {
  /** Attribute name (e.g. `data-letter` or `data-thread`) matched by exact value without CSS selector escaping. */
  attr: string;
  value: string;
}

export interface WorkbenchSplitShellProps {
  /** Breakpoint where two-column independent scrolling activates (`md` = 768px, `lg` = 1024px). */
  splitAt?: 'md' | 'lg';
  /** Column width template in split mode. */
  columns: SplitShellColumns;
  /** Centered content max-width matching the page's header and columns. */
  maxWidth: '2xl' | '5xl' | '6xl' | '1180' | '1200';
  /** Gap below the pinned header in split mode (CSS length, default `1.25rem`). */
  headerGap?: string;
  /** Optional explicit override for whether split mode is active (useful for hooks/tests mocking desktop state). */
  isSplit?: boolean;
  /** Optional mobile-only strip rendered above the page header when not drilled into a detail view. */
  topStrip?: ReactNode;
  /** Pinned top header (title, subtitle, actions). */
  header: ReactNode;
  /** Optional classes on the pinned header wrapper. */
  headerClassName?: string;
  /** Optional pinned sub-header at the top of the left column (e.g. Mail search + tabs). */
  listHeader?: ReactNode;
  /** Optional classes on the pinned left sub-header wrapper. */
  listHeaderClassName?: string;
  /** Left column scrollable body. */
  list: ReactNode;
  /** Right column scrollable body (or desktop empty-state placeholder). */
  detail?: ReactNode;
  /** Whether a detail item is currently open (controls single-column drill-down visibility). */
  detailOpen?: boolean;
  /** Hide the left column in single-column mode while `detailOpen` is true. Default `true`. */
  hideListOnSingleDetail?: boolean;
  /** Hide the header in single-column mode while `detailOpen` is true. Default `true`. */
  hideHeaderOnSingleDetail?: boolean;
  /** When `detail` is falsy in split mode, collapse the grid to one full-width scrolling column. */
  collapseRightWhenEmpty?: boolean;
  /** Optional classes on the outer shell wrapper (used in single-column flow). */
  className?: string;
  /** Vertical gap between header and body in single-column mobile flow (default `gap-5`). */
  mobileGapClassName?: string;
  /** Optional classes on the left scrollable content wrapper. */
  listContentClassName?: string;
  /** Optional classes on the right scrollable content wrapper. */
  detailContentClassName?: string;
  /** Optional extra attributes on the outer shell element. */
  rootProps?: HTMLAttributes<HTMLDivElement>;
  /** Optional extra attributes on the detail scroll container (e.g. `data-mail-thread-pane=""`). */
  detailPaneProps?: HTMLAttributes<HTMLElement>;
  /** React Router `location.key` for Back/Forward scroll restoration of both panes.
   *  Note: `SettingsOverlayRouteSurface` renders `<Routes location={backgroundLocation}>`,
   *  so `useNavigationType()` always reports `'POP'` inside the live App. Restoration is
   *  therefore keyed solely on returning to a previously recorded `historyKey`. */
  historyKey?: string;
  /** Stable identity of the open detail item; changing it on a fresh navigation resets the detail pane to top. */
  detailKey?: string | null;
  /** Stable identity of the left list's tab/filter/settled-search scope; changing it resets the list to top. */
  listScopeKey?: string | null;
  /** Optional deep-link target inside the detail pane (e.g. `{ attr: 'data-letter', value: letterId }`). */
  detailAnchor?: SplitAnchorTarget | null;
  /** Optional deep-link target inside the list pane (e.g. `{ attr: 'data-thread', value: threadId }`). */
  listAnchor?: SplitAnchorTarget | null;
}

type PendingRestore = {
  readonly id: number;
  readonly key: string;
  readonly listTop: number;
  readonly detailTop: number;
  readonly listPending: boolean;
  readonly detailPending: boolean;
  readonly deadline: number;
};

let nextRestoreId = 0;

const RESTORE_TIMEOUT_MS = 2500;

function writePaneScrollTop(pane: HTMLElement, nextTop: number): void {
  const max = Math.max(0, pane.scrollHeight - pane.clientHeight);
  pane.scrollTop = Math.max(0, Math.min(max, nextTop));
}

function hasScrollableAncestorBetween(target: EventTarget | null, boundary: HTMLElement | null): boolean {
  if (!(target instanceof HTMLElement) || !boundary) return false;
  let cur: HTMLElement | null = target;
  while (cur && cur !== boundary) {
    const overflowY = getComputedStyle(cur).overflowY;
    if ((overflowY === 'auto' || overflowY === 'scroll') && cur.scrollHeight - cur.clientHeight > 1) {
      return true;
    }
    cur = cur.parentElement;
  }
  return false;
}

const MAX_WIDTH_CLASS: Record<WorkbenchSplitShellProps['maxWidth'], string> = {
  '2xl': 'max-w-2xl',
  '5xl': 'max-w-5xl',
  '6xl': 'max-w-6xl',
  '1180': 'max-w-[1180px]',
  '1200': 'max-w-[1200px]',
};

const INTERACTIVE_SELECTOR = [
  'input',
  'textarea',
  'select',
  'button',
  'a[href]',
  'summary',
  '[contenteditable=""]',
  '[contenteditable="true"]',
  '[role="button"]',
  '[role="link"]',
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
].join(', ');

function hasOpenInteractiveMenu(): boolean {
  if (typeof document === 'undefined') return false;
  const menus = document.querySelectorAll<HTMLElement>('[role="menu"]');
  for (const menu of menus) {
    if (menu.closest('[inert], [aria-hidden="true"]')) continue;
    if (menu.getAttribute('data-state') === 'closed') continue;
    return true;
  }
  return false;
}

const USER_INTERRUPT_EVENTS = ['wheel', 'touchstart', 'pointerdown', 'keydown'] as const;

function canScrollVertically(el: HTMLElement | null): el is HTMLElement {
  return el !== null && el.scrollHeight - el.clientHeight > 1;
}

function normalizeWheelDeltaY(event: WheelEvent, pageHeight: number): number {
  if (event.deltaMode === WheelEvent.DOM_DELTA_LINE) return event.deltaY * 16;
  if (event.deltaMode === WheelEvent.DOM_DELTA_PAGE) return event.deltaY * Math.max(120, pageHeight);
  return event.deltaY;
}

function findAnchorElement(pane: HTMLElement, anchor: SplitAnchorTarget): HTMLElement | null {
  const candidates = pane.querySelectorAll<HTMLElement>(`[${anchor.attr}]`);
  for (const el of candidates) {
    if (el.getAttribute(anchor.attr) === anchor.value) return el;
  }
  return null;
}

function scrollChildIntoPane(pane: HTMLElement, target: HTMLElement, mode: 'head' | 'nearest'): boolean {
  const paneRect = pane.getBoundingClientRect();
  const targetRect = target.getBoundingClientRect();
  if (paneRect.height <= 0 || targetRect.height <= 0) return false;
  const visibleTop = paneRect.top + 8;
  const visibleBottom = paneRect.bottom - 8;
  if (mode === 'head') {
    // If the target's top edge is already comfortably inside the pane, keep the current
    // position so a single long item doesn't push its own subject header off-screen.
    if (targetRect.top >= visibleTop && targetRect.top <= Math.max(visibleTop, visibleBottom - 60)) {
      return true;
    }
    const delta = targetRect.top - paneRect.top - 12;
    pane.scrollTop = Math.max(0, pane.scrollTop + delta);
    return true;
  }
  if (targetRect.top >= visibleTop && targetRect.bottom <= visibleBottom) return true;
  if (targetRect.top < visibleTop) {
    pane.scrollTop = Math.max(0, pane.scrollTop + (targetRect.top - visibleTop));
  } else if (targetRect.bottom > visibleBottom) {
    pane.scrollTop = Math.max(0, pane.scrollTop + (targetRect.bottom - visibleBottom));
  }
  return true;
}

export function WorkbenchSplitShell({
  splitAt = 'md',
  columns,
  maxWidth,
  headerGap,
  isSplit,
  topStrip,
  header,
  headerClassName,
  listHeader,
  listHeaderClassName,
  list,
  detail,
  detailOpen = false,
  hideListOnSingleDetail = true,
  hideHeaderOnSingleDetail = true,
  collapseRightWhenEmpty = false,
  className,
  mobileGapClassName = 'gap-5',
  listContentClassName,
  detailContentClassName,
  rootProps,
  detailPaneProps,
  historyKey,
  detailKey = null,
  listScopeKey = null,
  detailAnchor = null,
  listAnchor = null,
}: WorkbenchSplitShellProps) {
  const rootRef = useRef<HTMLDivElement | null>(null);
  const headerRef = useRef<HTMLDivElement | null>(null);
  const listHeaderRef = useRef<HTMLDivElement | null>(null);
  const listScrollRef = useRef<HTMLDivElement | null>(null);
  const detailScrollRef = useRef<HTMLElement | null>(null);
  const emptyRightRef = useRef<HTMLDivElement | null>(null);

  const hasMacTitlebar = desktopDragRegion() !== undefined;
  const singleDesktopColumn = columns === 'single' || (collapseRightWhenEmpty && !detail);
  const hasDetailPane = !singleDesktopColumn && Boolean(detail);
  const lastUsedPaneRef = useRef<'list' | 'detail'>(detailOpen ? 'detail' : 'list');
  const historyKeyRef = useRef<string | undefined>(historyKey);
  const prevHistoryKeyRef = useRef<string | undefined>(undefined);
  const prevDetailKeyRef = useRef<string | null | undefined>(undefined);
  const prevListScopeKeyRef = useRef<string | null | undefined>(undefined);
  const pendingRestoreRef = useRef<PendingRestore | null>(null);
  const stopRestoreListRef = useRef<(() => void) | null>(null);
  const stopRestoreDetailRef = useRef<(() => void) | null>(null);
  const stopAnchorListRef = useRef<(() => void) | null>(null);
  const stopAnchorDetailRef = useRef<(() => void) | null>(null);
  const popRestoredRef = useRef(false);
  const listAnchoredOnceRef = useRef(false);
  const prevListAnchorScopeRef = useRef<string | null | undefined>(undefined);

  const clearPendingFlag = useCallback((pane: 'list' | 'detail', expectedId?: number) => {
    const cur = pendingRestoreRef.current;
    if (!cur || (expectedId !== undefined && cur.id !== expectedId)) return;
    const nextList = pane === 'list' ? false : cur.listPending;
    const nextDetail = pane === 'detail' ? false : cur.detailPending;
    pendingRestoreRef.current = nextList || nextDetail
      ? { ...cur, listPending: nextList, detailPending: nextDetail }
      : null;
  }, []);

  const cancelPendingPane = useCallback((pane: 'list' | 'detail') => {
    clearPendingFlag(pane);
    if (pane === 'list') {
      stopRestoreListRef.current?.();
      stopAnchorListRef.current?.();
    } else {
      stopRestoreDetailRef.current?.();
      stopAnchorDetailRef.current?.();
    }
  }, [clearPendingFlag]);

  const detailAnchorAttr = detailAnchor?.attr ?? null;
  const detailAnchorValue = detailAnchor?.value ?? null;
  const listAnchorAttr = listAnchor?.attr ?? null;
  const listAnchorValue = listAnchor?.value ?? null;

  const isSplitActive = useCallback((): boolean => {
    if (isSplit !== undefined) return isSplit;
    if (typeof window !== 'undefined' && typeof window.matchMedia === 'function') {
      return window.matchMedia('(min-width: 768px)').matches;
    }
    const listEl = listScrollRef.current;
    return Boolean(listEl && getComputedStyle(listEl).overflowY !== 'visible');
  }, [isSplit]);

  const savePaneScroll = useCallback((key: string | undefined, pane: 'both' | 'list' | 'detail') => {
    if (!key || !isSplitActive()) return;
    const listEl = listScrollRef.current;
    if (!listEl) return;
    const active = pendingRestoreRef.current?.key === key ? pendingRestoreRef.current : null;
    const existing = readSplitScroll(key);
    const listTop = pane === 'detail' || active?.listPending
      ? (active?.listPending ? active.listTop : (existing?.listTop ?? listEl.scrollTop))
      : listEl.scrollTop;
    const detailTop = pane === 'list' || active?.detailPending
      ? (active?.detailPending ? active.detailTop : (existing?.detailTop ?? detailScrollRef.current?.scrollTop ?? 0))
      : (detailScrollRef.current?.scrollTop ?? 0);
    rememberSplitScroll(key, { listTop, detailTop });
  }, [isSplitActive]);

  useLayoutEffect(() => {
    historyKeyRef.current = historyKey;
  }, [historyKey]);

  // Snapshot attached scroll offsets before unmount (only while connected and non-clamped)
  // so navigating away to another route (e.g. Chat) preserves exact offsets on Back.
  useLayoutEffect(() => {
    const rootEl = rootRef.current;
    const listEl = listScrollRef.current;
    return () => {
      const key = historyKeyRef.current;
      const active = pendingRestoreRef.current?.key === key ? pendingRestoreRef.current : null;
      pendingRestoreRef.current = null;
      if (!key || !listEl || !listEl.isConnected || !isSplitActive()) return;
      const existing = readSplitScroll(key);
      const detailEl = rootEl?.querySelector<HTMLElement>('[data-split-detail-scroll]') ?? null;
      const listTop = active?.listPending
        ? active.listTop
        : listEl.scrollHeight - listEl.clientHeight > 1
          ? listEl.scrollTop
          : (existing?.listTop ?? listEl.scrollTop);
      const detailTop = active?.detailPending
        ? active.detailTop
        : detailEl && detailEl.isConnected && detailEl.scrollHeight - detailEl.clientHeight > 1
          ? detailEl.scrollTop
          : (existing?.detailTop ?? detailEl?.scrollTop ?? 0);
      rememberSplitScroll(key, { listTop, detailTop });
    };
  }, [isSplitActive]);

  // Track live scroll positions and last-interacted pane on both scroll containers.
  useEffect(() => {
    const listEl = listScrollRef.current;
    const detailEl = detailScrollRef.current;
    const onListScroll = () => {
      const active = pendingRestoreRef.current;
      if (!active || !active.listPending || active.key !== historyKeyRef.current) {
        lastUsedPaneRef.current = 'list';
        savePaneScroll(historyKeyRef.current, 'list');
      }
    };
    const onDetailScroll = () => {
      const active = pendingRestoreRef.current;
      if (!active || !active.detailPending || active.key !== historyKeyRef.current) {
        lastUsedPaneRef.current = 'detail';
        savePaneScroll(historyKeyRef.current, 'detail');
      }
    };
    const markList = () => {
      lastUsedPaneRef.current = 'list';
    };
    const markDetail = () => {
      lastUsedPaneRef.current = 'detail';
    };

    listEl?.addEventListener('scroll', onListScroll, { passive: true });
    listEl?.addEventListener('pointerdown', markList, { passive: true });
    listEl?.addEventListener('focusin', markList, { passive: true });
    detailEl?.addEventListener('scroll', onDetailScroll, { passive: true });
    detailEl?.addEventListener('pointerdown', markDetail, { passive: true });
    detailEl?.addEventListener('focusin', markDetail, { passive: true });

    return () => {
      listEl?.removeEventListener('scroll', onListScroll);
      listEl?.removeEventListener('pointerdown', markList);
      listEl?.removeEventListener('focusin', markList);
      detailEl?.removeEventListener('scroll', onDetailScroll);
      detailEl?.removeEventListener('pointerdown', markDetail);
      detailEl?.removeEventListener('focusin', markDetail);
    };
  }, [savePaneScroll, hasDetailPane]);

  // Coordinate per-history scroll restoration (Back/Forward), detail-change top reset,
  // and list-scope top reset (including settled Mail search changes).
  useLayoutEffect(() => {
    if (!isSplitActive()) {
      prevHistoryKeyRef.current = historyKey;
      prevDetailKeyRef.current = detailKey;
      prevListScopeKeyRef.current = listScopeKey;
      pendingRestoreRef.current = null;
      return undefined;
    }

    const listEl = listScrollRef.current;
    const detailEl = detailScrollRef.current;
    if (!listEl) return undefined;

    const prevKey = prevHistoryKeyRef.current;
    const prevDetail = prevDetailKeyRef.current;
    const prevScope = prevListScopeKeyRef.current;

    const isFirstRun = prevKey === undefined && prevDetail === undefined && prevScope === undefined;
    const keyChanged = historyKey !== prevKey;
    const detailChanged = !isFirstRun && detailKey !== prevDetail;
    const scopeChanged = !isFirstRun && listScopeKey !== prevScope;

    // Snapshot the outgoing entry's scroll positions before applying any reset.
    // Note: when `detailChanged` (or `scopeChanged`), React has ALREADY committed the
    // incoming DOM (e.g. a shorter loading skeleton) before this layout effect ran, so
    // the browser may have clamped the pane's `scrollTop` down to 0. Prefer the live-
    // recorded offset (or unfinished arrival target) for any pane whose contents swapped.
    if (prevKey && keyChanged) {
      const prevActive = pendingRestoreRef.current?.key === prevKey ? pendingRestoreRef.current : null;
      const prevSaved = readSplitScroll(prevKey);
      rememberSplitScroll(prevKey, {
        listTop: prevActive?.listPending
          ? prevActive.listTop
          : scopeChanged
            ? (prevSaved?.listTop ?? listEl.scrollTop)
            : listEl.scrollTop,
        detailTop: prevActive?.detailPending
          ? prevActive.detailTop
          : detailChanged
            ? (prevSaved?.detailTop ?? detailEl?.scrollTop ?? 0)
            : (detailEl?.scrollTop ?? prevSaved?.detailTop ?? 0),
      });
      pendingRestoreRef.current = null;
    }

    prevHistoryKeyRef.current = historyKey;
    prevDetailKeyRef.current = detailKey;
    prevListScopeKeyRef.current = listScopeKey;

    const cleanups: Array<() => void> = [];

    // 1. Arrival at a previously visited history entry (Back/Forward, or remounting
    //    after leaving for Chat): an arrival stays active until both panes reach their
    //    saved offsets, user interaction cancels them, or the 2.5s deadline expires.
    //    Re-runs on the same entry during that window (e.g. the right pane mounting
    //    250ms later, or `detailKey` resolving from `friend:<id>` to an own-Avibe key)
    //    continue restoring the saved offsets instead of clobbering them with 0 / 0.
    let active: PendingRestore | null = null;
    if (isFirstRun || keyChanged) {
      const saved = historyKey ? readSplitScroll(historyKey) : undefined;
      popRestoredRef.current = saved !== undefined;
      if (saved !== undefined && historyKey) {
        if (saved.listTop === 0 && listEl.scrollTop !== 0) {
          listEl.scrollTop = 0;
        }
        if (detailEl && saved.detailTop === 0 && detailEl.scrollTop !== 0) {
          detailEl.scrollTop = 0;
        }
        const candidate: PendingRestore = {
          id: ++nextRestoreId,
          key: historyKey,
          listTop: saved.listTop,
          detailTop: saved.detailTop,
          listPending: saved.listTop > 0,
          detailPending: saved.detailTop > 0,
          deadline: Date.now() + RESTORE_TIMEOUT_MS,
        };
        active = candidate.listPending || candidate.detailPending ? candidate : null;
        pendingRestoreRef.current = active;
      } else {
        pendingRestoreRef.current = null;
      }
    } else {
      const existing = pendingRestoreRef.current;
      if (existing && existing.key === historyKey && (existing.listPending || existing.detailPending)) {
        if (Date.now() < existing.deadline) {
          let nextExisting = existing;
          // A new list scope (e.g. settled Mail search) ends restoration for the list
          // while letting the detail pane finish its own pending restoration.
          if (scopeChanged) {
            nextExisting = { ...existing, listPending: false };
            listEl.scrollTop = 0;
            listAnchoredOnceRef.current = false;
            rememberSplitScroll(existing.key, {
              listTop: 0,
              detailTop: nextExisting.detailPending ? nextExisting.detailTop : (detailEl?.scrollTop ?? 0),
            });
          }
          active = nextExisting.listPending || nextExisting.detailPending ? nextExisting : null;
          pendingRestoreRef.current = active;
        } else {
          pendingRestoreRef.current = null;
        }
      }
    }

    if (active) {
      const restoreId = active.id;
      const restoreDeadline = active.deadline;
      const disconnectIfDone = () => {
        const cur = pendingRestoreRef.current;
        if (!cur || cur.id !== restoreId || (!cur.listPending && !cur.detailPending)) {
          observer?.disconnect();
          mutation?.disconnect();
        }
      };

      const apply = () => {
        const cur = pendingRestoreRef.current;
        if (!cur || cur.id !== restoreId) {
          observer?.disconnect();
          mutation?.disconnect();
          return;
        }
        let nextListPending = cur.listPending;
        let nextDetailPending = cur.detailPending;
        if (nextListPending) {
          listEl.scrollTop = cur.listTop;
          const maxList = Math.max(0, listEl.scrollHeight - listEl.clientHeight);
          if (maxList >= cur.listTop - 1) {
            nextListPending = false;
          }
        }
        if (detailEl && nextDetailPending) {
          detailEl.scrollTop = cur.detailTop;
          const maxDetail = Math.max(0, detailEl.scrollHeight - detailEl.clientHeight);
          if (maxDetail >= cur.detailTop - 1) {
            nextDetailPending = false;
          }
        }
        if (nextListPending !== cur.listPending || nextDetailPending !== cur.detailPending) {
          pendingRestoreRef.current = nextListPending || nextDetailPending
            ? { ...cur, listPending: nextListPending, detailPending: nextDetailPending }
            : null;
        }
        disconnectIfDone();
      };

      const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(apply);
      const mutation = typeof MutationObserver === 'undefined' ? null : new MutationObserver(apply);

      apply();

      const afterFirst = pendingRestoreRef.current;
      if (afterFirst && afterFirst.id === restoreId && (afterFirst.listPending || afterFirst.detailPending)) {
        if (observer) {
          observer.observe(listEl);
          if (listEl.firstElementChild) observer.observe(listEl.firstElementChild);
          if (detailEl) {
            observer.observe(detailEl);
            if (detailEl.firstElementChild) observer.observe(detailEl.firstElementChild);
          }
        }
        if (mutation) {
          mutation.observe(listEl, { childList: true, subtree: true });
          if (detailEl) mutation.observe(detailEl, { childList: true, subtree: true });
        }
        const frame = requestAnimationFrame(apply);
        const remainingMs = Math.max(0, restoreDeadline - Date.now());
        const timer = window.setTimeout(() => {
          if (pendingRestoreRef.current?.id === restoreId) {
            pendingRestoreRef.current = null;
          }
          disconnectIfDone();
        }, remainingMs);
        const stopList = () => {
          clearPendingFlag('list', restoreId);
          disconnectIfDone();
        };
        const stopDetail = () => {
          clearPendingFlag('detail', restoreId);
          disconnectIfDone();
        };
        stopRestoreListRef.current = stopList;
        stopRestoreDetailRef.current = stopDetail;
        for (const evt of USER_INTERRUPT_EVENTS) {
          listEl.addEventListener(evt, stopList, { passive: true, capture: true });
          detailEl?.addEventListener(evt, stopDetail, { passive: true, capture: true });
        }
        cleanups.push(() => {
          if (stopRestoreListRef.current === stopList) stopRestoreListRef.current = null;
          if (stopRestoreDetailRef.current === stopDetail) stopRestoreDetailRef.current = null;
          cancelAnimationFrame(frame);
          window.clearTimeout(timer);
          observer?.disconnect();
          mutation?.disconnect();
          for (const evt of USER_INTERRUPT_EVENTS) {
            listEl.removeEventListener(evt, stopList, true);
            detailEl?.removeEventListener(evt, stopDetail, true);
          }
        });
      }
    } else if (!(popRestoredRef.current && (isFirstRun || keyChanged))) {
      // 2. Normal navigation (or settled post-arrival update): switching list scope
      //    (including settled Mail search) resets left list; switching detail starts
      //    the right column at its top while leaving the left column untouched.
      if (scopeChanged) {
        cancelPendingPane('list');
        listEl.scrollTop = 0;
        listAnchoredOnceRef.current = false;
      }
      if (detailChanged && detailEl) {
        detailEl.scrollTop = 0;
        if (detailKey !== null) {
          lastUsedPaneRef.current = 'detail';
        }
      } else if (isFirstRun && detailKey !== null) {
        lastUsedPaneRef.current = 'detail';
      }

      if (historyKey) {
        rememberSplitScroll(historyKey, {
          listTop: listEl.scrollTop,
          detailTop: detailEl?.scrollTop ?? 0,
        });
      }
    }

    return () => {
      for (const cleanup of cleanups) cleanup();
    };
  }, [
    cancelPendingPane,
    clearPendingFlag,
    isSplitActive,
    savePaneScroll,
    historyKey,
    detailKey,
    listScopeKey,
    hasDetailPane,
  ]);

  // Deep-link anchor inside the detail pane (e.g. `?open=<olderLetterId>`):
  // independent of `listAnchor` so resolving the thread row id in the list never
  // cancels a pending detail-anchor wait while sequential fetches load the thread.
  useLayoutEffect(() => {
    if (!isSplitActive() || popRestoredRef.current) return undefined;
    if (!detailAnchorAttr || !detailAnchorValue) return undefined;
    const detailEl = detailScrollRef.current;
    if (!detailEl) return undefined;

    const anchor: SplitAnchorTarget = { attr: detailAnchorAttr, value: detailAnchorValue };
    let stopped = false;
    let frame = 0;

    const stop = () => {
      if (stopped) return;
      stopped = true;
      if (stopAnchorDetailRef.current === stop) stopAnchorDetailRef.current = null;
      cancelAnimationFrame(frame);
      observer?.disconnect();
      mutation?.disconnect();
      for (const evt of USER_INTERRUPT_EVENTS) {
        detailEl.removeEventListener(evt, stop, true);
      }
    };

    const tryAnchor = () => {
      if (stopped) return;
      if (detailEl.scrollTop > 0) {
        stop();
        return;
      }
      const target = findAnchorElement(detailEl, anchor);
      if (!target) return;
      if (scrollChildIntoPane(detailEl, target, 'head')) {
        stop();
      }
    };

    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(tryAnchor);
    const mutation = typeof MutationObserver === 'undefined' ? null : new MutationObserver(tryAnchor);
    tryAnchor();
    if (stopped) return undefined;

    stopAnchorDetailRef.current = stop;
    observer?.observe(detailEl);
    mutation?.observe(detailEl, { childList: true, subtree: true });
    frame = requestAnimationFrame(tryAnchor);
    for (const evt of USER_INTERRUPT_EVENTS) {
      detailEl.addEventListener(evt, stop, { passive: true, capture: true });
    }
    return stop;
  }, [isSplitActive, historyKey, detailKey, detailAnchorAttr, detailAnchorValue, hasDetailPane]);

  // Initial deep-link anchor inside the left list (e.g. arriving directly at `?view=mail&open=<id>`):
  // independent of detail loading, bringing the highlighted row into view once if below the fold.
  useLayoutEffect(() => {
    if (prevListAnchorScopeRef.current !== listScopeKey) {
      prevListAnchorScopeRef.current = listScopeKey;
      listAnchoredOnceRef.current = false;
    }
    if (!isSplitActive() || popRestoredRef.current) return undefined;
    if (!listAnchorAttr || !listAnchorValue || listAnchoredOnceRef.current) return undefined;
    const listEl = listScrollRef.current;
    if (!listEl || listEl.scrollTop > 0) return undefined;

    const anchor: SplitAnchorTarget = { attr: listAnchorAttr, value: listAnchorValue };
    let stopped = false;
    let frame = 0;

    const stop = () => {
      if (stopped) return;
      stopped = true;
      if (stopAnchorListRef.current === stop) stopAnchorListRef.current = null;
      cancelAnimationFrame(frame);
      observer?.disconnect();
      mutation?.disconnect();
      for (const evt of USER_INTERRUPT_EVENTS) {
        listEl.removeEventListener(evt, stop, true);
      }
    };

    const tryListAnchor = () => {
      if (stopped) return;
      if (listEl.scrollTop > 0) {
        stop();
        return;
      }
      const target = findAnchorElement(listEl, anchor);
      if (!target) return;
      if (scrollChildIntoPane(listEl, target, 'nearest')) {
        listAnchoredOnceRef.current = true;
        stop();
      }
    };

    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(tryListAnchor);
    const mutation = typeof MutationObserver === 'undefined' ? null : new MutationObserver(tryListAnchor);
    tryListAnchor();
    if (stopped) return undefined;

    stopAnchorListRef.current = stop;
    observer?.observe(listEl);
    mutation?.observe(listEl, { childList: true, subtree: true });
    frame = requestAnimationFrame(tryListAnchor);
    for (const evt of USER_INTERRUPT_EVENTS) {
      listEl.addEventListener(evt, stop, { passive: true, capture: true });
    }
    return stop;
  }, [isSplitActive, historyKey, listScopeKey, listAnchorAttr, listAnchorValue]);

  // Forward wheel events over non-scrollable surfaces — the pinned page header, the
  // pinned left list header, an empty right column (Contacts with nothing selected),
  // and a non-overflowing right pane (Mail's empty state or a short card) — to the
  // scrollable column. Scrollable columns themselves keep zero non-passive wheel
  // listeners so native WKWebView compositor scrolling and overscroll containment hold.
  const hasListHeader = Boolean(listHeader);
  useEffect(() => {
    const headerEl = headerRef.current;
    const listHeaderEl = listHeaderRef.current;
    const emptyRightEl = emptyRightRef.current;
    const detailEl = hasDetailPane ? detailScrollRef.current : null;

    const pickTargetForHeader = (clientX: number): HTMLElement | null => {
      const listEl = listScrollRef.current;
      const currentDetail = detailScrollRef.current;
      if (!currentDetail) return canScrollVertically(listEl) ? listEl : null;
      const detailRect = currentDetail.getBoundingClientRect();
      const overDetail = detailRect.width > 0 && clientX >= detailRect.left;
      if (overDetail && canScrollVertically(currentDetail)) {
        return currentDetail;
      }
      if (canScrollVertically(listEl)) return listEl;
      return canScrollVertically(currentDetail) ? currentDetail : null;
    };

    const forwardToList = (event: WheelEvent, guardDetail = false) => {
      if (!isSplitActive() || event.ctrlKey || event.deltaY === 0) return;
      if (Math.abs(event.deltaY) < Math.abs(event.deltaX)) return;
      if (guardDetail) {
        const currentDetail = detailScrollRef.current;
        if (canScrollVertically(currentDetail) || hasScrollableAncestorBetween(event.target, currentDetail)) {
          return;
        }
      }
      const listEl = listScrollRef.current;
      if (!canScrollVertically(listEl)) return;
      const dy = normalizeWheelDeltaY(event, listEl.clientHeight);
      if (dy === 0) return;
      event.preventDefault();
      cancelPendingPane('list');
      listEl.scrollTop += dy;
      lastUsedPaneRef.current = 'list';
      savePaneScroll(historyKeyRef.current, 'list');
    };

    const handleHeaderWheel = (event: WheelEvent) => {
      if (!isSplitActive() || event.ctrlKey || event.deltaY === 0) return;
      if (Math.abs(event.deltaY) < Math.abs(event.deltaX)) return;
      const target = pickTargetForHeader(event.clientX);
      if (!target) return;
      const dy = normalizeWheelDeltaY(event, target.clientHeight);
      if (dy === 0) return;
      event.preventDefault();
      const pane = target === detailScrollRef.current ? 'detail' : 'list';
      cancelPendingPane(pane);
      target.scrollTop += dy;
      lastUsedPaneRef.current = pane;
      savePaneScroll(historyKeyRef.current, pane);
    };

    const handleListHeaderWheel = (event: WheelEvent) => forwardToList(event, false);
    const handleEmptyRightWheel = (event: WheelEvent) => forwardToList(event, false);
    const handleNonScrollableDetailWheel = (event: WheelEvent) => forwardToList(event, true);

    // Imperatively attach the detail wheel forwarder ONLY while `detailEl` cannot
    // scroll vertically, detaching it immediately once detail content overflows.
    let detailWheelAttached = false;
    const syncDetailWheel = () => {
      if (!detailEl) return;
      const shouldAttach = detailEl.scrollHeight - detailEl.clientHeight <= 1;
      if (shouldAttach === detailWheelAttached) return;
      if (shouldAttach) {
        detailEl.addEventListener('wheel', handleNonScrollableDetailWheel, { passive: false });
      } else {
        detailEl.removeEventListener('wheel', handleNonScrollableDetailWheel);
      }
      detailWheelAttached = shouldAttach;
    };

    headerEl?.addEventListener('wheel', handleHeaderWheel, { passive: false });
    listHeaderEl?.addEventListener('wheel', handleListHeaderWheel, { passive: false });
    emptyRightEl?.addEventListener('wheel', handleEmptyRightWheel, { passive: false });
    syncDetailWheel();

    const detailObserver = detailEl && typeof ResizeObserver !== 'undefined' ? new ResizeObserver(syncDetailWheel) : null;
    const detailMutation = detailEl && typeof MutationObserver !== 'undefined' ? new MutationObserver(syncDetailWheel) : null;
    if (detailEl) {
      detailObserver?.observe(detailEl);
      if (detailEl.firstElementChild) detailObserver?.observe(detailEl.firstElementChild);
      detailMutation?.observe(detailEl, { childList: true, subtree: true });
    }

    return () => {
      headerEl?.removeEventListener('wheel', handleHeaderWheel);
      listHeaderEl?.removeEventListener('wheel', handleListHeaderWheel);
      emptyRightEl?.removeEventListener('wheel', handleEmptyRightWheel);
      if (detailEl && detailWheelAttached) {
        detailEl.removeEventListener('wheel', handleNonScrollableDetailWheel);
      }
      detailObserver?.disconnect();
      detailMutation?.disconnect();
    };
  }, [cancelPendingPane, isSplitActive, hasListHeader, hasDetailPane, detailKey, savePaneScroll]);

  // Route Space / PageDown / PageUp / ArrowDown / ArrowUp / Home / End to the last-used
  // column when focus is not in an interactive or editable control (so keyboard scrolling
  // still works without clicking inside a column first).
  useRouteSurfaceWindowEvent('keydown', (event) => {
    if (!isSplitActive() || event.defaultPrevented) return;
    if (event.metaKey || event.ctrlKey || event.altKey) return;
    if (event.shiftKey && event.key !== ' ') return;

    const key = event.key;
    if (
      key !== ' ' &&
      key !== 'PageDown' &&
      key !== 'PageUp' &&
      key !== 'ArrowDown' &&
      key !== 'ArrowUp' &&
      key !== 'Home' &&
      key !== 'End'
    ) {
      return;
    }

    if (isConversationShortcutBlocked(event.target instanceof Element ? event.target : null) || hasOpenInteractiveMenu()) {
      return;
    }

    const active = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    if (active && active !== document.body && active !== document.documentElement) {
      if (active.isContentEditable || active.matches(INTERACTIVE_SELECTOR) || active.closest(INTERACTIVE_SELECTOR)) {
        return;
      }
      if (rootRef.current && !rootRef.current.contains(active)) {
        return;
      }
    }

    const listEl = listScrollRef.current;
    const detailEl = detailScrollRef.current;

    let target: HTMLElement | null = null;
    if (active && detailEl?.contains(active)) {
      target = detailEl;
    } else if (active && listEl?.contains(active)) {
      target = listEl;
    } else {
      const preferred = lastUsedPaneRef.current === 'detail' ? detailEl : listEl;
      const fallback = lastUsedPaneRef.current === 'detail' ? listEl : detailEl;
      if (canScrollVertically(preferred)) target = preferred;
      else if (canScrollVertically(fallback)) target = fallback;
    }

    if (!canScrollVertically(target)) return;

    const pageStep = Math.max(120, Math.round(target.clientHeight * 0.85));
    let nextTop: number | null = null;
    if (key === 'ArrowDown') nextTop = target.scrollTop + 48;
    else if (key === 'ArrowUp') nextTop = target.scrollTop - 48;
    else if (key === 'PageDown') nextTop = target.scrollTop + pageStep;
    else if (key === 'PageUp') nextTop = target.scrollTop - pageStep;
    else if (key === ' ') nextTop = target.scrollTop + (event.shiftKey ? -pageStep : pageStep);
    else if (key === 'Home') nextTop = 0;
    else if (key === 'End') nextTop = target.scrollHeight;

    if (nextTop === null) return;
    event.preventDefault();
    const pane = target === detailEl ? 'detail' : 'list';
    cancelPendingPane(pane);
    writePaneScrollTop(target, nextTop);
    lastUsedPaneRef.current = pane;
    savePaneScroll(historyKeyRef.current, pane);
  });

  const hideOnSingleClass = splitAt === 'lg' ? 'max-lg:hidden' : 'max-md:hidden';
  const showDetailOnSingleClass = !detailOpen ? hideOnSingleClass : undefined;
  const maxWClass = MAX_WIDTH_CLASS[maxWidth];
  const innerStyle = headerGap ? ({ '--wb-split-header-gap': headerGap } as CSSProperties) : undefined;

  return (
    <div
      ref={rootRef}
      data-split-shell=""
      data-split-at={splitAt}
      data-split-columns={columns}
      data-split-max={maxWidth}
      data-split-mac-titlebar={hasMacTitlebar ? 'true' : undefined}
      data-split-single={singleDesktopColumn ? 'true' : undefined}
      {...rootProps}
      className={clsx(
        'wb-split-shell mx-auto flex flex-col py-2 md:mx-0 md:max-w-none md:py-0',
        maxWClass,
        className,
        rootProps?.className,
      )}
    >
      <div
        className={clsx(
          'wb-split-inner flex flex-col md:gap-0',
          mobileGapClassName,
        )}
        style={innerStyle}
      >
        {topStrip && !detailOpen ? (
          <div className={splitAt === 'lg' ? 'lg:hidden' : 'md:hidden'}>{topStrip}</div>
        ) : null}

        <div
          ref={headerRef}
          data-split-header=""
          data-split-hide-below={detailOpen && hideHeaderOnSingleDetail ? splitAt : undefined}
          className={clsx(
            'wb-split-header',
            detailOpen && hideHeaderOnSingleDetail && hideOnSingleClass,
            headerClassName,
          )}
        >
          {header}
        </div>

        <div className="wb-split-body flex flex-col gap-5">
          <div
            data-split-hide-below={detailOpen && hideListOnSingleDetail ? splitAt : undefined}
            className={clsx(
              'wb-split-col flex min-w-0 flex-col gap-3',
              detailOpen && hideListOnSingleDetail && hideOnSingleClass,
            )}
          >
            {listHeader ? (
              <div
                ref={listHeaderRef}
                data-split-list-header=""
                className={clsx('wb-split-list-header flex flex-col gap-3', listHeaderClassName)}
              >
                {listHeader}
              </div>
            ) : null}
            <div
              ref={listScrollRef}
              data-split-list-scroll=""
              className="wb-split-list-scroll"
            >
              <div className={clsx('flex min-w-0 flex-col gap-5', listContentClassName)}>
                {list}
              </div>
            </div>
          </div>

          {hasDetailPane ? (
            <aside
              ref={detailScrollRef}
              data-split-detail-scroll=""
              data-split-hide-below={!detailOpen ? splitAt : undefined}
              {...detailPaneProps}
              className={clsx(
                'wb-split-detail-scroll min-w-0',
                showDetailOnSingleClass,
                detailPaneProps?.className,
              )}
            >
              <div className={clsx('flex min-w-0 flex-col', detailContentClassName)}>
                {detail}
              </div>
            </aside>
          ) : !singleDesktopColumn ? (
            <div
              ref={emptyRightRef}
              data-split-empty-right=""
              aria-hidden="true"
              className={clsx('hidden min-h-0 min-w-0', splitAt === 'lg' ? 'lg:block' : 'md:block')}
            />
          ) : null}
        </div>
      </div>
    </div>
  );
}
