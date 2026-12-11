import {
  createContext,
  use,
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useSyncExternalStore,
} from 'react';

import type { AppId } from '../apps/registry';
import { useRouteSurfaceActive } from '../lib/routeSurfaceActivity';
import { useLatestRef } from '@/lib/useLatestRef';

// One open app window. Bounds are in CSS px relative to the window LAYER (the
// workbench main area, right of the sidebar). z drives stacking + focus order.
export interface WindowBounds {
  x: number;
  y: number;
  width: number;
  height: number;
}

export interface WindowInstance {
  id: string;
  appId: AppId;
  /** Optional per-instance title override (e.g. an open file path); falls back to the app's titleKey. */
  title?: string;
  /** Per-instance launch params surfaced to the app body (e.g. the file an Editor window opens). */
  params?: Record<string, unknown>;
  bounds: WindowBounds;
  z: number;
  minimized: boolean;
  maximized: boolean;
  // Bounds captured before a maximize, restored on un-maximize.
  restoreBounds?: WindowBounds;
}

export interface OpenAppOptions {
  /** Activate the deterministic existing App identity without replacing its body. */
  reuse?: boolean;
  title?: string;
  bounds?: Partial<WindowBounds>;
  params?: Record<string, unknown>;
}

/** Stable action methods — identity never changes on window geometry/focus churn. */
export interface WindowManagerActions {
  /**
   * Tell the shell a window is coming to the front so it can clear whatever hides the
   * window layer (Settings does). `useWindowManager` / `useWindowManagerActions` call
   * this for you from `openApp`, `focus`, `restore`, and `toggleMaximize` when the caller
   * is entitled to it; there is no reason to call it directly, and the provider's raw
   * methods deliberately do not.
   */
  announceForeground: () => void;
  openApp: (appId: AppId, opts?: OpenAppOptions) => string;
  close: (id: string) => void;
  focus: (id: string) => void;
  /** Return foreground focus to the workbench canvas without hiding windows. */
  focusCanvas: () => void;
  minimize: (id: string) => void;
  /** Un-minimize and bring to front. */
  restore: (id: string) => void;
  toggleMaximize: (id: string) => void;
  /** Patch a window's bounds (used by drag + resize). */
  setBounds: (id: string, bounds: Partial<WindowBounds>) => void;
  /** Set (or clear) a window's title — e.g. the Editor reflecting its active file so several open
   *  windows are distinguishable in the Dock + titlebar. No-op when the title is unchanged. */
  setTitle: (id: string, title: string | undefined) => void;
  /** Merge a patch into a window's launch params — lets an external navigation
   *  (e.g. the /admin/show-pages redirect) hand an already-open app a request. */
  setParams: (id: string, params: Record<string, unknown>) => void;
  /**
   * Register (or clear, by passing null) a guard a window body uses to veto closing.
   * The getter returns a confirm message when closing would lose work, else null.
   */
  setCloseGuard: (id: string, getMessage: (() => string | null) | null) => void;
  /**
   * Register (or clear, by passing null) a provider a window body uses to contribute its own
   * JSON-able state to the persisted layout (e.g. the Editor's open tabs, the Terminal's tab
   * titles). Read on save; the value comes back through the window's params on the next restore.
   */
  setStateProvider: (id: string, getState: (() => unknown) | null) => void;
  /**
   * Mark a window as closing (its exit animation has started but it's still mounted until
   * animationEnd calls close()). Excludes it from the persisted snapshot so a reload during the
   * ~300ms close animation doesn't write back — and resurrect — a window the user just closed.
   */
  markClosing: (id: string) => void;
  /** Run a window's close guard (confirm if it has a message); true = may close. */
  confirmClose: (id: string) => boolean;
  setGestureActive: (active: boolean) => void;
}

/** Volatile window geometry, focus, and gesture state, subscribed selectively. */
export interface WindowManagerSnapshot {
  windows: WindowInstance[];
  /** The app window that owns foreground focus, or null while the canvas owns it. */
  focusedId: string | null;
  /**
   * True while ANY window is mid drag/resize gesture. Windows shield their body
   * (iframe) with a transparent overlay while it's set, so a gesture whose pointer
   * crosses an iframe can't have its events stolen by the iframe document (§7.1i).
   * Set true at gesture start, false on gesture end (unconditional cleanup).
   */
  gestureActive: boolean;
}

export interface WindowManagerStore {
  getSnapshot: () => WindowManagerSnapshot;
  subscribe: (listener: () => void) => () => void;
  publish: (next: WindowManagerSnapshot) => void;
}

export function createWindowManagerStore(initial: WindowManagerSnapshot): WindowManagerStore {
  let current = initial;
  const listeners = new Set<() => void>();
  return {
    getSnapshot: () => current,
    subscribe: (listener) => {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    publish: (next) => {
      if (
        current.windows === next.windows &&
        current.focusedId === next.focusedId &&
        current.gestureActive === next.gestureActive
      ) {
        return;
      }
      current = next;
      for (const listener of listeners) listener();
    },
  };
}

export interface WindowManagerValue extends WindowManagerActions, WindowManagerSnapshot {}

export type WindowAppFilter = (appId: AppId) => boolean;

export const WindowLaunchLifetimeContext = createContext<{ controller: AbortController } | null>(null);

export const WindowManagerActionsContext = createContext<WindowManagerActions | null>(null);

export const WindowManagerStoreContext = createContext<WindowManagerStore | null>(null);

export const WindowManagerFilterContext = createContext<WindowAppFilter | undefined>(undefined);

export const WindowManagerContext = createContext<WindowManagerValue | null>(null);

const noopSubscribe = () => () => {};

function highestVisibleWindowId(windows: WindowInstance[]): string | null {
  let top: WindowInstance | null = null;
  for (const w of windows) {
    if (!w.minimized && (!top || w.z > top.z)) top = w;
  }
  return top ? top.id : null;
}

export function filterWindowManagerSnapshot(
  snap: WindowManagerSnapshot,
  isAppAllowed?: WindowAppFilter,
): WindowManagerSnapshot {
  if (!isAppAllowed) return snap;
  let allAllowed = true;
  for (const w of snap.windows) {
    if (!isAppAllowed(w.appId)) {
      allAllowed = false;
      break;
    }
  }
  if (allAllowed) return snap;
  const windows = snap.windows.filter((w) => isAppAllowed(w.appId));
  const focusedId =
    snap.focusedId === null
      ? null
      : windows.some((w) => w.id === snap.focusedId)
        ? snap.focusedId
        : highestVisibleWindowId(windows);
  return {
    windows,
    focusedId,
    gestureActive: snap.gestureActive,
  };
}

function useAnnounceIfLive(announceForeground: () => void): () => void {
  const surfaceActiveRef = useLatestRef(useRouteSurfaceActive());
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  return useCallback(() => {
    if (mounted.current && surfaceActiveRef.current) announceForeground();
  }, [announceForeground, surfaceActiveRef]);
}

function bindForegroundActions<T extends WindowManagerActions>(
  base: T,
  announceIfLive: () => void,
): T {
  const { openApp, focus, restore, toggleMaximize } = base;
  return {
    ...base,
    openApp: (appId: AppId, opts?: OpenAppOptions) => {
      announceIfLive();
      return openApp(appId, opts);
    },
    focus: (id: string) => {
      announceIfLive();
      focus(id);
    },
    restore: (id: string) => {
      announceIfLive();
      restore(id);
    },
    toggleMaximize: (id: string) => {
      announceIfLive();
      toggleMaximize(id);
    },
  };
}

/**
 * Stable WindowManager actions with the foreground announcement gate wired in.
 * Never re-renders when window geometry (`windows`), `focusedId`, or `gestureActive`
 * changes during 60–120 Hz drag/resize gestures.
 */
export function useWindowManagerActions(): WindowManagerActions {
  const actions = useContext(WindowManagerActionsContext);
  // React 19 `use(Context)` only subscribes to the full legacy context when no
  // split actions provider is mounted (e.g., standalone test providers).
  const base = actions ?? use(WindowManagerContext);
  if (!base) throw new Error('useWindowManagerActions must be used within a WindowManagerProvider');
  const announceIfLive = useAnnounceIfLive(base.announceForeground);
  return useMemo(() => bindForegroundActions(base, announceIfLive), [base, announceIfLive]);
}

/**
 * Returns whether at least one app window is currently open (or `null` when no
 * WindowManagerProvider is mounted). Only triggers a re-render when the empty/non-empty
 * boundary flips — never on geometry updates.
 */
export function useHasOpenWindows(): boolean | null {
  const store = useContext(WindowManagerStoreContext);
  const isAppAllowed = useContext(WindowManagerFilterContext);
  const legacy = store ? null : use(WindowManagerContext);
  const getSnapshot = useCallback(() => {
    if (store) return filterWindowManagerSnapshot(store.getSnapshot(), isAppAllowed).windows.length > 0;
    return legacy ? legacy.windows.length > 0 : null;
  }, [store, isAppAllowed, legacy]);
  return useSyncExternalStore(
    store ? store.subscribe : noopSubscribe,
    getSnapshot,
  );
}

const MASK_WINDOWS = 1;
const MASK_FOCUSED_ID = 2;
const MASK_GESTURE_ACTIVE = 4;

interface SnapshotSubscription {
  subscribe: (listener: () => void) => () => void;
  select: (filter?: WindowAppFilter) => WindowManagerSnapshot | null;
  readLive: () => WindowManagerSnapshot | null;
  commit: (mask: number, rendered: WindowManagerSnapshot | null, filter?: WindowAppFilter) => void;
}

function createSnapshotSubscription(store: WindowManagerStore | null): SnapshotSubscription {
  let committedMask = 0;
  let lastRaw: WindowManagerSnapshot | null = null;
  let lastFilter: WindowAppFilter | undefined;
  let lastFiltered: WindowManagerSnapshot | null = null;
  let lastSelected: WindowManagerSnapshot | null = null;
  let lastSelectedFilter: WindowAppFilter | undefined;
  let externalListener: (() => void) | null = null;

  const getFiltered = (filter?: WindowAppFilter): WindowManagerSnapshot | null => {
    if (!store) return null;
    const raw = store.getSnapshot();
    if (lastRaw === raw && lastFilter === filter && lastFiltered !== null) {
      return lastFiltered;
    }
    lastRaw = raw;
    lastFilter = filter;
    lastFiltered = filterWindowManagerSnapshot(raw, filter);
    return lastFiltered;
  };

  return {
    subscribe: (listener) => {
      if (!store) return () => {};
      externalListener = listener;
      const unsubscribe = store.subscribe(listener);
      return () => {
        if (externalListener === listener) externalListener = null;
        unsubscribe();
      };
    },
    select: (filter) => {
      const snap = getFiltered(filter);
      if (!snap) return null;
      if (
        lastSelected !== null &&
        lastSelectedFilter === filter &&
        (!(committedMask & MASK_WINDOWS) || lastSelected.windows === snap.windows) &&
        (!(committedMask & MASK_FOCUSED_ID) || lastSelected.focusedId === snap.focusedId) &&
        (!(committedMask & MASK_GESTURE_ACTIVE) || lastSelected.gestureActive === snap.gestureActive)
      ) {
        return lastSelected;
      }
      lastSelected = snap;
      lastSelectedFilter = filter;
      return snap;
    },
    readLive: () => getFiltered(lastFilter),
    commit: (mask, rendered, filter) => {
      committedMask = mask;
      if (!store || !rendered) return;
      lastSelected = rendered;
      lastSelectedFilter = filter;
      const live = getFiltered(filter);
      if (!live) return;
      const stale =
        ((mask & MASK_WINDOWS) !== 0 && live.windows !== rendered.windows) ||
        ((mask & MASK_FOCUSED_ID) !== 0 && live.focusedId !== rendered.focusedId) ||
        ((mask & MASK_GESTURE_ACTIVE) !== 0 && live.gestureActive !== rendered.gestureActive);
      if (stale) {
        externalListener?.();
      }
    },
  };
}

function createRenderAccess(
  base: WindowManagerValue,
  subscription: SnapshotSubscription,
  rendered: WindowManagerSnapshot,
  filter: WindowAppFilter | undefined,
): { value: WindowManagerValue; commit: () => void } {
  let inRender = true;
  let renderMask = 0;

  const value: WindowManagerValue = {
    announceForeground: base.announceForeground,
    openApp: base.openApp,
    close: base.close,
    focus: base.focus,
    focusCanvas: base.focusCanvas,
    minimize: base.minimize,
    restore: base.restore,
    toggleMaximize: base.toggleMaximize,
    setBounds: base.setBounds,
    setTitle: base.setTitle,
    setParams: base.setParams,
    setCloseGuard: base.setCloseGuard,
    setStateProvider: base.setStateProvider,
    markClosing: base.markClosing,
    confirmClose: base.confirmClose,
    setGestureActive: base.setGestureActive,
    get windows() {
      if (inRender) {
        renderMask |= MASK_WINDOWS;
        return rendered.windows;
      }
      const live = subscription.readLive();
      return live ? live.windows : rendered.windows;
    },
    get focusedId() {
      if (inRender) {
        renderMask |= MASK_FOCUSED_ID;
        return rendered.focusedId;
      }
      const live = subscription.readLive();
      return live ? live.focusedId : rendered.focusedId;
    },
    get gestureActive() {
      if (inRender) {
        renderMask |= MASK_GESTURE_ACTIVE;
        return rendered.gestureActive;
      }
      const live = subscription.readLive();
      return live ? live.gestureActive : rendered.gestureActive;
    },
  };

  return {
    value,
    commit: () => {
      inRender = false;
      subscription.commit(renderMask, rendered, filter);
    },
  };
}

/**
 * The window manager, with the foreground announcement already wired in.
 *
 * Bringing a window forward has to clear whatever hides the window layer, but only when
 * the caller still speaks for what the user is looking at. A route retained behind the
 * Settings overlay is still mounted and still running: an `await` it started before the
 * overlay opened — `ShowPageLaunchControl` preparing a page, `ChatPage` reading a file's
 * metadata — resumes after it, and its `openApp` would otherwise throw Settings away on
 * behalf of a user who has moved on. So the provider's methods announce nothing and this
 * hook announces for them, which puts the decision where the answer lives: one gate the
 * launcher, the Dock, a deep link and every future caller inherit without knowing the
 * rule exists.
 *
 * The check is read when the method is CALLED, not when the closure was made, because
 * that is the moment being judged — the suspended continuation above was created while
 * its surface was still live, and only the call is late.
 *
 * Volatile fields (`windows`, `focusedId`, `gestureActive`) are subscribed selectively
 * per caller via `WindowManagerStoreContext`: callers that only read `focusedId` +
 * actions (such as `ChatPage`) or only actions (such as `useAppLaunch`) do not re-render
 * on 60–120 Hz `setBounds` geometry updates. Per-render access tracking is committed in
 * `useLayoutEffect` so concurrent aborted renders never pollute subscriptions, stopped
 * conditional branches drop subscriptions on commit, render reads are tear-free from the
 * selected snapshot, and post-commit event handlers read live state without subscribing.
 */
export function useWindowManager(): WindowManagerValue {
  const ctx = useContext(WindowManagerContext);
  const store = useContext(WindowManagerStoreContext);
  const isAppAllowed = useContext(WindowManagerFilterContext);
  if (!ctx) throw new Error('useWindowManager must be used within a WindowManagerProvider');

  const subscription = useMemo(() => createSnapshotSubscription(store), [store]);
  const getSnapshot = useCallback(
    () => subscription.select(isAppAllowed),
    [subscription, isAppAllowed],
  );
  const selectedSnapshot = useSyncExternalStore(
    subscription.subscribe,
    getSnapshot,
  );

  const announceIfLive = useAnnounceIfLive(ctx.announceForeground);
  const boundActions = useMemo(
    () => bindForegroundActions(ctx, announceIfLive),
    [ctx, announceIfLive],
  );

  const access = store && selectedSnapshot
    ? createRenderAccess(boundActions, subscription, selectedSnapshot, isAppAllowed)
    : null;

  useLayoutEffect(() => {
    access?.commit();
  });

  return access ? access.value : boundActions;
}

// A window body calls this to veto its own close while there's unsaved work: pass
// the owning window id and a confirm message (or null when clean). No-ops for a
// non-windowed (full-page) mount, where windowId is undefined.
export function useWindowCloseGuard(windowId: string | undefined, message: string | null): void {
  const { setCloseGuard } = useWindowManagerActions();
  const messageRef = useLatestRef(message);
  useEffect(() => {
    if (!windowId) return;
    setCloseGuard(windowId, () => messageRef.current);
    return () => setCloseGuard(windowId, null);
  }, [windowId, setCloseGuard]);
}

// A window body calls this to contribute its own JSON-able state to the persisted layout, so a
// reload can restore it (Editor open tabs, Terminal tab titles). `getState` may be a fresh closure
// each render — it's held in a ref and read lazily at save time, so it always sees current state
// without re-registering. No-ops for a non-windowed (full-page) mount, where windowId is undefined.
export function useWindowState(windowId: string | undefined, getState: () => unknown): void {
  const { setStateProvider } = useWindowManagerActions();
  const getStateRef = useLatestRef(getState);
  useEffect(() => {
    if (!windowId) return;
    setStateProvider(windowId, () => getStateRef.current());
    return () => setStateProvider(windowId, null);
  }, [windowId, setStateProvider]);
}
