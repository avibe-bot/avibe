import { useEffect, type FC } from 'react';

import { useApi } from '@/context/ApiContext';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { useNotificationPreferences } from '@/context/NotificationPreferencesContext';
import { hasNativeCapability, isAndroidCompatibility, isAndroidNativeShell, watchNativeCompatibilityReady } from '@/lib/native';
import { onPageReactivated, readPageActivity } from '@/lib/pageActivity';
import { useLatestRef } from '@/lib/useLatestRef';

type WebPushModule = typeof import('@/lib/webPush');

let loadedWebPush: WebPushModule | null = null;
let webPushPromise: Promise<WebPushModule> | null = null;

function loadWebPush(): Promise<WebPushModule> {
  if (loadedWebPush) return Promise.resolve(loadedWebPush);
  webPushPromise ??= import('@/lib/webPush').then(
    (mod) => {
      loadedWebPush = mod;
      return mod;
    },
    (error) => {
      webPushPromise = null;
      throw error;
    },
  );
  return webPushPromise;
}

/**
 * Keeps this device's notifications registered without Settings being open. In the App: its
 * enabled native subscription. In a browser on the computer that runs Avibe: the subscription
 * that binding this Avibe to an account stopped is taken back, when the page is in the
 * foreground and the browser already allows notifications (`restoreWebPushAfterBinding`).
 */
export const WebPushReconciler: FC = () => {
  const api = useApi();
  const { capabilities } = useInstanceAuthorization();
  const { preferences, loaded } = useNotificationPreferences();
  const canReconcile = capabilities.can_read_instance && loaded && preferences.enabled;
  const canReconcileRef = useLatestRef(canReconcile);

  useEffect(() => {
    let active = true;
    const reconcile = () => {
      if (!active || !canReconcileRef.current) return;
      const isNativePush = hasNativeCapability('push');
      if (loadedWebPush) {
        if (isNativePush) void loadedWebPush.reconcileWebPush(api);
        else void loadedWebPush.restoreWebPushAfterBinding(api);
        return;
      }
      void loadWebPush()
        .then((mod) => {
          if (!active || !canReconcileRef.current) return;
          if (isNativePush) void mod.reconcileWebPush(api);
          else void mod.restoreWebPushAfterBinding(api);
        })
        .catch(() => undefined);
    };
    // The App reconciles whenever it loads. A browser page loaded in a background tab waits
    // until it is the one in front; coming to the front is a reactivation.
    if (canReconcile && (hasNativeCapability('push') || readPageActivity())) reconcile();
    const stop = onPageReactivated(reconcile);
    // Android retries interrupted registration when connectivity returns.
    // localNotifications.changed is deliberately not a registration trigger.
    const online = () => { if (isAndroidNativeShell()) reconcile(); };
    window.addEventListener('online', online);
    const stopBridge = isAndroidCompatibility() && !hasNativeCapability('push')
      ? watchNativeCompatibilityReady(() => { if (hasNativeCapability('push')) reconcile(); })
      : undefined;
    return () => {
      active = false;
      stop();
      stopBridge?.();
      window.removeEventListener('online', online);
    };
  }, [api, canReconcile, canReconcileRef]);

  return null;
};
