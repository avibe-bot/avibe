import { useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Bell, BellOff, Loader2 } from 'lucide-react';

import {
  areAndroidNotificationSettingsPending,
  disableNativeLocalNotifications,
  enableNativeLocalNotifications,
  hasAndroidNotificationSettings,
  nativeLocalNotificationStatus,
  testNativeLocalNotifications,
  watchNativeCompatibilityReady,
  type NativeLocalNotificationStatus,
} from '@/lib/native';
import { onPageReactivated } from '@/lib/pageActivity';
import { useToast } from '@/context/ToastContext';
import { Badge } from '../ui/badge';
import { Button } from '../ui/button';

type Status = 'checking' | 'unsupported' | NativeLocalNotificationStatus['state'];

export const AndroidNotificationControl: React.FC = () => {
  const { t } = useTranslation();
  const { showToast } = useToast();
  const [status, setStatus] = useState<Status>('checking');
  const [busy, setBusy] = useState(false);
  const [testing, setTesting] = useState(false);

  const refresh = useCallback(async () => {
    if (!hasAndroidNotificationSettings()) {
      setStatus(areAndroidNotificationSettingsPending() ? 'checking' : 'unsupported');
      return null;
    }
    try {
      const result = await nativeLocalNotificationStatus();
      if (result) setStatus(result.state);
      return result;
    } catch {
      setStatus((current) => current === 'checking' ? 'off' : current);
      return null;
    }
  }, []);

  useEffect(() => {
    const initial = window.setTimeout(() => { void refresh(); }, 0);
    const stopCompatibility = watchNativeCompatibilityReady(() => { void refresh(); });
    const stopForeground = onPageReactivated(() => { void refresh(); });
    return () => {
      window.clearTimeout(initial);
      stopCompatibility?.();
      stopForeground();
    };
  }, [refresh]);

  const enable = async () => {
    setBusy(true);
    try {
      const result = await enableNativeLocalNotifications();
      if (result) setStatus(result.state);
    } catch {
      showToast(t('workbench.inbox.notifications.enableFailed'), 'error');
    } finally {
      setBusy(false);
    }
  };

  const test = async () => {
    setTesting(true);
    try {
      const result = await testNativeLocalNotifications(
        t('workbench.inbox.notifications.testTitle'),
        t('workbench.inbox.notifications.testBody'),
      );
      if (result) {
        setStatus(result.state);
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
      if (result) setStatus(result.state);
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

  if (status === 'on') {
    return (
      <div className="flex min-w-0 flex-wrap items-center gap-2">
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
    <Button type="button" variant="outline-cyan" size="xs" onClick={enable} disabled={busy}>
      {busy ? <Loader2 className="animate-spin" /> : <Bell className="size-3.5" />}
      {t('workbench.inbox.notifications.enable')}
    </Button>
  );
};
