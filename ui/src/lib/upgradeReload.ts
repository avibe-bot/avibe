export const UPGRADE_RELOAD_DELAY_MS = 30_000;
export const UPGRADE_RELOAD_MIGRATING_RECHECK_MS = 2_000;

type ReloadScheduler = (callback: () => void, delayMs: number) => unknown;

export interface ScheduleUpgradeReloadOptions {
  /** Return true while the service is migrating the database; pauses the blind reload until migration ends. */
  isMigrating?: () => boolean;
}

// Keep a single page-lifetime pending reload handle so dismissing a transient UI
// host (such as the mobile More sheet) cannot cancel an accepted upgrade's reload,
// while a newer upgrade/restart supersedes any older timer.
let cancelActiveUpgradeReload: (() => void) | null = null;

export function scheduleUpgradeReload(
  reload: () => void,
  schedule: ReloadScheduler = (callback, delayMs) => globalThis.setTimeout(callback, delayMs),
  options?: ScheduleUpgradeReloadOptions,
): () => void {
  cancelActiveUpgradeReload?.();
  const isMigrating = options?.isMigrating;
  let cancelled = false;
  let handle: unknown;

  const cancel = () => {
    cancelled = true;
    if (handle !== undefined && handle !== null) {
      globalThis.clearTimeout(handle as ReturnType<typeof setTimeout>);
      handle = undefined;
    }
    if (cancelActiveUpgradeReload === cancel) {
      cancelActiveUpgradeReload = null;
    }
  };

  const onDue = () => {
    if (cancelled) return;
    if (isMigrating?.()) {
      handle = schedule(onDue, UPGRADE_RELOAD_MIGRATING_RECHECK_MS);
      return;
    }
    if (cancelActiveUpgradeReload === cancel) {
      cancelActiveUpgradeReload = null;
    }
    reload();
  };

  cancelActiveUpgradeReload = cancel;
  handle = schedule(onDue, UPGRADE_RELOAD_DELAY_MS);
  return cancel;
}
