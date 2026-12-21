// Settings › General row for CLI-to-Desktop Runtime take-over
// (ui/design: desktop/takeover/settings-offer, settings-refused, settings-managed).
// Present only inside the local Desktop shell on supported platforms; absent on
// unsupported platforms (unsupported_platform), browsers, remote instances, and older shells.
import React from 'react';
import { Check } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { useInstanceAuthorization } from '../../context/InstanceAuthorizationContext';
import {
  desktopMigrationActions,
  isDesktopShell,
  type DesktopTakeoverStatus,
} from '../../lib/desktopShell';
import {
  DESKTOP_TAKEOVER_STATUS_CHANGED_EVENT,
  isTakeoverUnsupportedPlatform,
  requestDesktopTakeoverDialog,
  settingsRefusalReasonKey,
} from '../../lib/desktopTakeover';
import { Button } from '../ui/button';
import { SettingsPanel } from './SettingsPrimitives';

export const DesktopTakeoverSetting: React.FC = () => {
  const { remote } = useInstanceAuthorization();
  const [status, setStatus] = React.useState<DesktopTakeoverStatus | null>(null);

  React.useEffect(() => {
    if (remote || !isDesktopShell()) return;
    const actions = desktopMigrationActions();
    if (!actions) return;
    let active = true;
    const load = () => {
      void actions.status().then((value) => {
        if (active) setStatus(value);
      }).catch(() => {
        if (active) setStatus(null);
      });
    };
    load();
    window.addEventListener(DESKTOP_TAKEOVER_STATUS_CHANGED_EVENT, load);
    return () => {
      active = false;
      window.removeEventListener(DESKTOP_TAKEOVER_STATUS_CHANGED_EVENT, load);
    };
  }, [remote]);

  if (remote || !isDesktopShell() || !status) return null;
  return <DesktopTakeoverSettingRow status={status} />;
};

/** The row as drawn from one answer of the shell; nothing when that answer offers nothing to show. */
export const DesktopTakeoverSettingRow: React.FC<{ status: DesktopTakeoverStatus }> = ({ status }) => {
  const { t } = useTranslation();

  if (isTakeoverUnsupportedPlatform(status)) return null;

  if (status.managed_by_desktop) {
    return (
      <SettingsPanel
        variant="preference"
        title={t('desktopTakeover.settings.title')}
        description={t('desktopTakeover.settings.managedDescription')}
        actions={(
          <span role="status" className="inline-flex items-center gap-1.5 text-sm font-medium text-mint-ink">
            <Check className="size-4" />
            {t('desktopTakeover.settings.managed')}
          </span>
        )}
      />
    );
  }

  if (!status.eligible) return null;

  const refused = Boolean(status.refusal_code);
  const reason = status.refusal_code ? t(settingsRefusalReasonKey(status.refusal_code)) : null;

  return (
    <SettingsPanel
      variant="preference"
      title={t('desktopTakeover.settings.title')}
      description={(
        <>
          {t('desktopTakeover.settings.description')}
          {refused && reason && (
            <span role="status" className="mt-1 block text-foreground">
              {reason}
            </span>
          )}
        </>
      )}
      actions={(
        <Button variant="outline" disabled={refused || status.in_progress} onClick={requestDesktopTakeoverDialog}>
          {t('desktopTakeover.settings.action')}
        </Button>
      )}
    />
  );
};
