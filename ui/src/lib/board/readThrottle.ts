// Shared read ceiling for board hooks (`useBoard` and `useAsks`).
// - First read is immediate (when the document is visible and a route surface is active).
// - Normal SSE-driven reads run at most once per `BOARD_READ_THROTTLE_MS` (5 s), coalescing all
//   events arriving inside the window into a single trailing read.
// - Priority / local-mutation reads (dismiss/undo, own send, authorization change, reconnect)
//   may bypass the 5 s ceiling at most once per `BOARD_READ_BYPASS_MS` (1 s).
// - While the document is hidden or every mounted route surface is inactive, zero reads fire;
//   becoming visible and active again triggers at most one catch-up read if any event arrived.

/** Minimum interval (ms) between normal event-driven board/envelope reads. */
export const BOARD_READ_THROTTLE_MS = 5_000;

/** Minimum interval (ms) between priority bypass reads (local mutations, auth change, reconnect). */
export const BOARD_READ_BYPASS_MS = 1_000;

export type ReadPriority = 'normal' | 'bypass';

export interface ReadThrottleOptions {
  /** Executes a single network read. Must resolve (not reject) after handling its own errors. */
  run: () => Promise<void>;
  /** Returns true only when the tab is visible and at least one consumer's route surface is active. */
  isActive: () => boolean;
  normalIntervalMs?: number;
  bypassIntervalMs?: number;
}

export interface ReadThrottle {
  /** Request a read under the normal (5 s) or bypass (1 s) ceiling. */
  request: (priority?: ReadPriority) => void;
  /** Execute an explicit imperative read immediately (e.g. `refresh()`), updating throttle state. */
  runNow: () => Promise<void>;
  /** Re-evaluate active state after visibility or route-surface changes; runs 1 catch-up read if deferred. */
  syncActive: () => void;
  /** Clear any queued trailing or deferred reads without disposing the throttle. */
  resetPending: () => void;
  /** Cancel all pending timers and prevent any further reads. */
  dispose: () => void;
}

export function isDocumentHidden(): boolean {
  return typeof document !== 'undefined' && document.hidden === true;
}

function mergePriority(current: ReadPriority | null, incoming: ReadPriority): ReadPriority {
  if (current === 'bypass' || incoming === 'bypass') return 'bypass';
  return 'normal';
}

export function createReadThrottle(options: ReadThrottleOptions): ReadThrottle {
  const normalIntervalMs = options.normalIntervalMs ?? BOARD_READ_THROTTLE_MS;
  const bypassIntervalMs = options.bypassIntervalMs ?? BOARD_READ_BYPASS_MS;

  let disposed = false;
  let inFlight = false;
  let inFlightPromise: Promise<void> | null = null;
  let lastRunAt: number | null = null;
  let lastBypassAt: number | null = null;
  let pending: ReadPriority | null = null;
  let forcePending = false;
  let deferredWhileInactive: ReadPriority | null = null;
  let timer: ReturnType<typeof setTimeout> | null = null;
  let timerDueAt: number | null = null;

  const clearTimer = () => {
    if (timer !== null) {
      clearTimeout(timer);
      timer = null;
      timerDueAt = null;
    }
  };

  const computeWaitMs = (priority: ReadPriority, now: number): number => {
    if (lastRunAt === null) return 0;
    if (priority === 'bypass') {
      return lastBypassAt === null ? 0 : Math.max(0, lastBypassAt + bypassIntervalMs - now);
    }
    return Math.max(0, lastRunAt + normalIntervalMs - now);
  };

  const execute = (priority: ReadPriority | 'immediate'): Promise<void> => {
    if (disposed) return Promise.resolve();
    if (!options.isActive()) {
      deferredWhileInactive = mergePriority(
        deferredWhileInactive,
        priority === 'normal' ? 'normal' : 'bypass',
      );
      return Promise.resolve();
    }

    clearTimer();
    pending = null;

    const now = Date.now();
    lastRunAt = now;
    if (priority === 'bypass') {
      lastBypassAt = now;
    }

    inFlight = true;
    const promise = (async () => {
      try {
        await options.run();
      } finally {
        inFlight = false;
        inFlightPromise = null;
        if (!disposed) {
          if (forcePending) {
            forcePending = false;
            if (!options.isActive()) {
              deferredWhileInactive = mergePriority(deferredWhileInactive, 'bypass');
            } else {
              void execute('immediate');
            }
          } else if (pending !== null) {
            const next = pending;
            pending = null;
            if (!options.isActive()) {
              deferredWhileInactive = mergePriority(deferredWhileInactive, next);
            } else {
              request(next);
            }
          }
        }
      }
    })();

    inFlightPromise = promise;
    return promise;
  };

  const request = (priority: ReadPriority = 'normal'): void => {
    if (disposed) return;
    if (!options.isActive()) {
      deferredWhileInactive = mergePriority(deferredWhileInactive, priority);
      return;
    }

    if (inFlight) {
      pending = mergePriority(pending, priority);
      return;
    }

    const now = Date.now();
    const waitMs = computeWaitMs(priority, now);
    if (waitMs <= 0) {
      void execute(priority);
      return;
    }

    pending = mergePriority(pending, priority);
    const dueAt = now + waitMs;
    if (timer === null || timerDueAt === null || dueAt < timerDueAt) {
      clearTimer();
      timerDueAt = dueAt;
      timer = setTimeout(() => {
        timer = null;
        timerDueAt = null;
        if (disposed) return;
        const next = pending;
        pending = null;
        if (!next) return;
        if (!options.isActive()) {
          deferredWhileInactive = mergePriority(deferredWhileInactive, next);
          return;
        }
        if (inFlight) {
          pending = mergePriority(pending, next);
          return;
        }
        void execute(next);
      }, waitMs);
    }
  };

  const runNow = async (): Promise<void> => {
    if (disposed) return;
    if (!options.isActive()) {
      deferredWhileInactive = mergePriority(deferredWhileInactive, 'bypass');
      return;
    }
    clearTimer();
    pending = null;
    if (inFlight && inFlightPromise) {
      forcePending = true;
      await inFlightPromise;
      if (inFlightPromise) await inFlightPromise;
      return;
    }
    await execute('immediate');
  };

  const syncActive = (): void => {
    if (disposed) return;
    if (!options.isActive()) {
      if (pending !== null) {
        deferredWhileInactive = mergePriority(deferredWhileInactive, pending);
        pending = null;
      }
      clearTimer();
      return;
    }
    if (deferredWhileInactive !== null) {
      const deferred = deferredWhileInactive;
      deferredWhileInactive = null;
      // Initial read (lastRunAt === null) runs immediately without consuming the bypass budget;
      // catch-up after an inactive gap with events runs via bypass (at most once per 1 s).
      request(lastRunAt === null ? deferred : 'bypass');
    }
  };

  const resetPending = (): void => {
    clearTimer();
    pending = null;
    forcePending = false;
    deferredWhileInactive = null;
  };

  const dispose = (): void => {
    disposed = true;
    resetPending();
  };

  return { request, runNow, syncActive, resetPending, dispose };
}
