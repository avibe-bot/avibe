// Shared wire helpers and gathered-refresh scheduler for the letters layer
// (partner mailboxes, friends list, and waiting-requests count).

export const LETTERS_GATHER_INTERVAL_MS = 5_000;
export const LETTERS_GATHER_SETTLE_MS = 250;

export type LettersUnavailableReason = 'not_paired' | 'pair_again' | 'not_offered' | 'later';

export function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

export async function readJsonOrNull(res: Response): Promise<unknown> {
  try {
    return await res.json();
  } catch {
    return null;
  }
}

export function parseUnavailableReason(value: unknown): LettersUnavailableReason | undefined {
  if (
    value === 'not_paired'
    || value === 'pair_again'
    || value === 'not_offered'
    || value === 'later'
  ) {
    return value;
  }
  return undefined;
}

/** True when a GET answers `{ available: false }` with transient `later` (or an unknown/omitted reason). */
export function isTransientUnavailable(
  available: boolean,
  reason: LettersUnavailableReason | undefined,
): boolean {
  return !available && (reason === 'later' || reason === undefined);
}

export function isDocumentHidden(): boolean {
  return typeof document !== 'undefined' && document.visibilityState === 'hidden';
}

export interface LettersGatheredRefresh {
  /**
   * Request a gathered read after an event or reconnect:
   * - at most one read in `intervalMs` (default 5 s),
   * - a trailing read after the last event is never lost,
   * - never runs while hidden (`isHidden()`),
   * - runs one read when the page returns to visible (`onVisible`).
   */
  request: () => void;
  /** Record that a direct read just started (initial mount, manual refresh, post-mutation read). */
  noteDirectRun: () => void;
  /** Notify that the page/surface returned to visible; runs one read immediately when `force` or dirty. */
  onVisible: (force?: boolean) => void;
  /** Cancel pending timers and ignore any subsequent calls. */
  dispose: () => void;
}

export function createLettersGatheredRefresh(
  run: () => void,
  options?: {
    intervalMs?: number;
    settleMs?: number;
    isHidden?: () => boolean;
    now?: () => number;
  },
): LettersGatheredRefresh {
  const intervalMs = options?.intervalMs ?? LETTERS_GATHER_INTERVAL_MS;
  const settleMs = options?.settleMs ?? LETTERS_GATHER_SETTLE_MS;
  const isHidden = options?.isHidden ?? isDocumentHidden;
  const now = options?.now ?? (() => Date.now());

  let lastRunAt = Number.NEGATIVE_INFINITY;
  let dirty = false;
  let dirtySince: number | null = null;
  let timer: ReturnType<typeof setTimeout> | null = null;
  let disposed = false;

  const clearTimer = () => {
    if (timer !== null) {
      clearTimeout(timer);
      timer = null;
    }
  };

  const execute = () => {
    clearTimer();
    if (disposed) return;
    if (isHidden()) {
      dirty = true;
      if (dirtySince === null) dirtySince = now();
      return;
    }
    dirty = false;
    dirtySince = null;
    lastRunAt = now();
    run();
  };

  return {
    request() {
      if (disposed) return;
      const current = now();
      dirty = true;
      if (dirtySince === null) dirtySince = current;
      if (isHidden()) {
        clearTimer();
        return;
      }
      // If a timer is already scheduled to run at or before the settle/interval
      // cap for this dirty window, keep it so a continuous burst never starves
      // the trailing read.
      if (timer !== null) return;
      const minWait = Math.max(0, lastRunAt + intervalMs - current);
      const delay = Math.max(minWait, settleMs);
      timer = setTimeout(execute, delay);
    },
    noteDirectRun() {
      if (disposed) return;
      clearTimer();
      dirty = false;
      dirtySince = null;
      lastRunAt = now();
    },
    onVisible(force = true) {
      if (disposed || isHidden()) return;
      if (force || dirty) {
        execute();
      }
    },
    dispose() {
      disposed = true;
      dirty = false;
      dirtySince = null;
      clearTimer();
    },
  };
}
