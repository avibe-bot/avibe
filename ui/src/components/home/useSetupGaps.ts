import { useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { useApi } from '../../context/ApiContext';
import { useInstanceAuthorization } from '../../context/InstanceAuthorizationContext';
import { useToast } from '../../context/ToastContext';
import { isDesktopShell } from '../../lib/desktopShell';
import type { SetupItem } from '../../lib/homePreferences';
import {
  dismissNativeNotificationSetup,
  enableNativeLocalNotifications,
  hasNativeCapability,
  isAndroidNativeShell,
  isNativeShell,
  nativeLocalNotificationStatus,
  onNativeLocalNotificationsChanged,
  watchNativeCompatibilityReady,
} from '../../lib/native';
import { getEnabledPlatforms } from '../../lib/platforms';
import { useRouteSurfaceActive } from '../../lib/routeSurfaceActivity';
import { useIsDesktop } from '../../lib/useIsDesktop';
import { readComputerUseStatus } from '../workbench/computerUseStatus';
import type { ComputerUseHost } from '../workbench/computerUseStatusCopy';

/** What the home has observed about each fact; `null` is "not known", never "missing". */
type Facts = {
  notifications: 'on' | 'off' | 'unavailable' | null;
  computerUseReady: boolean | null;
  /** The Runtime host's OS from the Computer Use status (`host_platform`); `macos` until read. */
  computerUseHost: ComputerUseHost;
  chatAppsConnected: boolean | null;
  phonePaired: boolean | null;
};

const UNKNOWN: Facts = {
  notifications: null,
  computerUseReady: null,
  computerUseHost: 'macos',
  chatAppsConnected: null,
  phonePaired: null,
};

export interface SetupGaps {
  /** The setup still missing, in the order Getting started lists it. Only what was observed to be
   *  missing: a fact not read yet, or unreadable, is not a gap. */
  pending: SetupItem[];
  /** The OS hosting Computer Use, so its item names the right setup (Windows: no permission grants). */
  computerUseHost: ComputerUseHost;
  /** An IM platform is enabled; `null` until the config has been read. */
  chatAppsConnected: boolean | null;
  /** Turn on this device's notifications in place, then read again. */
  enableNotifications: () => Promise<void>;
  /** Android's invitation is device-owned, including its permanent dismissal. */
  androidNotifications: boolean;
  dismissNotifications: () => Promise<void>;
}

/**
 * The readiness facts Getting started reads (ui/design: home/home/*), each from where the UI
 * already observes it, and each item fixed where it says:
 * - `model`: the main Bot's backend reports no model (`noModel`, read by the home) → Settings · Models;
 * - `notifications`: this device's Web Push is off where it could be on → turned on here;
 * - `computer_use`: the desktop app's Computer Use is not ready → its guide, Settings · Computer Use;
 * - `chat_apps`: no IM platform is enabled in the config → Settings · Platforms;
 * - `phone`: Avibe Cloud remote access is not paired → Settings · Remote access.
 * Everything but notifications is the instance's, so it is the Owner's to fix; a phone does not
 * offer to continue on a phone. The desktop app's own notification switch is not observable from
 * the page, so in the app only Web Push speaks for notifications. Read when shown, again when the
 * home is uncovered (the way back from the place it was fixed) and when the window regains focus.
 */
export function useSetupGaps({ owner, noModel }: { owner: boolean; noModel: boolean }): SetupGaps {
  const api = useApi();
  const surfaceActive = useRouteSurfaceActive();
  const desktop = useIsDesktop();
  const { capabilities } = useInstanceAuthorization();
  const canPush = capabilities.can_read_instance && !isNativeShell() && !isAndroidNativeShell();
  const androidNotifications = capabilities.can_read_instance && isAndroidNativeShell();
  const [facts, setFacts] = useState<Facts>(UNKNOWN);
  const { showToast } = useToast();
  const { t } = useTranslation();

  const read = useCallback(() => {
    const learn = (patch: Partial<Facts>) => setFacts((current) => ({ ...current, ...patch }));
    if (canPush) {
      void import('../../lib/webPush')
        .then((mod) => mod.readWebPushDeviceState(api))
        .then((notifications) => learn({ notifications }))
        .catch(() => undefined);
    }
    if (androidNotifications) {
      void nativeLocalNotificationStatus().then((status) => {
        learn({ notifications: status?.state === 'on' && status.permission === 'granted'
          && status.pushOptInRequired && status.pushSetupRequired ? 'off' : 'unavailable' });
      }).catch(() => undefined);
    }
    if (!owner) return;
    if (isDesktopShell()) {
      void readComputerUseStatus().then((read) => {
        if (read) {
          learn({
            computerUseReady: read.kind === 'status' ? read.status.status === 'ready' : null,
            computerUseHost: read.host,
          });
        }
      });
    }
    void api.getConfig({ cache: false })
      .then((config) => learn({ chatAppsConnected: getEnabledPlatforms(config).length > 0 }))
      .catch(() => {});
    void api.remoteAccessStatus()
      .then((status) => {
        if (status?.ok !== false && typeof status?.paired === 'boolean') learn({ phonePaired: status.paired });
      })
      .catch(() => {});
  }, [api, canPush, androidNotifications, owner]);

  useEffect(() => {
    if (!surfaceActive) return;
    queueMicrotask(read);
    window.addEventListener('focus', read);
    const stopChanges = androidNotifications ? onNativeLocalNotificationsChanged(read) : undefined;
    const stopBridge = androidNotifications ? watchNativeCompatibilityReady(read) : undefined;
    return () => {
      window.removeEventListener('focus', read);
      stopChanges?.();
      stopBridge?.();
    };
  }, [read, surfaceActive, androidNotifications]);

  const dismissNotifications = useCallback(async () => {
    if (!androidNotifications) return;
    try {
      await dismissNativeNotificationSetup();
      setFacts((current) => ({ ...current, notifications: 'unavailable' }));
    } catch {
      showToast(t('workbench.inbox.notifications.disableNotSaved'), 'error');
    }
  }, [androidNotifications, showToast, t]);

  const enableNotifications = useCallback(async () => {
    if (androidNotifications) {
      try {
        // One gesture gives native consent first. Native also consumes the invitation,
        // so a failed registration never makes the home ask again.
        const local = await enableNativeLocalNotifications();
        setFacts((current) => ({ ...current, notifications: 'unavailable' }));
        if (local?.state === 'on' && !local.pushOptInRequired && hasNativeCapability('push')) {
          try {
            await import('../../lib/webPush').then((mod) => mod.enableWebPush(api));
          } catch {
            // Keep local alerts on and explain the current background-delivery limit.
            const status = await nativeLocalNotificationStatus().catch(() => null);
            const key = status?.pushFailure === 'google_unreachable' ? 'googleUnreachable' : 'backgroundUnavailable';
            showToast(t(`workbench.inbox.notifications.${key}`), 'warning');
          }
        }
      } catch {
        showToast(t('workbench.inbox.notifications.enableFailed'), 'error');
      }
      return;
    }
    if (!canPush) return;
    let webPush: typeof import('../../lib/webPush');
    try {
      webPush = await import('../../lib/webPush');
    } catch {
      showToast(t('workbench.inbox.notifications.enableFailed'), 'error');
      return;
    }
    let failed = false;
    let refused = false;
    try {
      await webPush.enableWebPush(api);
    } catch (error) {
      // The browser's prompt was refused or failed; the read below says where it stands.
      failed = true;
      refused = (error instanceof Error && error.message === 'permission_denied')
        || (typeof Notification !== 'undefined' && Notification.permission === 'denied');
    }
    const notifications = await webPush.readWebPushDeviceState(api);
    setFacts((current) => ({ ...current, notifications }));
    // Not on, and not by the person's choice: say so. A read that fails too (`unavailable`) drops
    // the item from the list, which would otherwise look like success.
    if (failed && !refused && notifications !== 'on') {
      showToast(t('workbench.inbox.notifications.enableFailed'), 'error');
    }
  }, [api, canPush, androidNotifications, showToast, t]);

  const pending: SetupItem[] = [];
  if (owner && noModel) pending.push('model');
  if (facts.notifications === 'off') pending.push('notifications');
  if (owner && facts.computerUseReady === false) pending.push('computer_use');
  if (owner && facts.chatAppsConnected === false) pending.push('chat_apps');
  if (owner && desktop && facts.phonePaired === false) pending.push('phone');
  return {
    pending,
    computerUseHost: facts.computerUseHost,
    chatAppsConnected: owner ? facts.chatAppsConnected : null,
    enableNotifications,
    androidNotifications,
    dismissNotifications,
  };
}
