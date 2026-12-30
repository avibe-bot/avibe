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

/**
 * Surgical own-action descriptor: re-places ONLY what the user acted on after the
 * write settles, leaving every other waiting row and group undisturbed while held.
 */
export type OwnTopicAction =
  | { topic: string }
  | { project: string }
  | { projectOrder: true };

export type QueuedOwnAction = {
  seq: number;
  action: OwnTopicAction;
};

export interface HoldControllerSnapshot {
  held: boolean;
  actionSeq: number;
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
  /** Return own actions committed strictly after `afterSeq`, in order. */
  getActionsSince(afterSeq: number): readonly QueuedOwnAction[];
  /** Places currently awaiting a user-triggered `loadMore` append so newly fetched rows appear immediately. */
  hasPendingExpand(place: TopicPlace): boolean;
  clearPendingExpand(place: TopicPlace): void;
  /** Subscribe to hold-state transitions (freeze, release, or own-action sync). */
  subscribe(listener: HoldListener): () => void;
  /** Hold while an external surface (row menu, move sheet/popover) is open. */
  acquireExternalHold(): () => void;
  /**
   * Signal that the user's own write has settled (move, pin, archive, create, reorder)
   * so ONLY that item/order updates immediately while everything else stays held.
   * Call ONLY AFTER the write completes (never before).
   */
  commitOwnAction(action: OwnTopicAction): void;
  /** Signal that the user triggered `loadMore` for a place so the next page appends immediately. */
  commitLoadMore(place: TopicPlace): void;
  /** DOM event props to attach to the list's interactive container. */
  bind: Pick<
    HTMLAttributes<HTMLElement>,
    'onTouchStart' | 'onTouchMove' | 'onTouchEnd' | 'onTouchCancel' | 'onPointerDown' | 'onPointerMove' | 'onWheel'
  >;
  /** Attach a scroll listener to an external scroll container (e.g. AppShell's scroller). */
  attachScrollElement(element: ScrollListenable | null): () => void;
  /** Attach window/document press-release & visibility listeners; replay-safe for React StrictMode. */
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
  let actionSeq = 0;
  let actions: QueuedOwnAction[] = [];
  let timer: ReturnType<typeof setTimeout> | null = null;
  let snapshot: HoldControllerSnapshot = { held, actionSeq };
  const pendingExpand = new Set<string>();
  const listeners = new Set<HoldListener>();
  const snapshotListeners = new Set<() => void>();
  const targetTouchCleanups = new Set<() => void>();

  const clearTargetTouchListeners = () => {
    for (const cleanup of targetTouchCleanups) cleanup();
    targetTouchCleanups.clear();
  };

  const emitSnapshot = () => {
    snapshot = { held, actionSeq };
    for (const listener of snapshotListeners) listener();
  };

  const clearTimer = () => {
    if (timer !== null) {
      clearTimeout(timer);
      timer = null;
    }
  };

  const releaseNow = () => {
    clearTimer();
    clearTargetTouchListeners();
    if (!held) return;
    held = false;
    pendingExpand.clear();
    actions = [];
    for (const listener of listeners) listener.onSync();
    emitSnapshot();
  };

  const engageHold = () => {
    if (!held) {
      held = true;
      actions = [];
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
      releaseNow();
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
      clearTargetTouchListeners();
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
  const onVisibilityChange = () => {
    if (typeof document !== 'undefined' && document.visibilityState === 'hidden') {
      activeTouch = false;
      activeMouseButton = false;
      clearTargetTouchListeners();
      if (externalHolds === 0) {
        releaseNow();
      }
    }
  };
  const invalidateOnAuthChange = () => {
    pendingExpand.clear();
    actions = [];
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
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', onVisibilityChange);
    }
    return () => {
      clearTimer();
      clearTargetTouchListeners();
      window.removeEventListener('pointerup', onWindowPointerEnd);
      window.removeEventListener('pointercancel', onWindowPointerEnd);
      window.removeEventListener('touchend', onWindowTouchEnd);
      window.removeEventListener('touchcancel', onWindowTouchEnd);
      window.removeEventListener(REMOTE_AUTH_REQUIRED_EVENT, invalidateOnAuthChange);
      window.removeEventListener(REMOTE_AUTH_STATE_EVENT, onAuthStateEvent);
      if (typeof document !== 'undefined') {
        document.removeEventListener('visibilitychange', onVisibilityChange);
      }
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

  const commitOwnAction = (action: OwnTopicAction) => {
    if (!held) return;
    actionSeq += 1;
    actions.push({ seq: actionSeq, action });
    // Cap history to prevent unbounded growth across long holds.
    if (actions.length > 64) actions = actions.slice(-64);
    emitSnapshot();
    for (const listener of listeners) listener.onSync();
  };

  const commitLoadMore = (place: TopicPlace) => {
    // Unheld loads flow directly into live rows; do not leave a stale expand mark
    // that would admit a foreign row on the next hold.
    if (!held) return;
    pendingExpand.add(placeKey(place));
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
    onTouchStart: (event) => {
      activeTouch = true;
      clearTimer();
      engageHold();
      // If the touched node unmounts while the finger is down (e.g. timestamp replaced
      // by unread badge or skeleton replaced by rows), its touchend fires only on the
      // detached target and never bubbles to window; listen directly on event.target too.
      const target = event.target;
      if (target && typeof (target as EventTarget).addEventListener === 'function') {
        const el = target as EventTarget;
        const onTargetEnd = (nativeEvent: Event) => {
          const touches = (nativeEvent as TouchEvent).touches;
          if ((touches?.length ?? 0) === 0) {
            cleanup();
            endPress('touch');
          }
        };
        const cleanup = () => {
          el.removeEventListener('touchend', onTargetEnd);
          el.removeEventListener('touchcancel', onTargetEnd);
          targetTouchCleanups.delete(cleanup);
        };
        el.addEventListener('touchend', onTargetEnd, { passive: true });
        el.addEventListener('touchcancel', onTargetEnd, { passive: true });
        targetTouchCleanups.add(cleanup);
      }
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
      // Only primary mouse button holds activeMouseButton: a right-click context menu
      // can swallow pointerup on some engines.
      if (event.pointerType === 'mouse' && event.button === 0) {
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
    getActionsSince: (afterSeq) => actions.filter((entry) => entry.seq > afterSeq),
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

const noopCommit = (_action: OwnTopicAction) => {};

/**
 * Signal that the user's own write settled (`{ topic }`, `{ project }`, or `{ projectOrder: true }`)
 * so ONLY that item/order updates immediately while everything else stays held.
 */
export function useCommitOwnTopicAction(): (action: OwnTopicAction) => void {
  const controller = useContext(TopicListHoldContext);
  return controller ? controller.commitOwnAction : noopCommit;
}

// ----- Held projection hooks (order + membership frozen while held; in-row content stays live) -----

export interface LiveTopicGroupSlice {
  rows: TopicRowData[] | null;
  total: number;
  hasMore: boolean;
  loadingMore?: boolean;
  /** Optional preview cap (e.g. 8 for root and open Projects). Freezing captures
   *  up to `limit` IDs while keeping the full `rows` available to refresh displaced rows. */
  limit?: number;
  /** Whether 「加载更多」 stands at the end of this slice. */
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
  /** The rows held as he asked for more, while that is still to be met. */
  heldWhenAsked?: Set<string> | null;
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

/**
 * Surgically insert `targetId` into `frozenIds` at the position dictated by `liveIds`
 * relative to the rows that remain frozen, without moving any other frozen row.
 */
function insertIdRelativeToLive(frozenIds: string[], targetId: string, liveIds: readonly string[]): void {
  const liveIdx = liveIds.indexOf(targetId);
  if (liveIdx < 0) return;
  if (liveIdx === 0) {
    frozenIds.unshift(targetId);
    return;
  }
  const indexInFrozen = new Map(frozenIds.map((id, i) => [id, i]));
  for (let j = liveIdx - 1; j >= 0; j -= 1) {
    const predPos = indexInFrozen.get(liveIds[j]);
    if (predPos !== undefined) {
      frozenIds.splice(predPos + 1, 0, targetId);
      return;
    }
  }
  for (let j = liveIdx + 1; j < liveIds.length; j += 1) {
    const succPos = indexInFrozen.get(liveIds[j]);
    if (succPos !== undefined) {
      frozenIds.splice(succPos, 0, targetId);
      return;
    }
  }
  frozenIds.splice(Math.min(liveIdx, frozenIds.length), 0, targetId);
}

/**
 * Surgically re-place (or remove, if archived/moved out) a single topic id inside
 * a frozen slice, leaving every other waiting row untouched.
 */
function applyTopicActionToFrozenRows(
  frozen: FrozenRows,
  live: LiveTopicGroupSlice,
  topicId: string,
): void {
  if (frozen.ids === null) {
    const liveRows = live.rows ?? [];
    const liveIdx = liveRows.findIndex((row) => row.id === topicId);
    if (liveIdx < 0 || (live.limit !== undefined && liveIdx >= live.limit)) return;
    frozen.ids = [topicId];
    frozen.rowCache.set(topicId, liveRows[liveIdx]);
    frozen.total = live.total;
    frozen.hasMore = live.hasMore;
    frozen.showAll = live.showAll;
    return;
  }
  const existingIdx = frozen.ids.indexOf(topicId);
  const wasPresent = existingIdx >= 0;
  if (wasPresent) {
    frozen.ids.splice(existingIdx, 1);
  }

  const liveRows = live.rows ?? [];
  const liveIdx = liveRows.findIndex((row) => row.id === topicId);
  const withinLimit = liveIdx >= 0 && (live.limit === undefined || liveIdx < live.limit);

  if (withinLimit) {
    const liveRow = liveRows[liveIdx];
    frozen.rowCache.set(topicId, liveRow);
    insertIdRelativeToLive(
      frozen.ids,
      topicId,
      liveRows.map((row) => row.id),
    );
    if (live.limit !== undefined && frozen.ids.length > live.limit) {
      // Trim another row from the tail, never the topic the user just moved/acted on.
      for (let i = frozen.ids.length - 1; i >= 0 && frozen.ids.length > live.limit; i -= 1) {
        if (frozen.ids[i] !== topicId) {
          frozen.ids.splice(i, 1);
        }
      }
    }
    frozen.total = live.total;
    frozen.hasMore = live.hasMore;
    frozen.showAll = live.showAll;
  } else if (wasPresent) {
    frozen.rowCache.delete(topicId);
    frozen.total = live.total;
    frozen.hasMore = live.hasMore;
    frozen.showAll = live.showAll;
  }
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

/** The user asked for more of this place: the rows that follow the last one he sees come behind it, and so does every
 *  row the next page brought, wherever it ranks. What had arrived above them before waits for the hold to end. True once
 *  the wish is met or cannot be. */
function appendAskedRows(frozen: FrozenRows, live: LiveTopicGroupSlice): boolean {
  if (!live.rows || !frozen.ids) return false;
  const heldWhenAsked = frozen.heldWhenAsked ??= new Set(live.rows.map((row) => row.id));
  if (live.loadingMore) return false;
  const shown = new Set(frozen.ids);
  let last = -1;
  live.rows.forEach((row, index) => { if (shown.has(row.id)) last = index; });
  const next = live.rows.slice(0, live.limit).filter((row, index) => !shown.has(row.id) && (index > last || !heldWhenAsked.has(row.id)));
  for (const row of next) {
    frozen.ids.push(row.id);
    frozen.rowCache.set(row.id, row);
  }
  if (next.length === 0 && live.hasMore) return false;
  frozen.heldWhenAsked = null;
  frozen.total = live.total;
  frozen.hasMore = live.hasMore;
  frozen.showAll = live.showAll;
  return true;
}

function sameIdList(a: readonly string[], b: readonly string[]): boolean {
  return a.length === b.length && a.every((id, index) => id === b[index]);
}

function createHeldRowsProjector() {
  let latestLive: LiveTopicGroupSlice | null = null;
  let frozen: FrozenRows | null = null;
  let appliedActionSeq = 0;
  let invalidatedRowIds: string[] | null = null;
  let expandBaselineIds: Set<string> | null = null;

  return {
    captureLive(live: LiveTopicGroupSlice) {
      latestLive = live;
    },
    onFreeze(actionSeq: number) {
      if (frozen === null && latestLive !== null && latestLive.rows !== null) {
        frozen = freezeRows(latestLive);
        appliedActionSeq = actionSeq;
      }
    },
    onSync(held: boolean) {
      if (!held) {
        frozen = null;
        expandBaselineIds = null;
        invalidatedRowIds = null;
      }
    },
    onInvalidate() {
      // Only guard against stale props if something was actually frozen under a hold.
      invalidatedRowIds = frozen !== null && latestLive?.rows ? latestLive.rows.map((row) => row.id) : null;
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
        appliedActionSeq = snapshot.actionSeq;
        return visibleSlice(live);
      }
      if (!snapshot.held) {
        frozen = null;
        expandBaselineIds = null;
        invalidatedRowIds = null;
        appliedActionSeq = snapshot.actionSeq;
        return visibleSlice(live);
      }
      if (invalidatedRowIds !== null) {
        const liveIds = live.rows.map((row) => row.id);
        if (sameIdList(liveIds, invalidatedRowIds)) {
          appliedActionSeq = snapshot.actionSeq;
          return visibleSlice(live);
        }
        invalidatedRowIds = null;
        frozen = freezeRows(live);
        appliedActionSeq = snapshot.actionSeq;
        return visibleSlice(live);
      }
      if (frozen === null) {
        frozen = freezeRows(latestLive && latestLive.rows !== null ? latestLive : live);
        appliedActionSeq = snapshot.actionSeq;
      } else if (frozen.ids === null && live.rows !== null) {
        frozen = freezeRows(live);
        appliedActionSeq = snapshot.actionSeq;
      } else {
        if (appliedActionSeq !== snapshot.actionSeq) {
          const pending = controller.getActionsSince(appliedActionSeq);
          for (const entry of pending) {
            if ('topic' in entry.action) {
              applyTopicActionToFrozenRows(frozen, live, entry.action.topic);
            }
          }
          appliedActionSeq = snapshot.actionSeq;
        }
        if (controller.hasPendingExpand(place) && live.rows && frozen.ids) {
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
        projector.onFreeze(controller.getSnapshot().actionSeq);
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

function visibleTree(live: LiveTopicTreeSnapshot): HeldTopicTreeResult {
  return {
    root: visibleSlice(live.root),
    projects: live.projects
      ? live.projects.map((entry) => ({ ...entry, slice: visibleSlice(entry.slice) }))
      : null,
  };
}

function applyOwnActionToFrozenTree(
  frozen: FrozenTree,
  live: LiveTopicTreeSnapshot,
  action: OwnTopicAction,
): void {
  const liveByProjectId = new Map<string, LiveTopicTreeProject>();
  if (live.projects) {
    for (const entry of live.projects) liveByProjectId.set(entry.project.id, entry);
  }

  if ('topic' in action) {
    applyTopicActionToFrozenRows(frozen.root, live.root, action.topic);
    for (const [projectId, frozenGroup] of frozen.groups) {
      if (!frozenGroup.open) continue;
      const liveEntry = liveByProjectId.get(projectId);
      if (liveEntry) {
        applyTopicActionToFrozenRows(frozenGroup.rows, liveEntry.slice, action.topic);
      }
    }
    return;
  }

  if ('project' in action) {
    if (frozen.projectIds === null || !live.projects) return;
    const projectId = action.project;
    const liveEntry = liveByProjectId.get(projectId);
    const existingIdx = frozen.projectIds.indexOf(projectId);
    if (!liveEntry) {
      if (existingIdx >= 0) frozen.projectIds.splice(existingIdx, 1);
      frozen.projectCache.delete(projectId);
      frozen.groups.delete(projectId);
    } else if (existingIdx < 0) {
      insertIdRelativeToLive(
        frozen.projectIds,
        projectId,
        live.projects.map((entry) => entry.project.id),
      );
      frozen.projectCache.set(projectId, liveEntry.project);
      frozen.groups.set(projectId, { open: liveEntry.open, rows: freezeRows(liveEntry.slice) });
    }
    return;
  }

  if ('projectOrder' in action) {
    if (frozen.projectIds === null || !live.projects) return;
    const known = new Set(frozen.projectIds);
    const liveIds = new Set(live.projects.map((entry) => entry.project.id));
    const surviving = live.projects
      .map((entry) => entry.project.id)
      .filter((id) => known.has(id));
    let cursor = 0;
    // Keep any Project archived elsewhere during the reorder at its frozen slot
    // (never jumping it to the end) while re-slotting surviving Projects in their new order.
    frozen.projectIds = frozen.projectIds.map((id) =>
      liveIds.has(id) ? (surviving[cursor++] ?? id) : id,
    );
  }
}

function createHeldTreeProjector() {
  let latestLive: LiveTopicTreeSnapshot | null = null;
  let frozen: FrozenTree | null = null;
  let appliedActionSeq = 0;
  let invalidatedProjectIds: string[] | null = null;

  return {
    captureLive(live: LiveTopicTreeSnapshot) {
      latestLive = live;
    },
    onFreeze(actionSeq: number) {
      if (frozen === null && latestLive !== null && latestLive.projects !== null) {
        frozen = freezeTree(latestLive);
        appliedActionSeq = actionSeq;
      }
    },
    onSync(held: boolean) {
      if (!held) {
        frozen = null;
        invalidatedProjectIds = null;
      }
    },
    onInvalidate() {
      // Only guard against stale props if something was actually frozen under a hold.
      invalidatedProjectIds =
        frozen !== null && latestLive?.projects
          ? latestLive.projects.map((entry) => entry.project.id)
          : null;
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
        appliedActionSeq = snapshot.actionSeq;
        return visibleTree(live);
      }
      if (!snapshot.held) {
        frozen = null;
        invalidatedProjectIds = null;
        appliedActionSeq = snapshot.actionSeq;
        return visibleTree(live);
      }
      if (invalidatedProjectIds !== null) {
        const liveIds = live.projects.map((entry) => entry.project.id);
        if (sameIdList(liveIds, invalidatedProjectIds)) {
          appliedActionSeq = snapshot.actionSeq;
          return visibleTree(live);
        }
        invalidatedProjectIds = null;
        frozen = freezeTree(live);
        appliedActionSeq = snapshot.actionSeq;
        return visibleTree(live);
      }

      if (frozen === null) {
        frozen = freezeTree(latestLive && latestLive.projects !== null ? latestLive : live);
        appliedActionSeq = snapshot.actionSeq;
      } else if (frozen.projectIds === null && live.projects !== null) {
        frozen = freezeTree(live);
        appliedActionSeq = snapshot.actionSeq;
      } else if (appliedActionSeq !== snapshot.actionSeq) {
        const pending = controller.getActionsSince(appliedActionSeq);
        for (const entry of pending) {
          applyOwnActionToFrozenTree(frozen, live, entry.action);
        }
        appliedActionSeq = snapshot.actionSeq;
      }

      if (controller.hasPendingExpand(null) && appendAskedRows(frozen.root, live.root)) {
        controller.clearPendingExpand(null);
      }
      const projectedRoot = projectFrozenRows(frozen.root, live.root);
      if (frozen.projectIds === null) {
        return { root: projectedRoot, projects: null };
      }

      const liveByProjectId = new Map<string, LiveTopicTreeProject>();
      for (const entry of live.projects) {
        liveByProjectId.set(entry.project.id, entry);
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
        } else if (
          liveEntry
          && controller.hasPendingExpand(projectId)
          && appendAskedRows(frozenGroup.rows, liveEntry.slice)
        ) {
          controller.clearPendingExpand(projectId);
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
 * first-page arrivals for newly opened Projects, and surgical own actions immediately.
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
        projector.onFreeze(controller.getSnapshot().actionSeq);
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
