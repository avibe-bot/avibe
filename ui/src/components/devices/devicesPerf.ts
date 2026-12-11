import { useMemo } from 'react';
import type { Device, DeviceActivity, OptimizeState } from './types';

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
