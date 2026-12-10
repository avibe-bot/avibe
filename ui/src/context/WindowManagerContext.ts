import {
  createContext,
  use,
  useCallback,
  useContext,
  useEffect,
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

export const WindowLaunchLifetimeContext = createContext<{ controller: AbortController } | null>(null);

export const WindowManagerActionsContext = createContext<WindowManagerActions | null>(null);

export const WindowManagerStoreContext = createContext<WindowManagerStore | null>(null);

export const WindowManagerContext = createContext<WindowManagerValue | null>(null);

const noopSubscribe = () => () => {};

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
  const legacy = store ? null : use(WindowManagerContext);
  return useSyncExternalStore(
    store ? store.subscribe : noopSubscribe,
    () => {
      if (store) return store.getSnapshot().windows.length > 0;
      return legacy ? legacy.windows.length > 0 : null;
    },
  );
}

function createSnapshotSelector(store: WindowManagerStore | null) {
  let trackWindows = false;
  let trackFocusedId = false;
  let trackGestureActive = false;
  let lastSnapshot: WindowManagerSnapshot | null = null;
  let seenWindows: WindowInstance[] | null = null;
  let seenFocusedId: string | null | undefined;
  let seenGestureActive: boolean | undefined;

  return {
    select(): WindowManagerSnapshot | null {
      if (!store) return null;
      const snap = store.getSnapshot();
      if (
        lastSnapshot !== null &&
        (!trackWindows || seenWindows === snap.windows) &&
        (!trackFocusedId || seenFocusedId === snap.focusedId) &&
        (!trackGestureActive || seenGestureActive === snap.gestureActive)
      ) {
        return lastSnapshot;
      }
      lastSnapshot = snap;
      if (trackWindows) seenWindows = snap.windows;
      if (trackFocusedId) seenFocusedId = snap.focusedId;
      if (trackGestureActive) seenGestureActive = snap.gestureActive;
      return snap;
    },
    readWindows(fallback: WindowInstance[]): WindowInstance[] {
      if (!store) return fallback;
      trackWindows = true;
      const current = store.getSnapshot().windows;
      seenWindows = current;
      return current;
    },
    readFocusedId(fallback: string | null): string | null {
      if (!store) return fallback;
      trackFocusedId = true;
      const current = store.getSnapshot().focusedId;
      seenFocusedId = current;
      return current;
    },
    readGestureActive(fallback: boolean): boolean {
      if (!store) return fallback;
      trackGestureActive = true;
      const current = store.getSnapshot().gestureActive;
      seenGestureActive = current;
      return current;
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
 * on 60–120 Hz `setBounds` geometry updates.
 */
export function useWindowManager(): WindowManagerValue {
  const ctx = useContext(WindowManagerContext);
  const store = useContext(WindowManagerStoreContext);
  if (!ctx) throw new Error('useWindowManager must be used within a WindowManagerProvider');

  const selector = useMemo(() => createSnapshotSelector(store), [store]);

  const selectedSnapshot = useSyncExternalStore(
    store ? store.subscribe : noopSubscribe,
    selector.select,
  );

  const announceIfLive = useAnnounceIfLive(ctx.announceForeground);

  return useMemo(() => {
    const base = bindForegroundActions(ctx, announceIfLive);
    if (!store) return base;
    // Reference `selectedSnapshot` so React memoizes a fresh handle whenever a tracked
    // volatile field changes, while keeping identity stable on untracked geometry churn.
    void selectedSnapshot;
    const value = { ...base };
    Object.defineProperties(value, {
      windows: {
        enumerable: true,
        configurable: true,
        get: () => selector.readWindows(ctx.windows),
      },
      focusedId: {
        enumerable: true,
        configurable: true,
        get: () => selector.readFocusedId(ctx.focusedId),
      },
      gestureActive: {
        enumerable: true,
        configurable: true,
        get: () => selector.readGestureActive(ctx.gestureActive),
      },
    });
    return value;
  }, [ctx, store, selectedSnapshot, announceIfLive, selector]);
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
