import { useEffect, type FC } from 'react';

import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { apiFetch } from '@/lib/apiFetch';
import { forgetDeviceLinkAttempts, startDeviceLinkSession } from '@/lib/deviceLink';
import { reportNativeDevice } from '@/lib/deviceReport';
import {
  DESKTOP_DEVICE_EVENT,
  desktopDeviceDescription,
  hasNativeCapability,
  hasNativeDeviceLinkV1,
} from '@/lib/native';
import { onPageReactivated } from '@/lib/pageActivity';

/** Released reporter: byte-identical behaviour whenever the shell does not advertise deviceLink v1. */
const ReleasedNativeDeviceReporter: FC = () => {
  useEffect(() => {
    const report = () => {
      if (!hasNativeCapability('device') && desktopDeviceDescription() === undefined) return;
      void reportNativeDevice(apiFetch);
    };
    report();
    // The Desktop app describes the computer once this page is its committed view of the
    // instance, which may be after the page has mounted.
    window.addEventListener(DESKTOP_DEVICE_EVENT, report);
    // Once a page has reported, this does nothing; it retries one the App
    // refused while it was still confirming the account.
    const stop = onPageReactivated(report);
    return () => {
      window.removeEventListener(DESKTOP_DEVICE_EVENT, report);
      stop();
    };
  }, []);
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
    return startDeviceLinkSession({
      request: apiFetch,
      principal: readerPrincipal ?? null,
    });
  }, [remote, instanceRole, provisional, readerPrincipal]);

  return null;
};

/** In the iOS App or the Desktop app, tells this instance's device list who this iPhone or computer is. */
export const NativeDeviceReporter: FC = () => (
  hasNativeDeviceLinkV1() ? <V1NativeDeviceReporter /> : <ReleasedNativeDeviceReporter />
);
