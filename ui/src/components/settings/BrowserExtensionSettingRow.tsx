import { useEffect, useId, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { Switch } from '@/components/ui/switch';
import { apiFetch } from '@/lib/apiFetch';
import { SettingsRow } from './SettingsPrimitives';

const route = '/api/settings/browser-extension';

async function readEnabled(response: Response): Promise<boolean> {
  if (!response.ok) throw new Error('Browser extension setting request failed');
  const payload: { enabled?: unknown } = await response.json();
  if (typeof payload.enabled !== 'boolean') throw new Error('Invalid browser extension setting');
  return payload.enabled;
}

export function BrowserExtensionSettingRow() {
  const { t } = useTranslation();
  const description = useId();
  const [enabled, setEnabled] = useState<boolean | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<'load' | 'save' | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    void apiFetch(route, { signal: controller.signal }).then(readEnabled).then((value) => {
      if (!controller.signal.aborted) setEnabled(value);
    }).catch(() => {
      if (!controller.signal.aborted) setError('load');
    });
    return () => controller.abort();
  }, []);

  async function save(value: boolean) {
    setSaving(true);
    setError(null);
    try {
      setEnabled(await readEnabled(await apiFetch(route, {
        method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ enabled: value }),
      })));
    } catch {
      setError('save');
    } finally {
      setSaving(false);
    }
  }

  return (
    <SettingsRow
      title={t('settings.browserExtensionTitle')}
      description={(
        <>
          <span id={description}>{t('settings.browserExtensionHint')} {t('settings.browserExtensionRestart')}</span>
          {error && <span className="block" role="alert">{t(error === 'load' ? 'settings.browserExtensionLoadFailed' : 'common.saveFailed')}</span>}
        </>
      )}
      control={(
        <Switch size="md" label={t('settings.browserExtensionTitle')} aria-describedby={description}
          checked={enabled === true} disabled={enabled === null || saving} onCheckedChange={(value) => void save(value)} />
      )}
    />
  );
}
