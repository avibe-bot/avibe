import { useMemo } from 'react';
import type { Device, DeviceActivity, DirectPreference, OptimizeState, UnlinkedHealth } from './types';

/**
 * Fast structural equality for JSON-shaped API payloads so identical 30 s
 * background refreshes preserve React state references and skip full-page
 * view re-renders.
 */
export function isJsonEqual(a: unknown, b: unknown): boolean {
  if (Object.is(a, b)) return true;
  if (a === null || b === null || typeof a !== 'object' || typeof b !== 'object') return false;
  if (Array.isArray(a) || Array.isArray(b)) {
    if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
    for (let i = 0; i < a.length; i += 1) {
      if (!isJsonEqual(a[i], b[i])) return false;
    }
    return true;
  }
  const objA = a as Record<string, unknown>;
  const objB = b as Record<string, unknown>;
  const keysA = Object.keys(objA);
  const keysB = Object.keys(objB);
  if (keysA.length !== keysB.length) return false;
  for (let i = 0; i < keysA.length; i += 1) {
    const key = keysA[i];
    if (!Object.prototype.hasOwnProperty.call(objB, key)) return false;
    if (!isJsonEqual(objA[key], objB[key])) return false;
  }
  return true;
}

/** Return `prev` when structurally equal to `next`, so `setState` bails out cleanly. */
export function keepIfEqual<T>(prev: T, next: T): T {
  return isJsonEqual(prev, next) ? prev : next;
}

const EMPTY_RECENT: DeviceActivity[] = [];

/**
 * Index the top 3 recent activities per device in a single O(A) pass instead of
 * scanning the full activity list for every device (O(D × A)).
 */
export function enrichDevicesWithActivity(
  devices: readonly Device[],
  activity: readonly DeviceActivity[],
  closed: boolean,
): Device[] {
  const recentByDevice = new Map<string, DeviceActivity[]>();
  for (let i = 0; i < activity.length; i += 1) {
    const item = activity[i];
    const id = item.deviceId;
    if (!id) continue;
    let bucket = recentByDevice.get(id);
    if (!bucket) {
      bucket = [item];
      recentByDevice.set(id, bucket);
    } else if (bucket.length < 3) {
      bucket.push(item);
    }
  }
  return devices.map((each) => ({
    ...each,
    online: closed && each.kind !== 'host' ? undefined : each.online,
    recent: recentByDevice.get(each.id) ?? EMPTY_RECENT,
  }));
}

/**
 * Stabilize `useOptimizeRoute`'s newly-allocated object across `useNow()` ticks
 * when none of its visible fields changed.
 */
export function useStableOptimizeState(optimize: OptimizeState): OptimizeState {
  const waitKind = optimize.wait?.kind;
  const waitTime = optimize.wait && 'time' in optimize.wait ? optimize.wait.time : undefined;
  return useMemo<OptimizeState>(() => {
    const wait: OptimizeState['wait'] =
      waitKind === 'due'
        ? { kind: 'due' }
        : waitKind === 'manual' || waitKind === 'automatic'
          ? { kind: waitKind, time: waitTime ?? '' }
          : undefined;
    return {
      busy: optimize.busy,
      disabled: optimize.disabled,
      started: optimize.started,
      problem: optimize.problem,
      wait,
    };
  }, [optimize.busy, optimize.disabled, optimize.started, optimize.problem, waitKind, waitTime]);
}

function localDayKey(now: number): string {
  const d = new Date(now);
  return `${d.getFullYear()}-${d.getMonth()}-${d.getDate()}`;
}

/**
 * Bucket matching `formatRelativeTime` / `deviceTime(..., 'ago')` so memoized
 * views re-render when and only when a visible relative-time string changes.
 */
function relativeTimeBucket(iso: string, now: number): string {
  const then = Date.parse(iso);
  if (!Number.isFinite(then)) return '';
  const diffSec = Math.round((now - then) / 1000);
  if (diffSec < 60) return 'now';
  const mins = Math.round(diffSec / 60);
  if (mins < 60) return `m:${mins}`;
  const hours = Math.round(mins / 60);
  if (hours < 24) return `h:${hours}`;
  const days = Math.round(hours / 24);
  if (days <= 7) return `d:${days}`;
  return 'old';
}

/**
 * Compute a compact key representing all time-dependent labels rendered by
 * `DevicesPageView` (`deviceTime(..., 'ago' | 'stamp' | 'date')`, `timeParts`,
 * `signedInText`): changes at local midnight whenever dated labels exist, and
 * at the exact relative-time bucket boundary for offline `lastActiveAt` rows.
 */
export function computeDevicesTimeDisplayKey(
  devices: readonly Device[],
  activity: readonly DeviceActivity[],
  unlinkedHealth: readonly UnlinkedHealth[],
  now: number,
): string {
  let hasDated = activity.length > 0 || unlinkedHealth.some((item) => Boolean(item.lastSeenAt));
  const agoBuckets: string[] = [];
  for (let i = 0; i < devices.length; i += 1) {
    const d = devices[i];
    if (!hasDated) {
      if (d.signedInAt || d.lastActiveAt || d.functions.some((fn) => fn.kind === 'health' && Boolean(fn.syncedAt))) {
        hasDated = true;
      }
    }
    if (!d.online && d.lastActiveAt) {
      agoBuckets.push(`${d.id}=${relativeTimeBucket(d.lastActiveAt, now)}`);
    }
  }
  if (!hasDated && agoBuckets.length === 0) return '';
  return agoBuckets.length > 0 ? `${localDayKey(now)}|${agoBuckets.join(',')}` : localDayKey(now);
}

/**
 * Compute a compact key for time-dependent labels in `ConnectionPageView`
 * (`preference.reverted.at` and `returnedToAutomatic.at`), which depend only
 * on the local calendar day ("Today" / "Yesterday" / date).
 */
export function computeConnectionTimeDisplayKey(
  preference: DirectPreference | undefined,
  returnedToAutomaticAt: string | undefined,
  now: number,
): string {
  if (!preference?.reverted && !returnedToAutomaticAt) return '';
  return localDayKey(now);
}
