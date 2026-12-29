import { WORKBENCH_LIST_PAGE_SIZE } from './workbenchListPageSize';

export const MOBILE_SESSION_PAGE_SIZE = WORKBENCH_LIST_PAGE_SIZE;
export const APP_SHELL_SCROLL_ID = 'app-shell-scroll';

export type MobileProjectsVisibleCounts = Record<string, number>;

export type MobileProjectsListSnapshot = {
  visibleCounts: MobileProjectsVisibleCounts;
  scrollTop: number;
};

const EMPTY_SNAPSHOT: MobileProjectsListSnapshot = { visibleCounts: {}, scrollTop: 0 };

let snapshot: MobileProjectsListSnapshot = EMPTY_SNAPSHOT;
let heldForChatReturn = false;

// Per-place scroll memory for `/topics/:place`, kept separate from the `/projects`
// preview list's own position so returning from chat restores the all-topics page
// without disturbing the Workbench tab's saved offset.
const placeScrollTops = new Map<string, number>();
let heldPlaceForChatReturn = false;
let archivedScrollTop = 0;
let archivedLoadedCount = 0;
let archivedSearchQuery = '';
let heldArchivedForChatReturn = false;

// The scroll position also outlives the document, in this tab only
// (sessionStorage), because the list can come back in a new one: a tab the
// browser discarded in the background reloads the conversation, and going back
// then loads the list afresh. Only the position: how far each project was
// revealed belongs to the document that revealed it.
const SCROLL_KEY = 'avibe.projects-list.scroll.v1';
// Whether this document has a list position of its own yet. Until it does, the
// one a previous document of this tab stored is the one to restore.
let rememberedInDocument = false;
// The stored position this document inherited: undefined until read, null once
// there is none or it has been restored.
let inheritedScrollTop: number | null | undefined;

function storeScrollTop(top: number): void {
  rememberedInDocument = true;
  try {
    window.sessionStorage.setItem(SCROLL_KEY, String(top));
  } catch {
    // Without storage a new document simply opens the list at the top.
  }
}

function forgetStoredScrollTop(): void {
  rememberedInDocument = true;
  inheritedScrollTop = null;
  try {
    window.sessionStorage.removeItem(SCROLL_KEY);
  } catch {
    // Nothing stored to forget.
  }
}

/** The position a previous document of this tab left the list at, when this
 *  document has none of its own, until ``consumeInheritedProjectsListScroll``. */
export function inheritedProjectsListScroll(): number | null {
  if (inheritedScrollTop === undefined) {
    inheritedScrollTop = null;
    if (!rememberedInDocument) {
      try {
        const top = Number(window.sessionStorage.getItem(SCROLL_KEY) ?? Number.NaN);
        if (Number.isFinite(top) && top > 0) inheritedScrollTop = top;
      } catch {
        // No storage, nothing inherited.
      }
    }
  }
  return inheritedScrollTop;
}

/** The inherited position was restored, or given up: it is not restored again. */
export function consumeInheritedProjectsListScroll(): void {
  inheritedScrollTop = null;
}

export function isChatRoutePath(pathname: string): boolean {
  return pathname.startsWith('/chat/');
}

export function isProjectsRoutePath(pathname: string): boolean {
  return pathname === '/projects';
}

export function isTopicsPlaceRoutePath(pathname: string): boolean {
  return pathname.startsWith('/topics/') && pathname !== '/topics/new';
}

export function isArchivedRoutePath(pathname: string): boolean {
  return pathname === '/archived';
}

/** Whether the phone's Workbench bottom tab is active for `pathname`.
 *  `/projects` and `/archived` stay under Workbench in both modes; with the
 *  topic-list switch on, `/topics/:place` stays under Workbench while
 *  `/topics/new` is full-screen. */
export function isWorkbenchTabPath(pathname: string, topicListEnabled: boolean): boolean {
  if (isProjectsRoutePath(pathname) || isArchivedRoutePath(pathname)) return true;
  return topicListEnabled && isTopicsPlaceRoutePath(pathname);
}

export function visibleSessionCountFor(
  counts: MobileProjectsVisibleCounts,
  projectId: string,
  pageSize: number = MOBILE_SESSION_PAGE_SIZE,
): number {
  return counts[projectId] ?? pageSize;
}

export function revealMoreVisibleCount(
  currentCount: number,
  pageSize: number = MOBILE_SESSION_PAGE_SIZE,
): number {
  return currentCount + pageSize;
}

export function clearProjectVisibleCount(
  counts: MobileProjectsVisibleCounts,
  projectId: string,
): MobileProjectsVisibleCounts {
  if (!(projectId in counts)) return counts;
  const next = { ...counts };
  delete next[projectId];
  return next;
}

export function readMobileProjectsListSnapshot(): MobileProjectsListSnapshot {
  return snapshot;
}

export function writeMobileProjectsListSnapshot(next: MobileProjectsListSnapshot): void {
  snapshot = {
    visibleCounts: { ...next.visibleCounts },
    scrollTop: Number.isFinite(next.scrollTop) ? Math.max(0, next.scrollTop) : 0,
  };
  storeScrollTop(snapshot.scrollTop);
}

export function holdMobileProjectsListForChatReturn(next: MobileProjectsListSnapshot): void {
  writeMobileProjectsListSnapshot(next);
  heldForChatReturn = true;
}

export function markMobileProjectsListRestored(): void {
  heldForChatReturn = false;
}

export function rememberMobileProjectsListOnPageLeave(current: MobileProjectsListSnapshot): void {
  if (heldForChatReturn) return;
  writeMobileProjectsListSnapshot(current);
}

export function rememberMobileProjectsListScroll(scrollTop: number): void {
  if (heldForChatReturn) return;
  snapshot = {
    ...snapshot,
    scrollTop: Number.isFinite(scrollTop) ? Math.max(0, scrollTop) : 0,
  };
  storeScrollTop(snapshot.scrollTop);
}

export function rememberMobileProjectsListCounts(visibleCounts: MobileProjectsVisibleCounts): void {
  if (heldForChatReturn) return;
  snapshot = {
    ...snapshot,
    visibleCounts: { ...visibleCounts },
  };
}

export function readTopicsPlaceScroll(placeKey: string): number {
  return placeScrollTops.get(placeKey) ?? 0;
}

export function rememberTopicsPlaceScroll(placeKey: string, scrollTop: number): void {
  if (heldPlaceForChatReturn) return;
  placeScrollTops.set(placeKey, Number.isFinite(scrollTop) ? Math.max(0, scrollTop) : 0);
}

export function holdTopicsPlaceForChatReturn(placeKey: string, scrollTop: number): void {
  placeScrollTops.set(placeKey, Number.isFinite(scrollTop) ? Math.max(0, scrollTop) : 0);
  heldPlaceForChatReturn = true;
}

export function markTopicsPlaceRestored(): void {
  heldPlaceForChatReturn = false;
}

export function readArchivedScroll(): number {
  return archivedScrollTop;
}

export function readArchivedLoadedCount(): number {
  return archivedLoadedCount;
}

export function readArchivedSearchQuery(): string {
  return archivedSearchQuery;
}

export function rememberArchivedScroll(scrollTop: number): void {
  if (heldArchivedForChatReturn) return;
  archivedScrollTop = Number.isFinite(scrollTop) ? Math.max(0, scrollTop) : 0;
}

export function rememberArchivedLoadedCount(count: number): void {
  if (heldArchivedForChatReturn) return;
  archivedLoadedCount = Number.isFinite(count) ? Math.max(0, Math.floor(count)) : 0;
}

export function rememberArchivedSearchQuery(query: string): void {
  if (heldArchivedForChatReturn) return;
  archivedSearchQuery = query;
}

export function holdArchivedForChatReturn(
  scrollTop: number,
  loadedCount?: number,
  searchQuery?: string,
): void {
  archivedScrollTop = Number.isFinite(scrollTop) ? Math.max(0, scrollTop) : 0;
  if (loadedCount !== undefined && Number.isFinite(loadedCount)) {
    archivedLoadedCount = Math.max(0, Math.floor(loadedCount));
  }
  if (searchQuery !== undefined) {
    archivedSearchQuery = searchQuery;
  }
  heldArchivedForChatReturn = true;
}

export function markArchivedRestored(): void {
  heldArchivedForChatReturn = false;
}

export function forgetMobileProjectsListUnlessPreserved(pathname: string): void {
  // A topic not yet begun is on the way from this list to its chat, and back.
  if (pathname === '/topics/new') return;
  // Chat, a place's full topic list, and /archived are details of this list:
  // keep the revealed window and scroll position. Any other route is a real departure.
  if (!isTopicsPlaceRoutePath(pathname) && !isChatRoutePath(pathname)) {
    placeScrollTops.clear();
    heldPlaceForChatReturn = false;
  }
  if (!isArchivedRoutePath(pathname) && !isChatRoutePath(pathname)) {
    archivedScrollTop = 0;
    archivedLoadedCount = 0;
    archivedSearchQuery = '';
    heldArchivedForChatReturn = false;
  }
  if (
    isProjectsRoutePath(pathname) ||
    isChatRoutePath(pathname) ||
    isTopicsPlaceRoutePath(pathname) ||
    isArchivedRoutePath(pathname)
  ) {
    return;
  }
  snapshot = EMPTY_SNAPSHOT;
  heldForChatReturn = false;
  forgetStoredScrollTop();
}

export function isMobileProjectsListHeldForChatReturn(): boolean {
  return heldForChatReturn;
}

export function clearMobileProjectsListSnapshot(): void {
  snapshot = EMPTY_SNAPSHOT;
  heldForChatReturn = false;
  placeScrollTops.clear();
  heldPlaceForChatReturn = false;
  archivedScrollTop = 0;
  archivedLoadedCount = 0;
  archivedSearchQuery = '';
  heldArchivedForChatReturn = false;
  forgetStoredScrollTop();
}

type ScrollOwner = {
  scrollTop: number;
  scrollHeight?: number;
  clientHeight?: number;
  addEventListener?(type: 'scroll', listener: () => void, options?: { passive?: boolean }): void;
  removeEventListener?(type: 'scroll', listener: () => void): void;
};

export function readAppShellScrollTop(el: ScrollOwner | null | undefined): number {
  const top = el?.scrollTop;
  return typeof top === 'number' && Number.isFinite(top) ? Math.max(0, top) : 0;
}

export function writeAppShellScrollTop(el: ScrollOwner | null | undefined, top: number): void {
  if (!el) return;
  el.scrollTop = Number.isFinite(top) ? Math.max(0, top) : 0;
}

export function appShellScrollElement(
  root: { getElementById(id: string): ScrollOwner | null } | null = typeof document === 'undefined' ? null : document,
): ScrollOwner | null {
  return root?.getElementById(APP_SHELL_SCROLL_ID) ?? null;
}

/**
 * IntersectionObserver root for pages inside `#app-shell-scroll`: uses the shell
 * element only while it scrolls by itself (`overflow-y: auto` or `scroll`), else
 * `null` so the observer measures against the window viewport.
 */
export function appShellIntersectionRoot(
  root: { getElementById(id: string): ScrollOwner | null } | null = typeof document === 'undefined' ? null : document,
): Element | null {
  const el = appShellScrollElement(root);
  if (!el || typeof Element === 'undefined' || !(el instanceof Element)) return null;
  if (typeof window === 'undefined' || typeof window.getComputedStyle !== 'function') return null;
  const overflowY = window.getComputedStyle(el).overflowY;
  return overflowY === 'auto' || overflowY === 'scroll' ? el : null;
}

export type ActiveScrollSurface =
  | { kind: 'element'; element: HTMLElement }
  | { kind: 'window' };

/** Active scroll surface for AppShell routes: `#app-shell-scroll` when it scrolls
 *  internally (phone `< md`, or bare test scrollers), and `window` on desktop where
 *  `#app-shell-scroll` is `overflow-y: visible`. */
export function resolveAppShellScrollSurface(): ActiveScrollSurface {
  if (typeof document === 'undefined') return { kind: 'window' };
  const el = document.getElementById(APP_SHELL_SCROLL_ID);
  if (el && typeof window !== 'undefined' && typeof window.getComputedStyle === 'function') {
    const overflowY = window.getComputedStyle(el).overflowY;
    if (overflowY === 'auto' || overflowY === 'scroll') {
      return { kind: 'element', element: el };
    }
    // In jsdom without Tailwind stylesheets, an unstyled `#app-shell-scroll` test
    // div reports initial `visible` while `matchMedia('(min-width: 768px)')` is
    // false; treat it as the active scroller unless explicitly marked visible.
    const desktop = Boolean(window.matchMedia?.('(min-width: 768px)').matches);
    if (!desktop && el.style.overflowY !== 'visible') {
      return { kind: 'element', element: el };
    }
  }
  return { kind: 'window' };
}

export function readScrollSurfaceTop(surface: ActiveScrollSurface): number {
  if (surface.kind === 'element') return readAppShellScrollTop(surface.element);
  if (typeof window === 'undefined') return 0;
  const top = window.scrollY || document.scrollingElement?.scrollTop || 0;
  return Number.isFinite(top) ? Math.max(0, top) : 0;
}

export function writeScrollSurfaceTop(surface: ActiveScrollSurface, top: number): void {
  const safe = Number.isFinite(top) ? Math.max(0, top) : 0;
  if (surface.kind === 'element') {
    writeAppShellScrollTop(surface.element, safe);
    return;
  }
  if (typeof document !== 'undefined' && document.scrollingElement) {
    document.scrollingElement.scrollTop = safe;
  }
  if (typeof window !== 'undefined' && typeof window.scrollTo === 'function' && window.scrollY !== safe) {
    try {
      window.scrollTo(0, safe);
    } catch {
      // jsdom does not implement window.scrollTo; scrollingElement above handled it.
    }
  }
}

export function readScrollSurfaceViewport(surface: ActiveScrollSurface): { top: number; height: number } {
  if (surface.kind === 'element') {
    const rect = surface.element.getBoundingClientRect();
    const fallbackH = typeof window !== 'undefined' ? window.innerHeight || 768 : 768;
    return { top: rect.top, height: surface.element.clientHeight || rect.height || fallbackH };
  }
  return { top: 0, height: typeof window !== 'undefined' ? window.innerHeight || 768 : 768 };
}

export function subscribeScrollSurface(surface: ActiveScrollSurface, listener: () => void): () => void {
  if (surface.kind === 'element') {
    surface.element.addEventListener('scroll', listener, { passive: true });
    return () => surface.element.removeEventListener('scroll', listener);
  }
  if (typeof window === 'undefined') return () => undefined;
  window.addEventListener('scroll', listener, { passive: true });
  return () => window.removeEventListener('scroll', listener);
}
