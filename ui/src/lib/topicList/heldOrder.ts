import {
  createContext,
  createElement,
  useContext,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  useSyncExternalStore,
  type HTMLAttributes,
  type ReactNode,
  type RefObject,
} from 'react';

import type { WorkbenchProject } from '@/context/ApiContext';
import { REMOTE_AUTH_REQUIRED_EVENT, REMOTE_AUTH_STATE_EVENT } from '@/lib/remoteAuth';

import type { TopicPlace, TopicRowData } from './types';

/** How long the list stays still after the last touch, scroll, mouse move, or menu close. */
export const HOLD_RELEASE_DELAY_MS = 1000;

export type ScrollListenable = {
  addEventListener?(type: 'scroll', listener: () => void, options?: { passive?: boolean }): void;
  removeEventListener?(type: 'scroll', listener: () => void): void;
};

export interface HoldControllerSnapshot {
  held: boolean;
  syncVersion: number;
}

type HoldListener = {
  /** Called synchronously the moment a hold starts, before any later live event can render. */
  onFreeze: () => void;
  /** Called when the hold releases or an own action commits so the consumer re-renders once. */
  onSync: () => void;
  /** Called when authorization changes/invalidates the list so cached rows are dropped immediately. */
  onInvalidate: () => void;
};

export interface TopicListHoldController {
  isHeld(): boolean;
  getSnapshot(): HoldControllerSnapshot;
  subscribeSnapshot(listener: () => void): () => void;
  /** Places currently awaiting a user-triggered `loadMore` append so newly fetched rows appear immediately. */
  hasPendingExpand(place: TopicPlace): boolean;
  clearPendingExpand(place: TopicPlace): void;
  /** Subscribe to hold-state transitions (freeze, release, or own-action sync). */
  subscribe(listener: HoldListener): () => void;
  /** Hold while an external surface (row menu, move sheet/popover) is open. */
  acquireExternalHold(): () => void;
  /** Signal that the user performed their own action (move, pin, archive, reorder) so it is never held back. */
  commitOwnAction(): void;
  /** Signal that the user triggered `loadMore` for a place so the next page appends immediately. */
  commitLoadMore(place: TopicPlace): void;
  /** DOM event props to attach to the list's interactive container. */
  bind: Pick<
    HTMLAttributes<HTMLElement>,
    'onTouchStart' | 'onTouchMove' | 'onTouchEnd' | 'onTouchCancel' | 'onPointerDown' | 'onPointerMove' | 'onWheel'
  >;
  /** Attach a scroll listener to an external scroll container (e.g. AppShell's scroller). */
  attachScrollElement(element: ScrollListenable | null): () => void;
  /** Attach window-level press-release listeners; replay-safe for React StrictMode. */
  attachWindowListeners(): () => void;
}

function placeKey(place: TopicPlace): string {
  return place === null ? '__root__' : place;
}

function createTopicListHoldController(): TopicListHoldController {
  let held = false;
  let activeTouch = false;
  let activeMouseButton = false;
  let externalHolds = 0;
  let syncVersion = 0;
  let timer: ReturnType<typeof setTimeout> | null = null;
  let snapshot: HoldControllerSnapshot = { held, syncVersion };
  const pendingExpand = new Set<string>();
  const listeners = new Set<HoldListener>();
  const snapshotListeners = new Set<() => void>();

  const emitSnapshot = () => {
    snapshot = { held, syncVersion };
    for (const listener of snapshotListeners) listener();
  };

  const clearTimer = () => {
    if (timer !== null) {
      clearTimeout(timer);
      timer = null;
    }
  };

  const engageHold = () => {
    if (!held) {
      held = true;
      for (const listener of listeners) listener.onFreeze();
      emitSnapshot();
    }
  };

  const scheduleRelease = () => {
    clearTimer();
    if (activeTouch || activeMouseButton || externalHolds > 0) return;
    timer = setTimeout(() => {
      timer = null;
      if (activeTouch || activeMouseButton || externalHolds > 0) return;
      if (!held) return;
      held = false;
      pendingExpand.clear();
      for (const listener of listeners) listener.onSync();
      emitSnapshot();
    }, HOLD_RELEASE_DELAY_MS);
  };

  const pulseActivity = () => {
    engageHold();
    scheduleRelease();
  };

  const endPress = (kind: 'touch' | 'mouse') => {
    if (kind === 'touch') {
      if (!activeTouch) return;
      activeTouch = false;
    } else {
      if (!activeMouseButton) return;
      activeMouseButton = false;
    }
    scheduleRelease();
  };

  const onWindowPointerEnd = (event: PointerEvent) => {
    // Pointer events govern mouse only: a browser scrolling a touch fires `pointercancel`
    // while the finger is still resting on the glass, so touch ends only on touchend/touchcancel.
    if (event.pointerType === 'mouse') {
      endPress('mouse');
    }
  };
  const onWindowTouchEnd = (event: TouchEvent) => {
    if ((event.touches?.length ?? 0) === 0) {
      endPress('touch');
    }
  };
  const invalidateOnAuthChange = () => {
    pendingExpand.clear();
    syncVersion += 1;
    for (const listener of listeners) listener.onInvalidate();
    emitSnapshot();
  };
  const onAuthStateEvent = (event: Event) => {
    const state = (event as CustomEvent<{ state?: string }>).detail?.state;
    if (state === 'revoked' || state === 'changed') {
      invalidateOnAuthChange();
    }
  };

  const attachWindowListeners = () => {
    if (typeof window === 'undefined') return () => {};
    window.addEventListener('pointerup', onWindowPointerEnd, { passive: true });
    window.addEventListener('pointercancel', onWindowPointerEnd, { passive: true });
    window.addEventListener('touchend', onWindowTouchEnd, { passive: true });
    window.addEventListener('touchcancel', onWindowTouchEnd, { passive: true });
    window.addEventListener(REMOTE_AUTH_REQUIRED_EVENT, invalidateOnAuthChange);
    window.addEventListener(REMOTE_AUTH_STATE_EVENT, onAuthStateEvent);
    return () => {
      clearTimer();
      window.removeEventListener('pointerup', onWindowPointerEnd);
      window.removeEventListener('pointercancel', onWindowPointerEnd);
      window.removeEventListener('touchend', onWindowTouchEnd);
      window.removeEventListener('touchcancel', onWindowTouchEnd);
      window.removeEventListener(REMOTE_AUTH_REQUIRED_EVENT, invalidateOnAuthChange);
      window.removeEventListener(REMOTE_AUTH_STATE_EVENT, onAuthStateEvent);
    };
  };

  const acquireExternalHold = () => {
    let released = false;
    externalHolds += 1;
    clearTimer();
    engageHold();
    return () => {
      if (released) return;
      released = true;
      externalHolds = Math.max(0, externalHolds - 1);
      scheduleRelease();
    };
  };

  const commitOwnAction = () => {
    syncVersion += 1;
    emitSnapshot();
    if (!held) return;
    for (const listener of listeners) listener.onSync();
  };

  const commitLoadMore = (place: TopicPlace) => {
    // Unheld loads flow directly into live rows; do not leave a stale expand mark
    // that would admit a foreign row on the next hold.
    if (!held) return;
    pendingExpand.add(placeKey(place));
    // Do NOT bump syncVersion: existing frozen rows above must keep their order
    // while newly fetched rows append at the bottom.
    emitSnapshot();
  };

  const attachScrollElement = (element: ScrollListenable | null) => {
    if (!element?.addEventListener) return () => {};
    const onScroll = () => pulseActivity();
    element.addEventListener('scroll', onScroll, { passive: true });
    return () => {
      element.removeEventListener?.('scroll', onScroll);
    };
  };

  const bind: TopicListHoldController['bind'] = {
    onTouchStart: () => {
      activeTouch = true;
      clearTimer();
      engageHold();
    },
    onTouchMove: () => {
      pulseActivity();
    },
    onTouchEnd: (event) => {
      if ((event.touches?.length ?? 0) === 0) {
        endPress('touch');
      }
    },
    onTouchCancel: (event) => {
      if ((event.touches?.length ?? 0) === 0) {
        endPress('touch');
      }
    },
    onPointerDown: (event) => {
      if (event.pointerType === 'mouse') {
        activeMouseButton = true;
        clearTimer();
        engageHold();
      }
    },
    onPointerMove: (event) => {
      if (event.pointerType === 'mouse') {
        pulseActivity();
      }
    },
    onWheel: () => {
      pulseActivity();
    },
  };

  return {
    isHeld: () => held,
    getSnapshot: () => snapshot,
    subscribeSnapshot: (listener) => {
      snapshotListeners.add(listener);
      return () => {
        snapshotListeners.delete(listener);
      };
    },
    hasPendingExpand: (place) => pendingExpand.has(placeKey(place)),
    clearPendingExpand: (place) => {
      pendingExpand.delete(placeKey(place));
    },
    subscribe: (listener) => {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    acquireExternalHold,
    commitOwnAction,
    commitLoadMore,
    bind,
    attachScrollElement,
    attachWindowListeners,
  };
}

/**
 * Coordinates "the list stands still under his finger": freezes order and membership
 * from the first touch, pointer press, scroll, mouse movement, or open menu until
 * `HOLD_RELEASE_DELAY_MS` after the last of them, then releases once.
 */
export function useTopicListHoldController(options?: {
  /** External hold flag (e.g. while a row menu or move sheet is open). */
  externalHold?: boolean;
  /** Optional ref to the scrollable element whose `scroll` events should hold the list. */
  scrollElementRef?: RefObject<ScrollListenable | null>;
  /** Optional getter for an external scroll element (e.g. `appShellScrollElement`). */
  getScrollElement?: () => ScrollListenable | null;
}): TopicListHoldController {
  const [controller] = useState(createTopicListHoldController);

  useEffect(() => controller.attachWindowListeners(), [controller]);

  const scrollElementRef = options?.scrollElementRef;
  const getScrollElement = options?.getScrollElement;
  useEffect(() => {
    const target = scrollElementRef?.current ?? getScrollElement?.() ?? null;
    return controller.attachScrollElement(target);
  }, [controller, getScrollElement, scrollElementRef]);

  const externalHold = options?.externalHold ?? false;
  useEffect(() => {
    if (!externalHold) return;
    return controller.acquireExternalHold();
  }, [controller, externalHold]);

  return controller;
}

const TopicListHoldContext = createContext<TopicListHoldController | null>(null);

export function TopicListHoldProvider({
  controller,
  children,
}: {
  controller: TopicListHoldController;
  children: ReactNode;
}) {
  return createElement(TopicListHoldContext.Provider, { value: controller }, children);
}

/** Read the nearest hold controller, or null when rendered outside a held topic list. */
export function useTopicListHoldControllerContext(): TopicListHoldController | null {
  return useContext(TopicListHoldContext);
}

/** Hold the nearest topic list while `active` is true (e.g. a row menu or move list is open). */
export function useHoldTopicList(active: boolean): void {
  const controller = useContext(TopicListHoldContext);
  useEffect(() => {
    if (!active || !controller) return;
    return controller.acquireExternalHold();
  }, [active, controller]);
}

const noop = () => {};

/** Signal that the user performed their own action (move, pin, archive) so it takes effect immediately. */
export function useCommitOwnTopicAction(): () => void {
  const controller = useContext(TopicListHoldContext);
  return controller ? controller.commitOwnAction : noop;
}

// ----- Held projection hooks (order + membership frozen while held; in-row content stays live) -----

export interface LiveTopicGroupSlice {
  rows: TopicRowData[] | null;
  total: number;
  hasMore: boolean;
  loadingMore?: boolean;
  /** Optional preview cap (e.g. 5 for root, 8 for an open Project). Freezing captures
   *  up to `limit` IDs while keeping the full `rows` available to refresh displaced rows. */
  limit?: number;
  /** Whether the "All N ›" / "Load more" footer is visible for this slice. */
  showAll: boolean;
}

export interface HeldTopicRowsResult {
  rows: TopicRowData[] | null;
  total: number;
  hasMore: boolean;
  showAll: boolean;
}

type FrozenRows = {
  ids: string[] | null;
  rowCache: Map<string, TopicRowData>;
  total: number;
  hasMore: boolean;
  showAll: boolean;
};

function visibleSlice(live: LiveTopicGroupSlice): HeldTopicRowsResult {
  const rows = live.rows && live.limit !== undefined ? live.rows.slice(0, live.limit) : live.rows;
  return {
    rows,
    total: live.total,
    hasMore: live.hasMore,
    showAll: live.showAll,
  };
}

function freezeRows(live: LiveTopicGroupSlice): FrozenRows {
  const rowCache = new Map<string, TopicRowData>();
  const preview = live.rows && live.limit !== undefined ? live.rows.slice(0, live.limit) : live.rows;
  if (preview) {
    for (const row of preview) rowCache.set(row.id, row);
  }
  return {
    ids: preview ? preview.map((row) => row.id) : null,
    rowCache,
    total: live.total,
    hasMore: live.hasMore,
    showAll: live.showAll,
  };
}

function projectFrozenRows(frozen: FrozenRows, live: LiveTopicGroupSlice): HeldTopicRowsResult {
  if (frozen.ids === null) {
    return {
      rows: null,
      total: frozen.total,
      hasMore: frozen.hasMore,
      showAll: frozen.showAll,
    };
  }
  const liveById = new Map<string, TopicRowData>();
  if (live.rows) {
    for (const row of live.rows) liveById.set(row.id, row);
  }
  const projected: TopicRowData[] = [];
  for (const id of frozen.ids) {
    const fresh = liveById.get(id);
    if (fresh) {
      frozen.rowCache.set(id, fresh);
      projected.push(fresh);
    } else {
      const cached = frozen.rowCache.get(id);
      if (cached) projected.push(cached);
    }
  }
  return {
    rows: projected,
    total: frozen.total,
    hasMore: frozen.hasMore,
    showAll: frozen.showAll,
  };
}

function sameIdList(a: readonly string[], b: readonly string[]): boolean {
  return a.length === b.length && a.every((id, index) => id === b[index]);
}

function createHeldRowsProjector() {
  let latestLive: LiveTopicGroupSlice | null = null;
  let frozen: FrozenRows | null = null;
  let appliedSync = 0;
  let invalidatedRowIds: string[] | null = null;
  let expandBaselineIds: Set<string> | null = null;

  return {
    captureLive(live: LiveTopicGroupSlice) {
      latestLive = live;
    },
    onFreeze(syncVersion: number) {
      if (frozen === null && latestLive !== null && latestLive.rows !== null) {
        frozen = freezeRows(latestLive);
        appliedSync = syncVersion;
      }
    },
    onSync(held: boolean) {
      if (!held) {
        frozen = null;
        expandBaselineIds = null;
      }
    },
    onInvalidate() {
      invalidatedRowIds = latestLive?.rows ? latestLive.rows.map((row) => row.id) : null;
      frozen = null;
      latestLive = null;
      expandBaselineIds = null;
    },
    project(
      controller: TopicListHoldController,
      snapshot: HoldControllerSnapshot,
      place: TopicPlace,
      live: LiveTopicGroupSlice,
    ): HeldTopicRowsResult {
      // Discarded store (e.g. authorization change cleared rows to null): never retain stale cached rows.
      if (live.rows === null) {
        frozen = null;
        latestLive = null;
        invalidatedRowIds = null;
        expandBaselineIds = null;
        appliedSync = snapshot.syncVersion;
        return live;
      }
      if (invalidatedRowIds !== null) {
        const liveIds = live.rows.map((row) => row.id);
        if (sameIdList(liveIds, invalidatedRowIds)) {
          appliedSync = snapshot.syncVersion;
          return live;
        }
        invalidatedRowIds = null;
        frozen = snapshot.held ? freezeRows(live) : null;
        appliedSync = snapshot.syncVersion;
        return live;
      }
      if (!snapshot.held) {
        frozen = null;
        expandBaselineIds = null;
        appliedSync = snapshot.syncVersion;
        return visibleSlice(live);
      }
      if (frozen === null) {
        frozen = freezeRows(latestLive && latestLive.rows !== null ? latestLive : live);
        appliedSync = snapshot.syncVersion;
      } else if (appliedSync !== snapshot.syncVersion) {
        frozen = freezeRows(live);
        expandBaselineIds = null;
        appliedSync = snapshot.syncVersion;
      } else if (frozen.ids === null && live.rows !== null) {
        frozen = freezeRows(live);
      } else if (controller.hasPendingExpand(place) && live.rows && frozen.ids) {
        // Record IDs already held in live before pagination finishes so background arrivals
        // never prematurely consume the pending page expansion while loadingMore is in flight.
        if (expandBaselineIds === null) {
          expandBaselineIds = new Set((latestLive?.rows ?? []).map((row) => row.id));
        }
        if (!live.loadingMore) {
          const existing = new Set(frozen.ids);
          let appended = false;
          for (const row of live.rows) {
            if (!existing.has(row.id) && !expandBaselineIds.has(row.id)) {
              frozen.ids.push(row.id);
              frozen.rowCache.set(row.id, row);
              appended = true;
            }
          }
          if (appended || !live.hasMore) {
            frozen.total = live.total;
            frozen.hasMore = live.hasMore;
            frozen.showAll = live.showAll;
            expandBaselineIds = null;
            controller.clearPendingExpand(place);
          }
        }
      } else {
        expandBaselineIds = null;
      }
      return projectFrozenRows(frozen, live);
    },
  };
}

/**
 * Freeze the row order & membership of a single place (e.g. `TopicsPlacePage` or a root list)
 * while the hold controller is active, while letting each row's sentence, time, running mark,
 * and unread count keep updating live.
 */
export function useHeldTopicRows(
  controller: TopicListHoldController,
  place: TopicPlace,
  live: LiveTopicGroupSlice,
): HeldTopicRowsResult {
  const snapshot = useSyncExternalStore(controller.subscribeSnapshot, controller.getSnapshot, controller.getSnapshot);
  const [projector] = useState(createHeldRowsProjector);
  const liveRef = useRef(live);

  useLayoutEffect(() => {
    liveRef.current = live;
    projector.captureLive(live);
  });

  useLayoutEffect(() => {
    return controller.subscribe({
      onFreeze: () => {
        projector.captureLive(liveRef.current);
        projector.onFreeze(controller.getSnapshot().syncVersion);
      },
      onSync: () => {
        projector.onSync(controller.isHeld());
      },
      onInvalidate: () => {
        projector.onInvalidate();
      },
    });
  }, [controller, projector]);

  return projector.project(controller, snapshot, place, live);
}

export interface LiveTopicTreeProject {
  project: WorkbenchProject;
  open: boolean;
  slice: LiveTopicGroupSlice;
}

export interface LiveTopicTreeSnapshot {
  root: LiveTopicGroupSlice;
  projects: LiveTopicTreeProject[] | null;
}

export interface HeldTopicTreeResult {
  root: HeldTopicRowsResult;
  projects: LiveTopicTreeProject[] | null;
}

type FrozenTree = {
  root: FrozenRows;
  projectIds: string[] | null;
  projectCache: Map<string, WorkbenchProject>;
  groups: Map<string, { open: boolean; rows: FrozenRows }>;
};

function freezeTree(live: LiveTopicTreeSnapshot): FrozenTree {
  const projectCache = new Map<string, WorkbenchProject>();
  const groups = new Map<string, { open: boolean; rows: FrozenRows }>();
  if (live.projects) {
    for (const entry of live.projects) {
      projectCache.set(entry.project.id, entry.project);
      groups.set(entry.project.id, { open: entry.open, rows: freezeRows(entry.slice) });
    }
  }
  return {
    root: freezeRows(live.root),
    projectIds: live.projects ? live.projects.map((entry) => entry.project.id) : null,
    projectCache,
    groups,
  };
}

function createHeldTreeProjector() {
  let latestLive: LiveTopicTreeSnapshot | null = null;
  let frozen: FrozenTree | null = null;
  let appliedSync = 0;
  let invalidatedProjectIds: string[] | null = null;

  return {
    captureLive(live: LiveTopicTreeSnapshot) {
      latestLive = live;
    },
    onFreeze(syncVersion: number) {
      if (frozen === null && latestLive !== null && latestLive.projects !== null) {
        frozen = freezeTree(latestLive);
        appliedSync = syncVersion;
      }
    },
    onSync(held: boolean) {
      if (!held) frozen = null;
    },
    onInvalidate() {
      invalidatedProjectIds = latestLive?.projects ? latestLive.projects.map((entry) => entry.project.id) : null;
      frozen = null;
      latestLive = null;
    },
    project(
      controller: TopicListHoldController,
      snapshot: HoldControllerSnapshot,
      live: LiveTopicTreeSnapshot,
    ): HeldTopicTreeResult {
      // Discarded store (e.g. authorization change cleared projects to null): never retain stale cached data.
      if (live.projects === null) {
        frozen = null;
        latestLive = null;
        invalidatedProjectIds = null;
        appliedSync = snapshot.syncVersion;
        return live;
      }
      if (invalidatedProjectIds !== null) {
        const liveIds = live.projects.map((entry) => entry.project.id);
        if (sameIdList(liveIds, invalidatedProjectIds)) {
          appliedSync = snapshot.syncVersion;
          return {
            root: visibleSlice(live.root),
            projects: live.projects.map((entry) => ({ ...entry, slice: visibleSlice(entry.slice) })),
          };
        }
        invalidatedProjectIds = null;
        frozen = snapshot.held ? freezeTree(live) : null;
        appliedSync = snapshot.syncVersion;
        return {
          root: visibleSlice(live.root),
          projects: live.projects.map((entry) => ({ ...entry, slice: visibleSlice(entry.slice) })),
        };
      }
      if (!snapshot.held) {
        frozen = null;
        appliedSync = snapshot.syncVersion;
        return {
          root: visibleSlice(live.root),
          projects: live.projects.map((entry) => ({ ...entry, slice: visibleSlice(entry.slice) })),
        };
      }

      if (frozen === null) {
        frozen = freezeTree(latestLive && latestLive.projects !== null ? latestLive : live);
        appliedSync = snapshot.syncVersion;
      } else if (appliedSync !== snapshot.syncVersion) {
        frozen = freezeTree(live);
        appliedSync = snapshot.syncVersion;
      } else if (frozen.projectIds === null && live.projects !== null) {
        frozen = freezeTree(live);
      }

      const projectedRoot = projectFrozenRows(frozen.root, live.root);
      if (frozen.projectIds === null) {
        return { root: projectedRoot, projects: null };
      }

      const liveByProjectId = new Map<string, LiveTopicTreeProject>();
      if (live.projects) {
        for (const entry of live.projects) {
          liveByProjectId.set(entry.project.id, entry);
        }
      }

      const projectedProjects: LiveTopicTreeProject[] = [];
      for (const projectId of frozen.projectIds) {
        const liveEntry = liveByProjectId.get(projectId);
        const cachedProject = liveEntry?.project ?? frozen.projectCache.get(projectId);
        if (!cachedProject) continue;
        if (liveEntry) frozen.projectCache.set(projectId, liveEntry.project);

        let frozenGroup = frozen.groups.get(projectId);
        if (!frozenGroup && liveEntry) {
          frozenGroup = { open: liveEntry.open, rows: freezeRows(liveEntry.slice) };
          frozen.groups.set(projectId, frozenGroup);
        }
        if (!frozenGroup) continue;

        if (liveEntry && liveEntry.open !== frozenGroup.open) {
          frozenGroup.open = liveEntry.open;
          frozenGroup.rows = freezeRows(liveEntry.slice);
        } else if (liveEntry && frozenGroup.open && frozenGroup.rows.ids === null && liveEntry.slice.rows !== null) {
          frozenGroup.rows = freezeRows(liveEntry.slice);
        } else if (liveEntry && !liveEntry.slice.loadingMore && controller.hasPendingExpand(projectId) && liveEntry.slice.rows && frozenGroup.rows.ids) {
          const existing = new Set(frozenGroup.rows.ids);
          let appended = false;
          for (const row of liveEntry.slice.rows) {
            if (!existing.has(row.id)) {
              frozenGroup.rows.ids.push(row.id);
              frozenGroup.rows.rowCache.set(row.id, row);
              appended = true;
            }
          }
          if (appended || !liveEntry.slice.hasMore) {
            frozenGroup.rows.total = liveEntry.slice.total;
            frozenGroup.rows.hasMore = liveEntry.slice.hasMore;
            frozenGroup.rows.showAll = liveEntry.slice.showAll;
            controller.clearPendingExpand(projectId);
          }
        }

        const projectedSlice = liveEntry
          ? projectFrozenRows(frozenGroup.rows, liveEntry.slice)
          : projectFrozenRows(frozenGroup.rows, {
              rows: null,
              total: frozenGroup.rows.total,
              hasMore: frozenGroup.rows.hasMore,
              showAll: frozenGroup.rows.showAll,
            });

        projectedProjects.push({
          project: cachedProject,
          open: frozenGroup.open,
          slice: projectedSlice,
        });
      }

      return {
        root: projectedRoot,
        projects: projectedProjects,
      };
    },
  };
}

/**
 * Freeze the entire topic tree (root + Projects + each open Project's rows) while held,
 * keeping in-row content and Project metadata live, and allowing user-initiated toggles,
 * first-page arrivals for newly opened Projects, and committed own actions immediately.
 */
export function useHeldTopicTree(
  controller: TopicListHoldController,
  live: LiveTopicTreeSnapshot,
): HeldTopicTreeResult {
  const snapshot = useSyncExternalStore(controller.subscribeSnapshot, controller.getSnapshot, controller.getSnapshot);
  const [projector] = useState(createHeldTreeProjector);
  const liveRef = useRef(live);

  useLayoutEffect(() => {
    liveRef.current = live;
    projector.captureLive(live);
  });

  useLayoutEffect(() => {
    return controller.subscribe({
      onFreeze: () => {
        projector.captureLive(liveRef.current);
        projector.onFreeze(controller.getSnapshot().syncVersion);
      },
      onSync: () => {
        projector.onSync(controller.isHeld());
      },
      onInvalidate: () => {
        projector.onInvalidate();
      },
    });
  }, [controller, projector]);

  return projector.project(controller, snapshot, live);
}
