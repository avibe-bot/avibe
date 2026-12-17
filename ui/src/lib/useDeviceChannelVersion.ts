import { useEffect, useSyncExternalStore } from 'react';

import { apiFetch } from './apiFetch';
import {
  getDeviceChannelRestartHint,
  getDeviceChannelVersionStatus,
  subscribeDeviceChannelRestartHint,
  subscribeDeviceChannelVersion,
  type DeviceChannelRestartHint,
  type DeviceChannelVersionStatus,
} from './deviceLinkState';
import { onPageReactivated } from './pageActivity';

type DeviceLinkModule = typeof import('./deviceLink');

let loadedDeviceLink: DeviceLinkModule | null = null;
let deviceLinkPromise: Promise<DeviceLinkModule> | null = null;

function loadDeviceLink(): Promise<DeviceLinkModule> {
  if (loadedDeviceLink) return Promise.resolve(loadedDeviceLink);
  deviceLinkPromise ??= import('./deviceLink').then(
    (mod) => {
      loadedDeviceLink = mod;
      return mod;
    },
    (error) => {
      deviceLinkPromise = null;
      throw error;
    },
  );
  return deviceLinkPromise;
}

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
    let active = true;
    const ensure = () => {
      const current = getDeviceChannelVersionStatus();
      if (current !== 'pending' && current !== 'indeterminate') return;
      if (loadedDeviceLink) {
        void loadedDeviceLink.ensureDeviceChannelVersion(apiFetch);
        return;
      }
      void loadDeviceLink()
        .then((mod) => {
          if (!active) return;
          const latest = getDeviceChannelVersionStatus();
          if (latest === 'pending' || latest === 'indeterminate') {
            void mod.ensureDeviceChannelVersion(apiFetch);
          }
        })
        .catch(() => undefined);
    };
    ensure();
    const stop = onPageReactivated(() => {
      if (getDeviceChannelVersionStatus() === 'v1') return;
      const opts = {
        honorRetryNotBefore: true,
        reprobeLegacy: true,
        scheduleAutoRetry: true,
      };
      if (loadedDeviceLink) {
        void loadedDeviceLink.requestDeviceChannelVersion(apiFetch, undefined, opts);
        return;
      }
      void loadDeviceLink()
        .then((mod) => {
          if (!active || getDeviceChannelVersionStatus() === 'v1') return;
          void mod.requestDeviceChannelVersion(apiFetch, undefined, opts);
        })
        .catch(() => undefined);
    });
    return () => {
      active = false;
      stop();
    };
  }, [enabled]);

  return status;
}

/**
 * The instance's restart sentence while the phone link has failed through every back-off on an answer
 * that carried one; null otherwise. It never starts a probe or arms a timer; it ends when the link succeeds
 * or an answered probe arrives without a hint.
 */
export function useDeviceChannelRestartHint(): DeviceChannelRestartHint | null {
  return useSyncExternalStore(
    subscribeDeviceChannelRestartHint,
    getDeviceChannelRestartHint,
    getDeviceChannelRestartHint,
  );
}
