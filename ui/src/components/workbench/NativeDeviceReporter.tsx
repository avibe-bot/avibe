import { useEffect, type FC } from 'react';

import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { apiFetch } from '@/lib/apiFetch';
import { forgetDeviceLinkAttempts } from '@/lib/deviceLinkState';
import {
  DESKTOP_DEVICE_EVENT,
  desktopDeviceDescription,
  hasNativeCapability,
  hasNativeDeviceLinkV1,
} from '@/lib/native';
import { onPageReactivated } from '@/lib/pageActivity';
import { useDeviceChannelVersion } from '@/lib/useDeviceChannelVersion';

type DeviceReportModule = typeof import('@/lib/deviceReport');
type DeviceLinkModule = typeof import('@/lib/deviceLink');

let loadedDeviceReport: DeviceReportModule | null = null;
let deviceReportPromise: Promise<DeviceReportModule> | null = null;

function loadDeviceReport(): Promise<DeviceReportModule> {
  if (loadedDeviceReport) return Promise.resolve(loadedDeviceReport);
  deviceReportPromise ??= import('@/lib/deviceReport').then(
    (mod) => {
      loadedDeviceReport = mod;
      return mod;
    },
    (error) => {
      deviceReportPromise = null;
      throw error;
    },
  );
  return deviceReportPromise;
}

let loadedDeviceLink: DeviceLinkModule | null = null;
let deviceLinkPromise: Promise<DeviceLinkModule> | null = null;

function loadDeviceLink(): Promise<DeviceLinkModule> {
  if (loadedDeviceLink) return Promise.resolve(loadedDeviceLink);
  deviceLinkPromise ??= import('@/lib/deviceLink').then(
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

/** Desktop & browser reporter: handles Desktop's ticketless description with no version probe. */
const DesktopNativeDeviceReporter: FC = () => {
  useEffect(() => {
    let active = true;
    const report = () => {
      if (desktopDeviceDescription() === undefined) return;
      if (loadedDeviceReport) {
        void loadedDeviceReport.reportNativeDevice(apiFetch, { healthBinding: false });
        return;
      }
      void loadDeviceReport()
        .then((mod) => {
          if (!active || desktopDeviceDescription() === undefined) return;
          void mod.reportNativeDevice(apiFetch, { healthBinding: false });
        })
        .catch(() => undefined);
    };
    report();
    // The Desktop app describes the computer once this page is its committed view of the
    // instance, which may be after the page has mounted.
    window.addEventListener(DESKTOP_DEVICE_EVENT, report);
    // Once a page has reported, this does nothing; it retries one the App
    // refused while it was still confirming the account.
    const stop = onPageReactivated(report);
    return () => {
      active = false;
      window.removeEventListener(DESKTOP_DEVICE_EVENT, report);
      stop();
    };
  }, []);
  return null;
};

/**
 * Legacy iOS shell reporter (has `device` capability without `deviceLink` v1):
 * solicits a legacy Health binding ticket ONLY on a positive `legacy` version probe.
 * On `v1`, sends only the ordinary ticketless installation description.
 * On `pending` / `indeterminate`, stays inert until the probe settles.
 */
const LegacyIosNativeDeviceReporter: FC = () => {
  const channelVersion = useDeviceChannelVersion(true);

  useEffect(() => {
    if (channelVersion !== 'legacy' && channelVersion !== 'v1') return undefined;
    let active = true;
    const healthBinding = channelVersion === 'legacy';
    const report = () => {
      if (!hasNativeCapability('device')) return;
      if (loadedDeviceReport) {
        void loadedDeviceReport.reportNativeDevice(apiFetch, { healthBinding });
        return;
      }
      void loadDeviceReport()
        .then((mod) => {
          if (!active || !hasNativeCapability('device')) return;
          void mod.reportNativeDevice(apiFetch, { healthBinding });
        })
        .catch(() => undefined);
    };
    report();
    const stop = onPageReactivated(report);
    return () => {
      active = false;
      stop();
    };
  }, [channelVersion]);

  return null;
};

/** Device channel v1 reporter: runs only on a primary iOS shell advertising capabilities.deviceLink === 1. */
const V1NativeDeviceReporter: FC = () => {
  const { remote, instanceRole, provisional, readerPrincipal } = useInstanceAuthorization();

  useEffect(() => {
    if (!remote || instanceRole === null) {
      forgetDeviceLinkAttempts();
      return undefined;
    }
    if (provisional) return undefined;
    const options = {
      request: apiFetch,
      principal: readerPrincipal ?? null,
    };
    if (loadedDeviceLink) {
      return loadedDeviceLink.startDeviceLinkSession(options);
    }
    let cancelled = false;
    let stop: (() => void) | undefined;
    void loadDeviceLink()
      .then((mod) => {
        if (cancelled) return;
        stop = mod.startDeviceLinkSession(options);
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
      stop?.();
    };
  }, [remote, instanceRole, provisional, readerPrincipal]);

  return null;
};

/** In the iOS App or the Desktop app, tells this instance's device list who this iPhone or computer is. */
export const NativeDeviceReporter: FC = () => {
  if (hasNativeDeviceLinkV1()) return <V1NativeDeviceReporter />;
  if (hasNativeCapability('device')) return <LegacyIosNativeDeviceReporter />;
  return <DesktopNativeDeviceReporter />;
};
