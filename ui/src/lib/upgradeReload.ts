export const UPGRADE_RELOAD_DELAY_MS = 30_000;
export const UPGRADE_RELOAD_MIGRATING_RECHECK_MS = 2_000;
export const UPGRADE_RELOAD_LOOK_MS = 1_000;
/** A read that hangs longer than this, as through a tunnel whose other end is gone, is no answer. */
export const UPGRADE_RELOAD_ANSWER_MS = 5_000;
/** After this much looking without any answer the page reloads all the same: what the panel says would no longer be
 *  true. Only time spent looking counts, not that of a phone asleep or of a database being migrated. */
export const UPGRADE_RELOAD_GIVE_UP_MS = 120_000;

type ReloadScheduler = (callback: () => void, delayMs: number) => unknown;

export interface ScheduleUpgradeReloadOptions {
  /** Return true while the service is migrating the database; pauses the reload until migration ends. */
  isMigrating?: () => boolean;
  /** Reads which version answers now, null when one answers without saying; rejects while nothing answers. */
  answering?: () => Promise<string | null>;
  /** The version that ran when the restart was asked for. */
  from?: string | null;
}

// Keep a single page-lifetime pending reload handle so dismissing a transient UI
// host (such as the mobile More sheet) cannot cancel an accepted upgrade's reload,
// while a newer upgrade/restart supersedes any older timer.
let cancelActiveUpgradeReload: (() => void) | null = null;

/** Reloads the page once Avibe is back from a restart this page asked for.
 *
 *  With `answering` it looks every second. Another version, or any answer after a moment without one, says that the
 *  restart is over; a single lost read does not, since a phone loses one now and then. Without such a sign it reloads
 *  after 30 seconds, but only while something answers: a reload into nothing would leave the browser's own error page. */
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

  const due = Date.now() + UPGRADE_RELOAD_DELAY_MS;
  let away = false;
  let silent = 0;
  let lastFailed: number | null = null;
  const heard = () => {
    silent = 0;
    lastFailed = null;
  };
  const back = async (): Promise<boolean> => {
    if (!options?.answering) return true;
    const asked = Date.now();
    let limit: ReturnType<typeof setTimeout> | undefined;
    try {
      const version = await Promise.race([
        options.answering(),
        new Promise<never>((_resolve, reject) => {
          limit = globalThis.setTimeout(() => reject(new Error('no answer')), UPGRADE_RELOAD_ANSWER_MS);
        }),
      ]);
      heard();
      return away || Date.now() >= due || (version !== null && version !== options.from);
    } catch {
      const now = Date.now();
      silent += Math.min(now - (lastFailed ?? asked), UPGRADE_RELOAD_LOOK_MS + UPGRADE_RELOAD_ANSWER_MS);
      lastFailed = now;
      away ||= silent >= UPGRADE_RELOAD_LOOK_MS;
      return silent >= UPGRADE_RELOAD_GIVE_UP_MS;
    } finally {
      globalThis.clearTimeout(limit);
    }
  };

  const look = async () => {
    if (cancelled) return;
    if (isMigrating?.()) {
      away = true;
      heard();
      handle = schedule(look, UPGRADE_RELOAD_MIGRATING_RECHECK_MS);
      return;
    }
    const over = await back();
    if (cancelled) return;
    if (!over) {
      handle = schedule(look, UPGRADE_RELOAD_LOOK_MS);
      return;
    }
    if (cancelActiveUpgradeReload === cancel) {
      cancelActiveUpgradeReload = null;
    }
    reload();
  };

  cancelActiveUpgradeReload = cancel;
  handle = schedule(look, options?.answering ? UPGRADE_RELOAD_LOOK_MS : UPGRADE_RELOAD_DELAY_MS);
  return cancel;
}
