import { useCallback, useEffect, useRef, useState } from 'react';
import { Monitor } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import type { TranslationKey } from '@/i18n/types';
import { apiFetch } from '@/lib/apiFetch';
import { SettingsPanel, ToggleSwitch } from './SettingsPrimitives';

const DESKTOP_CONTROL_SETTING = '/api/settings/computer-use/full-desktop';

type DesktopControlSetting = {
  supported: boolean;
  available: boolean;
  enabled: boolean | null;
  reason: string | null;
};

const DESKTOP_CONTROL_AVAILABILITY_KEYS: Record<string, TranslationKey> = {
  owner_only: 'settings.computerUse.desktopControl.ownerOnly',
  desktop_runtime_unavailable: 'settings.computerUse.desktopControl.availability.desktopRuntimeUnavailable',
  desktop_profile_unavailable: 'settings.computerUse.desktopControl.availability.desktopProfileUnavailable',
  controller_unavailable: 'settings.computerUse.desktopControl.availability.controllerUnavailable',
  computer_use_off: 'settings.computerUse.desktopControl.availability.computerUseOff',
  computer_use_state_unverified: 'settings.computerUse.desktopControl.availability.computerUseStateUnverified',
  shell_not_running: 'settings.computerUse.desktopControl.availability.desktopRuntimeUnavailable',
  daemon_unreachable: 'settings.computerUse.desktopControl.availability.desktopRuntimeUnavailable',
  accessibility: 'settings.computerUse.desktopControl.availability.accessibility',
  screen_recording: 'settings.computerUse.desktopControl.availability.screenRecording',
  permission_required: 'settings.computerUse.desktopControl.availability.permissionRequired',
};

function desktopControlAvailabilityKey(reason: unknown): TranslationKey | null {
  return typeof reason === 'string'
    ? DESKTOP_CONTROL_AVAILABILITY_KEYS[reason]
      ?? 'settings.computerUse.desktopControl.availability.unavailable'
    : null;
}

function desktopControlAccessReason(
  status: number,
  payload: { error?: unknown; code?: unknown } | null,
): 'owner_only' | null {
  if (status !== 403) return null;
  if (payload?.error === 'instance_access_forbidden' || payload?.code === 'not_owner') {
    return 'owner_only';
  }
  return null;
}

function parseDesktopControlSetting(payload: unknown): DesktopControlSetting {
  const value = payload as Partial<DesktopControlSetting> | null;
  return {
    supported: value?.supported === true,
    available: value?.available === true,
    enabled: typeof value?.enabled === 'boolean' ? value.enabled : null,
    reason: typeof value?.reason === 'string' ? value.reason : null,
  };
}

export function DesktopControlSettingRow({ refreshKey }: { refreshKey?: string } = {}) {
  const { t } = useTranslation();
  const [setting, setSetting] = useState<DesktopControlSetting | null>(null);
  const [saving, setSaving] = useState(false);
  const [errorKey, setErrorKey] = useState<TranslationKey | null>(null);
  const [loadFailed, setLoadFailed] = useState(false);
  const savingRef = useRef(false);
  const mountedRef = useRef(true);
  const requestSeqRef = useRef(0);
  const readControllerRef = useRef<AbortController | null>(null);
  const pendingRefreshRef = useRef(false);

  const loadSetting = useCallback(() => {
    if (savingRef.current) {
      pendingRefreshRef.current = true;
      return;
    }
    readControllerRef.current?.abort();
    const controller = new AbortController();
    readControllerRef.current = controller;
    const seq = ++requestSeqRef.current;
    void (async () => {
      try {
        const response = await apiFetch(DESKTOP_CONTROL_SETTING, { signal: controller.signal, cache: 'no-store' });
        if (!response.ok) {
          let payload: { error?: unknown; code?: unknown; reason?: unknown } | null = null;
          try {
            payload = await response.json();
          } catch {
            // Keep the generic load failure for responses without a JSON body.
          }
          const reason = desktopControlAccessReason(response.status, payload);
          if (reason && mountedRef.current && !controller.signal.aborted && requestSeqRef.current === seq) {
            setSetting({
              supported: true,
              available: false,
              enabled: null,
              reason,
            });
            setLoadFailed(false);
            setErrorKey(null);
            return;
          }
          throw new Error('Desktop control settings could not be loaded');
        }
        const next = parseDesktopControlSetting(await response.json());
        if (mountedRef.current && !controller.signal.aborted && requestSeqRef.current === seq) {
          setSetting(next);
          setLoadFailed(false);
          setErrorKey(null);
        }
      } catch {
        if (mountedRef.current && !controller.signal.aborted && requestSeqRef.current === seq) {
          setLoadFailed(true);
        }
      }
    })();
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      readControllerRef.current?.abort();
    };
  }, []);

  useEffect(() => {
    loadSetting();
  }, [loadSetting, refreshKey]);

  async function save(nextEnabled: boolean): Promise<void> {
    if (!setting || savingRef.current) return;
    readControllerRef.current?.abort();
    readControllerRef.current = null;
    pendingRefreshRef.current = false;
    const seq = ++requestSeqRef.current;
    savingRef.current = true;
    setSaving(true);
    setErrorKey(null);
    try {
      const response = await apiFetch(DESKTOP_CONTROL_SETTING, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled: nextEnabled }),
      });
      if (!response.ok) {
        let payload: { error?: unknown; code?: unknown; reason?: unknown } | null = null;
        try {
          payload = await response.json();
        } catch {
          // Use the generic save error for responses without a JSON body.
        }
        if (!mountedRef.current || requestSeqRef.current !== seq) return;
        const code = typeof payload?.code === 'string' ? payload.code : null;
        const accessReason = desktopControlAccessReason(response.status, payload);
        const reason = typeof payload?.reason === 'string' ? payload.reason : null;
        let messageKey = desktopControlAvailabilityKey(reason)
          ?? 'settings.computerUse.desktopControl.saveFailed';
        if (
          response.status === 409
          && code === 'desktop_control_unavailable'
          && reason !== null
        ) {
          setSetting((current) => current
            ? { ...current, available: false, reason }
            : current);
        } else if (accessReason) {
          setSetting((current) => current
            ? { ...current, available: false, enabled: null, reason: accessReason }
            : current);
          messageKey = DESKTOP_CONTROL_AVAILABILITY_KEYS[accessReason];
        } else if (response.status === 400 && code === 'invalid_payload') {
          messageKey = 'settings.computerUse.desktopControl.invalidPayload';
        } else if (response.status === 409 && code === 'desktop_control_save_failed') {
          messageKey = 'settings.computerUse.desktopControl.saveFailed';
        }
        setErrorKey(messageKey);
        return;
      }
      const next = parseDesktopControlSetting(await response.json());
      if (mountedRef.current && requestSeqRef.current === seq) {
        setSetting(next);
        setLoadFailed(false);
      }
    } catch {
      if (mountedRef.current && requestSeqRef.current === seq) {
        setErrorKey('settings.computerUse.desktopControl.saveFailed');
      }
    } finally {
      savingRef.current = false;
      if (mountedRef.current) {
        setSaving(false);
        if (pendingRefreshRef.current) {
          pendingRefreshRef.current = false;
          loadSetting();
        }
      }
    }
  }

  if (setting && !setting.supported) return null;
  if (!setting && !loadFailed) return null;
  const enabled = setting?.enabled === true;
  const availabilityKey = desktopControlAvailabilityKey(setting?.reason)
    ?? (setting?.enabled === null
      ? 'settings.computerUse.desktopControl.availability.computerUseStateUnverified'
      : null);
  const unavailable = !setting || !setting.available;
  const needsAvailabilityMessage = unavailable || setting?.enabled === null;
  const toggleDisabled = saving || !setting || setting.enabled === null || (unavailable && !enabled);
  return (
    <SettingsPanel variant="preference">
      <div
        data-testid="computer-use-full-desktop"
        className="flex min-h-16 items-center gap-3"
      >
        <span className="grid size-9 shrink-0 place-items-center rounded-lg border border-edge bg-field">
          <Monitor className="size-4 text-mint-ink" />
        </span>
        <span className="flex min-w-0 flex-1 flex-col gap-1">
          <span className="text-[14px] font-semibold text-foreground">{t('settings.computerUse.desktopControl.title')}</span>
          <span className="text-[12px] leading-relaxed text-muted">{t('settings.computerUse.desktopControl.description')}</span>
          {availabilityKey && needsAvailabilityMessage && availabilityKey !== errorKey && (
            <span role="status" className="text-[12px] leading-relaxed text-muted">{t(availabilityKey)}</span>
          )}
          {loadFailed && <span role="alert" className="text-[12px] text-destructive">{t('settings.computerUse.desktopControl.loadFailed')}</span>}
          {errorKey && <span role="alert" className="text-[12px] text-destructive">{t(errorKey)}</span>}
        </span>
        <ToggleSwitch
          enabled={enabled}
          disabled={toggleDisabled}
          label={t('settings.computerUse.desktopControl.title')}
          onClick={() => { void save(!enabled); }}
        />
      </div>
    </SettingsPanel>
  );
}
