import { useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Bell, BellOff, Loader2 } from 'lucide-react';

import {
  areAndroidNotificationSettingsPending,
  disableNativeLocalNotifications,
  enableNativeLocalNotifications,
  hasAndroidNotificationSettings,
  hasNativeCapability,
  nativeLocalNotificationStatus,
  onNativeLocalNotificationsChanged,
  testNativeLocalNotifications,
  watchNativeCompatibilityReady,
  type NativeLocalNotificationStatus,
} from '@/lib/native';
import { useApi } from '@/context/ApiContext';
import { onPageReactivated } from '@/lib/pageActivity';
import { useToast } from '@/context/ToastContext';
import { Badge } from '../ui/badge';
import { Button } from '../ui/button';

type Status = 'checking' | 'unsupported' | NativeLocalNotificationStatus['state'];

export const AndroidNotificationControl: React.FC = () => {
  const { t } = useTranslation();
  const { showToast } = useToast();
  const api = useApi();
  const [details, setDetails] = useState<NativeLocalNotificationStatus | null>(null);
  const [pushFailed, setPushFailed] = useState(false);
  const [status, setStatus] = useState<Status>('checking');
  const [busy, setBusy] = useState(false);
  const [testing, setTesting] = useState(false);

  const applyStatus = useCallback((result: NativeLocalNotificationStatus) => {
    setStatus(result.pushOptInRequired ? 'off' : result.state);
    setDetails(result);
    if (result.state === 'off' || result.pushFailure === null) setPushFailed(false);
  }, []);

  const refresh = useCallback(async () => {
    if (!hasAndroidNotificationSettings()) {
      setStatus(areAndroidNotificationSettingsPending() ? 'checking' : 'unsupported');
      return null;
    }
    try {
      const result = await nativeLocalNotificationStatus();
      if (result) {
        applyStatus(result);
      }
      return result;
    } catch {
      setStatus((current) => current === 'checking' ? 'off' : current);
      return null;
    }
  }, [applyStatus]);

  useEffect(() => {
    const initial = window.setTimeout(() => { void refresh(); }, 0);
    const stopCompatibility = watchNativeCompatibilityReady(() => { void refresh(); });
    const stopForeground = onPageReactivated(() => { void refresh(); });
    const stopChanges = onNativeLocalNotificationsChanged(() => { void refresh(); });
    const online = () => { void refresh(); };
    window.addEventListener('online', online);
    return () => {
      window.clearTimeout(initial);
      stopCompatibility?.();
      stopForeground();
      stopChanges();
      window.removeEventListener('online', online);
    };
  }, [refresh]);

  const enable = async () => {
    setBusy(true);
    try {
      const result = await enableNativeLocalNotifications();
      if (result) {
        applyStatus(result);
        if (result.state === 'on' && !result.pushOptInRequired && hasNativeCapability('push')) {
          try {
            await import('@/lib/webPush').then(({ enableWebPush }) => enableWebPush(api));
            setPushFailed(false);
            await refresh();
          } catch {
            await refresh();
            setPushFailed(true);
          }
        }
      }
    } catch {
      showToast(t('workbench.inbox.notifications.enableFailed'), 'error');
    } finally {
      setBusy(false);
    }
  };

  const test = async () => {
    setTesting(true);
    try {
      const result = await testNativeLocalNotifications();
      if (result) {
        applyStatus(result);
        showToast(
          t(result.posted
            ? 'workbench.inbox.notifications.testSent'
            : 'workbench.inbox.notifications.testFailed', { count: 0 }),
          result.posted ? 'success' : 'error',
        );
      }
    } catch {
      showToast(t('workbench.inbox.notifications.testFailed', { count: 0 }), 'error');
    } finally {
      setTesting(false);
    }
  };

  const disable = async () => {
    setBusy(true);
    try {
      const result = await disableNativeLocalNotifications();
      if (result) {
        // Native disable owns revocation for every instance on this phone.
        applyStatus(result);
      }
    } catch {
      showToast(t('workbench.inbox.notifications.disableNotSaved'), 'error');
    } finally {
      setBusy(false);
    }
  };

  if (status === 'checking') {
    return (
      <Badge variant="secondary" className="h-8 rounded-lg px-3">
        <Loader2 className="size-3 animate-spin" />
        {t('workbench.inbox.notifications.checking')}
      </Badge>
    );
  }

  if (status === 'unsupported') {
    return (
      <Badge variant="secondary" className="h-8 rounded-lg px-3">
        <BellOff className="size-3" />
        {t('workbench.inbox.notifications.androidUpdateRequired')}
      </Badge>
    );
  }

  const hintKey = details?.googleServicesMissing
    ? 'noGoogle'
    : status === 'on' && details?.pushFailure === 'google_unreachable'
      ? 'googleUnreachable'
      : status === 'on' && (details?.pushFailure === 'unavailable' || pushFailed || details?.googleServices === false)
        ? 'backgroundUnavailable'
        : null;
  const hint = hintKey && (
    <span role="status" className="text-xs text-muted-foreground">
      {t(`workbench.inbox.notifications.${hintKey}`)}
    </span>
  );

  if (status === 'on') {
    return (
      <div className="flex min-w-0 flex-wrap items-center gap-2">
        {hint}
        <Badge variant="success" className="h-8 min-w-0 rounded-lg px-3">
          <Bell className="size-3" />
          <span className="truncate">{t('workbench.inbox.notifications.enabled')}</span>
        </Badge>
        <Button
          type="button"
          variant="secondary"
          size="xs"
          onClick={test}
          disabled={testing || busy}
          className="shrink-0"
        >
          {testing ? <Loader2 className="animate-spin" /> : <Bell className="size-3.5" />}
          {t('workbench.inbox.notifications.test')}
        </Button>
        <Button
          type="button"
          variant="ghost"
          size="xs"
          onClick={disable}
          disabled={busy || testing}
          className="shrink-0"
        >
          {busy ? <Loader2 className="animate-spin" /> : <BellOff className="size-3.5" />}
          {t('workbench.inbox.notifications.disable')}
        </Button>
      </div>
    );
  }

  return (
    <>
      {hint}
      <Button type="button" variant="outline-cyan" size="xs" onClick={enable} disabled={busy}>
        {busy ? <Loader2 className="animate-spin" /> : <Bell className="size-3.5" />}
        {t('workbench.inbox.notifications.enable')}
      </Button>
    </>
  );
};
