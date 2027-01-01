import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { useBots } from '@/context/BotsContext';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { useNotificationPreferences } from '@/context/NotificationPreferencesContext';
import {
  desktopNotificationsActions,
  isDesktopShell,
  isDesktopShellReconnectingError,
  listenDesktopNotifications,
  type DesktopNotificationAuthorization,
  type DesktopNotificationsActions,
} from '@/lib/desktopShell';
import { Button } from '@/components/ui/button';
import { hasNativeCapability, isAndroidNativeShell } from '@/lib/native';
import { WebPushControl } from '../workbench/WebPushControl';
import { LiveActivitySettingRow } from './LiveActivitySettingRow';
import { SettingsPageShell } from './SettingsPageShell';
import { SettingsPanel, SettingsRow, ToggleSwitch } from './SettingsPrimitives';

/**
 * Settings › Notifications (docs/plans/workbench-refinements.md §1): the account's
 * switches with what each one means, and this device's own push state. The
 * Inbox's notification menu is the compact form of the same switches.
 */
export const SettingsNotificationsPage: React.FC = () => {
  const { t } = useTranslation();
  const { preferences, update } = useNotificationPreferences();
  const { enabled: hasBots } = useBots();
  const { capabilities } = useInstanceAuthorization();
  const off = !preferences.enabled;
  const desktop = isDesktopShell();
  const android = isAndroidNativeShell();
  const nativePush = hasNativeCapability('push');
  const lockScreenProgress = hasNativeCapability('lockScreenProgress');
  const [desktopActions, setDesktopActions] = useState<DesktopNotificationsActions | null>(null);
  const [desktopEnabled, setDesktopEnabled] = useState<boolean | null>(null);
  const [desktopSaving, setDesktopSaving] = useState(false);
  const [desktopSaveFailed, setDesktopSaveFailed] = useState<'failed' | 'reconnecting' | null>(null);
  const [desktopReconnecting, setDesktopReconnecting] = useState(false);
  // What macOS allows, read again whenever the window comes back (from System Settings, say).
  const [desktopAuthorization, setDesktopAuthorization] = useState<DesktopNotificationAuthorization | null>(null);

  useEffect(() => {
    if (!desktop) return;
    const candidate = desktopNotificationsActions();
    let active = true;
    let probeSucceeded = false;
    const stopListening = listenDesktopNotifications((enabled) => {
      if (!active || !probeSucceeded) return;
      setDesktopEnabled(enabled);
      setDesktopSaveFailed(null);
      setDesktopReconnecting(false);
    });
    if (!candidate) {
      return () => {
        active = false;
        stopListening();
      };
    }
    void candidate.get().then((enabled) => {
      if (!active) return;
      probeSucceeded = true;
      setDesktopActions(candidate);
      setDesktopEnabled(enabled);
      setDesktopReconnecting(false);
    }).catch((error: unknown) => {
      if (!active) return;
      setDesktopActions(null);
      setDesktopEnabled(null);
      setDesktopReconnecting(isDesktopShellReconnectingError(error));
    });
    const readAuthorization = () => {
      void candidate.authorization().then(
        (authorization) => { if (active) setDesktopAuthorization(authorization); },
        () => { if (active) setDesktopAuthorization(null); },
      );
    };
    readAuthorization();
    window.addEventListener('focus', readAuthorization);
    return () => {
      active = false;
      stopListening();
      window.removeEventListener('focus', readAuthorization);
    };
  }, [desktop]);
  const desktopDenied = desktopAuthorization === 'denied' && desktopActions !== null;
  // Answering from a notification exists only where the system reports a permission (macOS).
  const desktopAnswers = desktopAuthorization !== null && desktopAuthorization !== 'unavailable';

  const desktopSwitchReady = desktopActions !== null && desktopEnabled !== null;
  const saveDesktopNotifications = async () => {
    if (!desktopActions || desktopEnabled === null || desktopSaving) return;
    setDesktopSaving(true);
    setDesktopSaveFailed(null);
    try {
      const saved = await desktopActions.set(!desktopEnabled);
      setDesktopEnabled(saved);
    } catch (error: unknown) {
      setDesktopSaveFailed(isDesktopShellReconnectingError(error) ? 'reconnecting' : 'failed');
    } finally {
      setDesktopSaving(false);
    }
  };

  return (
    <SettingsPageShell
      title={t('settings.sections.notifications')}
      subtitle={t('settings.notifications.subtitle')}
      activeTab="notifications"
    >
      <SettingsPanel>
        <SettingsRow
          title={t('workbench.notifications.title')}
          description={t('settings.notifications.masterHint')}
          control={(
            <ToggleSwitch
              enabled={preferences.enabled}
              onClick={() => void update({ enabled: !preferences.enabled })}
              label={t('workbench.notifications.title')}
            />
          )}
        />
        {hasBots && (
          <>
            <SettingsRow
              title={t('workbench.notifications.bots')}
              description={t('settings.notifications.botsHint')}
              control={(
                <ToggleSwitch
                  enabled={preferences.bots}
                  disabled={off}
                  onClick={() => void update({ bots: !preferences.bots })}
                  label={t('workbench.notifications.bots')}
                />
              )}
            />
            <SettingsRow
              title={t('workbench.notifications.sessions')}
              description={t('settings.notifications.sessionsHint')}
              control={(
                <ToggleSwitch
                  enabled={preferences.sessions}
                  disabled={off}
                  onClick={() => void update({ sessions: !preferences.sessions })}
                  label={t('workbench.notifications.sessions')}
                />
              )}
            />
          </>
        )}
      </SettingsPanel>

      {(capabilities.can_read_instance || desktop || lockScreenProgress) && (
        <SettingsPanel title={t('settings.notifications.deviceTitle')}>
          {capabilities.can_read_instance && !desktop && (
            <SettingsRow
              title={t(
                android
                  ? 'settings.notifications.androidPushTitle'
                  : nativePush
                    ? 'settings.notifications.nativePushTitle'
                    : 'settings.notifications.pushTitle',
              )}
              description={t(
                android
                  ? 'settings.notifications.androidPushHint'
                  : nativePush
                    ? 'settings.notifications.nativePushHint'
                    : 'settings.notifications.pushHint',
              )}
              control={<WebPushControl />}
            />
          )}
          {desktop && desktopDenied && (
            <SettingsRow
              title={t('settings.notifications.desktopTitle')}
              tone="warning"
              description={t('settings.notifications.desktopDenied')}
              control={(
                <Button variant="outline" size="sm" onClick={() => void desktopActions?.openSystemSettings().catch(() => {})}>
                  {t('settings.notifications.openSystemSettings')}
                </Button>
              )}
            />
          )}
          {desktop && !desktopDenied && (
            <SettingsRow
              title={t('settings.notifications.desktopTitle')}
              description={
                desktopSwitchReady && desktopSaveFailed === 'reconnecting'
                  ? t('common.desktopShellReconnecting')
                  : desktopSwitchReady && desktopSaveFailed === 'failed'
                    ? t('settings.notifications.desktopSaveFailed')
                    : desktopSwitchReady
                      ? t(desktopAnswers ? 'settings.notifications.desktopHintAnswers' : 'settings.notifications.desktopHint')
                      : desktopReconnecting
                        ? t('common.desktopShellReconnecting')
                        : t('settings.notifications.desktopHintMenuBar')
              }
              control={desktopSwitchReady ? (
                <ToggleSwitch
                  enabled={desktopEnabled === true}
                  disabled={desktopSaving}
                  onClick={() => void saveDesktopNotifications()}
                  label={t('settings.notifications.desktopTitle')}
                />
              ) : undefined}
            />
          )}
          {lockScreenProgress && <LiveActivitySettingRow />}
        </SettingsPanel>
      )}
    </SettingsPageShell>
  );
};
