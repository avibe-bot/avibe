import { useEffect, useId, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { Button } from '@/components/ui/button';
import { Switch } from '@/components/ui/switch';
import { apiFetch } from '@/lib/apiFetch';
import { SettingsRow } from './SettingsPrimitives';

const route = '/api/settings/browser-extension';
const activationText = {
  applied: 'settings.browserExtensionApplied',
  restart_required: 'settings.browserExtensionRestart',
  unknown: 'settings.browserExtensionStatusUnknown',
} as const;

type BrowserExtensionSetting = {
  enabled: boolean;
  activation: keyof typeof activationText;
  canEnable: boolean;
  closed: boolean;
};

async function readSetting(response: Response): Promise<BrowserExtensionSetting> {
  if (!response.ok) throw new Error('Browser extension setting request failed');
  const payload: { enabled?: unknown; activation?: unknown; can_enable?: unknown; closure?: unknown } = await response.json();
  if (typeof payload.enabled !== 'boolean') throw new Error('Invalid browser extension setting');
  const activation = payload.activation === 'applied' || payload.activation === 'restart_required'
    ? payload.activation : 'unknown';
  return { enabled: payload.enabled, activation, closed: payload.closure === 'closed', canEnable: payload.can_enable === true };
}

async function needsConfigRepair(response: Response): Promise<boolean> {
  if (response.status !== 409) return false;
  const payload: { code?: unknown } | null = await response.json().catch(() => null);
  return payload?.code === 'browser_channel_config_recovery_required';
}

export function BrowserExtensionSettingRow() {
  const { t } = useTranslation();
  const description = useId();
  const [setting, setSetting] = useState<BrowserExtensionSetting | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<'load' | 'save' | null>(null);
  const [repair, setRepair] = useState<'read' | 'write' | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    void apiFetch(route, { signal: controller.signal }).then(async (response) => {
      if (await needsConfigRepair(response)) {
        if (!controller.signal.aborted) setRepair('read');
      } else {
        const value = await readSetting(response);
        if (!controller.signal.aborted) setSetting(value);
      }
    }).catch(() => {
      if (!controller.signal.aborted) setError('load');
    });
    return () => controller.abort();
  }, []);

  async function save(value: boolean) {
    setSaving(true);
    setError(null);
    try {
      const response = await apiFetch(route, {
        method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ enabled: value }),
      });
      if (!response.ok) {
        const payload: { code?: unknown } | null = response.status === 409 ? await response.json().catch(() => null) : null;
        if (payload?.code === 'browser_channel_release_not_ready') {
          setSetting((prior) => prior && { ...prior, canEnable: false });
          setError('save');
        } else if (payload?.code === 'browser_channel_config_recovery_required') {
          setSetting(null);
          setRepair(value ? 'write' : 'read');
          if (!value) setError('save');
        } else {
          setError('save');
        }
        return;
      }
      setSetting(await readSetting(response));
      setRepair(null);
    } catch {
      setError('save');
    } finally {
      setSaving(false);
    }
  }

  if (!repair && !error && setting && !setting.enabled && !setting.canEnable && !setting.closed) return null;
  if (!setting && !repair && !error) return null;
  const status = setting?.closed ? 'settings.browserExtensionClosed'
    : setting ? activationText[setting.activation] : null;

  return (
    <SettingsRow
      title={t('settings.browserExtensionTitle')}
      description={(
        <span id={description}>
          {t('settings.browserExtensionHint')}
          {status && <span className="mt-1 block" role="status">{t(status)}</span>}
          {repair && <span className="mt-1 block" role="alert">{t(repair === 'read'
            ? 'settings.browserExtensionReadConfigFailed' : 'settings.browserExtensionRepairConfig')}</span>}
          {error && <span className="mt-1 block" role="alert">{t(error === 'load' ? 'settings.browserExtensionLoadFailed'
            : 'common.saveFailed')}</span>}
        </span>
      )}
      control={repair ? (
        <Button type="button" variant="secondary" size="sm" aria-describedby={description} disabled={saving} onClick={() => void save(false)}>
          {t(saving ? 'common.saving' : 'settings.browserExtensionSaveOff')}
        </Button>
      ) : setting && (setting.enabled || setting.canEnable) && (
        <Switch size="md" label={t('settings.browserExtensionTitle')} aria-describedby={description}
          checked={setting.enabled} disabled={saving} onCheckedChange={(value) => void save(value)} />
      )}
    />
  );
}
