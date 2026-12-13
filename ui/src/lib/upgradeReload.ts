export const UPGRADE_RELOAD_DELAY_MS = 30_000;
export const UPGRADE_RELOAD_MIGRATING_RECHECK_MS = 2_000;

type ReloadScheduler = (callback: () => void, delayMs: number) => unknown;

export interface ScheduleUpgradeReloadOptions {
  /** Return true while the service is migrating the database; pauses the blind reload until migration ends. */
  isMigrating?: () => boolean;
}

export function scheduleUpgradeReload(
  reload: () => void,
  schedule: ReloadScheduler = (callback, delayMs) => globalThis.setTimeout(callback, delayMs),
  options?: ScheduleUpgradeReloadOptions,
): () => void {
  const isMigrating = options?.isMigrating;
  let cancelled = false;
  let handle: unknown;

  const onDue = () => {
    if (cancelled) return;
    if (isMigrating?.()) {
      handle = schedule(onDue, UPGRADE_RELOAD_MIGRATING_RECHECK_MS);
      return;
    }
    reload();
  };

  handle = schedule(onDue, UPGRADE_RELOAD_DELAY_MS);
  return () => {
    cancelled = true;
    if (handle !== undefined && handle !== null) {
      globalThis.clearTimeout(handle as ReturnType<typeof setTimeout>);
    }
  };
}
