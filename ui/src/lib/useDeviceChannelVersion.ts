import { useEffect, useSyncExternalStore } from 'react';

import { apiFetch } from './apiFetch';
import {
  ensureDeviceChannelVersion,
  getDeviceChannelVersionStatus,
  requestDeviceChannelVersion,
  subscribeDeviceChannelVersion,
  type DeviceChannelVersionStatus,
} from './deviceLink';
import { onPageReactivated } from './pageActivity';

/**
 * Subscribes to the single document-scoped `/api/version` device-channel probe
 * owned by `deviceLink.ts`. Legacy page consumers run ONLY on `'legacy'`.
 * When `enabled` is false, returns the current cached status without starting a probe.
 */
export function useDeviceChannelVersion(enabled = true): DeviceChannelVersionStatus {
  const status = useSyncExternalStore(
    subscribeDeviceChannelVersion,
    getDeviceChannelVersionStatus,
    getDeviceChannelVersionStatus,
  );

  useEffect(() => {
    if (!enabled) return undefined;
    if (getDeviceChannelVersionStatus() === 'pending') {
      void ensureDeviceChannelVersion(apiFetch);
    }
    const stop = onPageReactivated(() => {
      const current = getDeviceChannelVersionStatus();
      if (current === 'pending' || current === 'indeterminate') {
        void requestDeviceChannelVersion(apiFetch, undefined, { honorRetryNotBefore: true });
      }
    });
    return stop;
  }, [enabled]);

  return status;
}
