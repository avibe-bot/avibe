import { useEffect, useId, useRef, useState } from 'react';
import { Trans, useTranslation } from 'react-i18next';

import { Switch } from '@/components/ui/switch';
import { apiFetch } from '@/lib/apiFetch';
import { SettingsRow } from './SettingsPrimitives';

const route = '/api/settings/browser-extension';
const storeUrl = 'https://chromewebstore.google.com/detail/badbncpidahpfhacoplbflhiagoknoem';
const readRetryDelays = [1_000, 2_000, 4_000];
const activationText = {
  applied: 'settings.browserExtensionApplied',
  restart_required: 'settings.browserExtensionRestart',
  unknown: 'settings.browserExtensionStatusUnknown',
} as const;
const blockedText = {
  config: 'settings.browserExtensionReadConfigFailed',
  pairing_changed: 'settings.browserExtensionPairingChanged',
  publication_pairing_required: 'settings.browserExtensionPublicationPairingRequired',
  publication_pairing_verifying: 'settings.browserExtensionPublicationPairingVerifying',
  paused: 'settings.browserExtensionPaused',
  unpaired: 'settings.browserExtensionUnpaired',
} as const;
const errorText = {
  unavailable: 'settings.browserExtensionSettingUnavailable',
  changed: 'settings.browserExtensionDecisionChanged',
  config: 'settings.browserExtensionRepairConfig',
  pairing: 'settings.browserExtensionPairingUnavailable',
  save: 'common.saveFailed',
} as const;

type BrowserExtensionSetting = {
  enabled: boolean;
  activation: keyof typeof activationText;
  canEnable: boolean;
  closed: boolean;
  decisionId?: string;
  blocked?: keyof typeof blockedText;
};

async function readSetting(response: Response): Promise<BrowserExtensionSetting> {
  if (!response.ok) throw new Error('Browser extension setting request failed');
  const payload = await response.json() as {
    enabled?: unknown; activation?: unknown; can_enable?: unknown; closure?: unknown; decision_id?: unknown; blocked?: unknown;
  };
  if (typeof payload.enabled !== 'boolean') throw new Error('Invalid browser extension setting');
  const activation = payload.activation === 'applied' || payload.activation === 'restart_required'
    ? payload.activation : 'unknown';
  const blocked = typeof payload.blocked === 'string' && Object.prototype.hasOwnProperty.call(blockedText, payload.blocked)
    ? payload.blocked as keyof typeof blockedText : undefined;
  return {
    enabled: payload.enabled, activation, closed: payload.closure === 'closed', canEnable: payload.can_enable === true,
    decisionId: typeof payload.decision_id === 'string' ? payload.decision_id : undefined, blocked,
  };
}

export function BrowserExtensionSettingRow({ runtimeRevision, onAvailability }: {
  runtimeRevision: string;
  onAvailability?: (available: boolean) => void;
}) {
  const { t } = useTranslation();
  const description = useId();
  const [setting, setSetting] = useState<BrowserExtensionSetting | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<keyof typeof errorText | null>(null);
  const readRevision = useRef<string | undefined>(undefined);
  const hidden = setting !== null && !setting.enabled && !setting.canEnable && !setting.closed && !setting.blocked && !error;

  useEffect(() => {
    if (saving || hidden || readRevision.current === runtimeRevision) return;
    const controller = new AbortController();
    const revalidating = readRevision.current !== undefined;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let attempt = 0;
    async function load() {
      let retry = true;
      try {
        const response = await apiFetch(route, { cache: 'no-store', signal: controller.signal });
        retry = response.ok || response.status >= 500;
        const value = await readSetting(response);
        if (controller.signal.aborted) return;
        readRevision.current = runtimeRevision;
        setSetting(value);
        setError((current) => current === 'unavailable' ? null : current);
        retry = value.enabled && (
          value.blocked === 'publication_pairing_verifying'
          || (!value.blocked && (value.activation === 'unknown' || (revalidating && value.activation === 'restart_required')))
        );
      } catch {
        if (controller.signal.aborted) return;
        setError('unavailable');
      }
      if (retry && attempt < readRetryDelays.length) {
        timer = setTimeout(() => void load(), readRetryDelays[attempt++]);
      } else {
        readRevision.current = runtimeRevision;
      }
    }
    void load();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [hidden, runtimeRevision, saving]);

  useEffect(() => {
    onAvailability?.(setting?.enabled === true && !setting.blocked);
  }, [onAvailability, setting]);

  async function save(enabled: boolean) {
    setSaving(true);
    setError(null);
    try {
      const response = await apiFetch(route, {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled, ...(!enabled ? { decision_id: setting?.decisionId } : {}) }),
      });
      if (!response.ok) {
        const payload: { code?: unknown } | null = await response.json().catch(() => null);
        if (payload?.code === 'browser_channel_release_not_ready') {
          setSetting((prior) => prior && { ...prior, canEnable: false });
          setError('save');
        } else if (payload?.code === 'browser_channel_decision_changed') {
          setError('changed');
        } else if (payload?.code === 'browser_channel_config_recovery_required') {
          setError('config');
        } else if (payload?.code === 'browser_channel_pairing_unavailable') {
          setError('pairing');
        } else {
          setError(response.status === 503 ? 'unavailable' : 'save');
        }
        return;
      }
      const value = await readSetting(response);
      readRevision.current = runtimeRevision;
      setSetting(value);
    } catch {
      setError('unavailable');
    } finally {
      setSaving(false);
    }
  }

  // No known saved choice is shown while the database is unavailable.
  if (!setting || hidden) return null;
  const status = setting.closed ? 'settings.browserExtensionClosed'
    : setting.blocked ? blockedText[setting.blocked]
    : setting.enabled && !error ? activationText[setting.activation] : null;

  return (
    <SettingsRow
      title={t('settings.browserExtensionTitle')}
      description={(
        <span id={description}>
          <Trans
            i18nKey="settings.browserExtensionHint"
            components={{ store: <a href={storeUrl} target="_blank" rel="noopener noreferrer" className="underline underline-offset-2" /> }}
          />
          {status && <span className="mt-1 block" role="status">{t(status)}</span>}
          {error && <span className="mt-1 block" role="alert">{t(errorText[error])}</span>}
        </span>
      )}
      control={(setting.enabled || setting.canEnable) && (
        <Switch size="md" label={t('settings.browserExtensionTitle')} aria-describedby={description}
          checked={setting.enabled} disabled={saving || error === 'changed'} onCheckedChange={(value) => void save(value)} />
      )}
    />
  );
}
