// Shared pause signal for background page work (such as idle conversation
// warming). Interactive gestures that compete for main-thread responsiveness,
// audio capture, or network bandwidth — voice holds in particular — claim a
// pause while active and release it when they settle back to idle.

const activeHolds = new Set<symbol>();
const listeners = new Set<() => void>();

function notify(): void {
  for (const listener of [...listeners]) {
    try {
      listener();
    } catch {
      // A failing subscriber must never block releasing a hold.
    }
  }
}

/** Claim a pause on background work until the returned release callback runs. */
export function beginBackgroundWorkPause(): () => void {
  const token = Symbol('background-work-pause');
  const wasPaused = activeHolds.size > 0;
  activeHolds.add(token);
  if (!wasPaused) notify();
  let released = false;
  return () => {
    if (released) return;
    released = true;
    if (!activeHolds.delete(token)) return;
    if (activeHolds.size === 0) notify();
  };
}

/** Whether any interactive hold is currently pausing background work. */
export function isBackgroundWorkPaused(): boolean {
  return activeHolds.size > 0;
}

/** Subscribe to transitions into and out of the paused state. */
export function subscribeBackgroundWorkPause(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}
