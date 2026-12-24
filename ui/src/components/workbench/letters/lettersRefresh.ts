// Shared gathered-refresh scheduler for the letters layer
// (partner mailboxes, friends list, and waiting-requests count).

export const LETTERS_GATHER_INTERVAL_MS = 5_000;
export const LETTERS_GATHER_SETTLE_MS = 250;

export function isDocumentHidden(): boolean {
  return typeof document !== 'undefined' && document.visibilityState === 'hidden';
}

export interface LettersGatheredRefresh {
  /** Gather bursty events: <= 1 read / `intervalMs`, trailing read never lost, silent while hidden. */
  request: () => void;
  /** Record that a direct read just started (mount, manual refresh, post-mutation read). */
  noteDirectRun: () => void;
  /** Run one read when returning to visible (`force` or pending dirty event). */
  onVisible: (force?: boolean) => void;
  /** Cancel pending timers and ignore subsequent calls. */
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
      return;
    }
    dirty = false;
    lastRunAt = now();
    run();
  };

  return {
    request() {
      if (disposed) return;
      dirty = true;
      if (isHidden()) {
        clearTimer();
        return;
      }
      if (timer !== null) return;
      const delay = Math.max(Math.max(0, lastRunAt + intervalMs - now()), settleMs);
      timer = setTimeout(execute, delay);
    },
    noteDirectRun() {
      if (disposed) return;
      clearTimer();
      dirty = false;
      lastRunAt = now();
    },
    onVisible(force = true) {
      if (disposed || isHidden()) return;
      if (force || dirty) execute();
    },
    dispose() {
      disposed = true;
      dirty = false;
      clearTimer();
    },
  };
}
