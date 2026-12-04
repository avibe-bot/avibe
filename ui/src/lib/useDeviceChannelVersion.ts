import { useEffect, useSyncExternalStore } from 'react';

import { apiFetch } from './apiFetch';
import {
  ensureDeviceChannelVersion,
  getDeviceChannelRestartHint,
  getDeviceChannelVersionStatus,
  requestDeviceChannelVersion,
  subscribeDeviceChannelRestartHint,
  subscribeDeviceChannelVersion,
  type DeviceChannelVersionStatus,
} from './deviceLink';
import { onPageReactivated } from './pageActivity';

/**
 * Subscribes to the single document-scoped `/api/version` device-channel probe
 * owned by `deviceLink.ts`. Legacy page consumers run ONLY on `'legacy'`.
 * When `enabled` is false, returns the current cached status without starting a probe.
 *
 * - On mount (while `pending` or `indeterminate`): probes once `retryNotBefore` has passed
 *   and drives bounded automatic backoff (2 s, 5 s, 15 s, honoring `Retry-After`).
 * - On reactivation: retries `indeterminate` (once `retryNotBefore` passes) and re-probes
 *   an unpinned `legacy` cache so an in-place switch to `v1` makes consumers inert.
 */
export function useDeviceChannelVersion(enabled = true): DeviceChannelVersionStatus {
  const status = useSyncExternalStore(
    subscribeDeviceChannelVersion,
    getDeviceChannelVersionStatus,
    getDeviceChannelVersionStatus,
  );

  useEffect(() => {
    if (!enabled) return undefined;
    const current = getDeviceChannelVersionStatus();
    if (current === 'pending' || current === 'indeterminate') {
      void ensureDeviceChannelVersion(apiFetch);
    }
    const stop = onPageReactivated(() => {
      if (getDeviceChannelVersionStatus() === 'v1') return;
      void requestDeviceChannelVersion(apiFetch, undefined, {
        honorRetryNotBefore: true,
        reprobeLegacy: true,
        scheduleAutoRetry: true,
      });
    });
    return stop;
  }, [enabled]);

  return status;
}

/**
 * True while the phone link has failed through every back-off on an answer that carried the instance's
 * restart sentence (a quiet unmoved home). It never starts a probe or arms a timer; it ends when the link succeeds.
 */
export function useDeviceChannelRestartHint(): boolean {
  return useSyncExternalStore(
    subscribeDeviceChannelRestartHint,
    getDeviceChannelRestartHint,
    getDeviceChannelRestartHint,
  );
}
