export const UPGRADE_RELOAD_DELAY_MS = 30_000;
export const UPGRADE_RELOAD_MIGRATING_RECHECK_MS = 2_000;

type ReloadScheduler = (callback: () => void, delayMs: number) => unknown;

export interface ScheduleUpgradeReloadOptions {
  /** Return true while the service is migrating the database; pauses the blind reload until migration ends. */
  isMigrating?: () => boolean;
  /** Interval to recheck while paused on database migration (defaults to 2 s). */
  recheckDelayMs?: number;
  /** Custom timer cancellation matching `schedule` (defaults to `window.clearTimeout`). */
  cancel?: (handle: unknown) => void;
}

export function scheduleUpgradeReload(
  reload: () => void,
  schedule: ReloadScheduler = (callback, delayMs) => window.setTimeout(callback, delayMs),
  options?: ScheduleUpgradeReloadOptions,
): () => void {
  const isMigrating = options?.isMigrating;
  const recheckDelayMs = options?.recheckDelayMs ?? UPGRADE_RELOAD_MIGRATING_RECHECK_MS;
  const cancelSchedule = options?.cancel ?? ((handle: unknown) => {
    if (handle !== undefined && handle !== null && typeof window !== 'undefined') {
      window.clearTimeout(handle as number);
    }
  });
  let cancelled = false;
  let handle: unknown;

  const onDue = () => {
    if (cancelled) return;
    if (isMigrating?.()) {
      handle = schedule(onDue, recheckDelayMs);
      return;
    }
    reload();
  };

  handle = schedule(onDue, UPGRADE_RELOAD_DELAY_MS);
  return () => {
    cancelled = true;
    cancelSchedule(handle);
  };
}
