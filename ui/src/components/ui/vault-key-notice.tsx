// Top-of-page Protected Vault passkey notice (ui/design: vault/two-passkeys/notice-one,
// vault/two-passkeys/notice-stopped, vault/two-passkeys/notice-drifted).
// Opaque `bg-surface` sits beneath the gold tint so the page background never bleeds through.
import { memo, useCallback, useEffect, useRef, useState } from 'react';
import { KeyRound, TriangleAlert, X } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { useApi, type VaultPasskeyKeySummary, type VaultPasskeyStatus } from '@/context/ApiContext';
import { cn } from '@/lib/utils';
import {
  deriveVaultKeyNoticeState,
  formatVaultPasskeyInText,
  formatVaultPasskeyQuoted,
  setCachedProtectedPasskeyKeys,
  subscribeVaultPasskeyStatusChanged,
  type VaultKeyNoticeState,
} from '@/lib/vaultPasskeys';
import { Button } from './button';

export function VaultKeyNotice({
  state,
  busy = false,
  onAction,
  onDismiss,
}: {
  state: VaultKeyNoticeState;
  busy?: boolean;
  onAction: () => void;
  onDismiss?: () => void;
}) {
  const { t, i18n } = useTranslation();
  const language = i18n?.language ?? 'en';
  const closable = state.kind === 'one';
  const tone = closable ? 'plain' : 'gold';

  let text: string;
  let actionLabel: string;
  if (state.kind === 'one') {
    text = t('vaults.settings.passkey.notice.oneText');
    actionLabel = t('vaults.settings.passkey.notice.oneAction');
  } else {
    const failed = formatVaultPasskeyQuoted(state.failed, t, language, state.other);
    const other = formatVaultPasskeyInText(state.other, t, language, state.failed);
    if (state.kind === 'stopped') {
      text = t('vaults.settings.passkey.notice.stoppedText', { failed, other });
      actionLabel = t('vaults.settings.passkey.notice.stoppedAction');
    } else {
      text = t('vaults.settings.passkey.notice.driftedText', { failed, other });
      actionLabel = t('vaults.settings.passkey.notice.driftedAction');
    }
  }

  const Icon = tone === 'gold' ? TriangleAlert : KeyRound;

  return (
    <div className={cn('rounded-xl bg-surface', closable && 'shadow-elevation-0')}>
      <div
        role={tone === 'gold' ? 'alert' : 'note'}
        className={cn(
          'flex items-start gap-2.5 rounded-xl border px-4 py-3 text-sm sm:items-center',
          tone === 'gold' ? 'border-gold/40 bg-gold/10' : 'border-edge',
        )}
      >
        <Icon
          className={cn('mt-0.5 size-4 shrink-0 sm:mt-0', tone === 'gold' ? 'text-gold-ink' : 'text-muted')}
          aria-hidden
        />
        <div className="flex min-w-0 flex-1 flex-col items-start gap-2.5 sm:flex-row sm:items-center sm:gap-4">
          <span className="min-w-0 leading-relaxed text-foreground sm:flex-1">{text}</span>
          <Button
            type="button"
            variant="outline"
            size="xs"
            className={cn('shrink-0 max-md:h-10 max-md:px-4', tone === 'gold' && 'border-gold/40 bg-surface')}
            disabled={busy}
            onClick={onAction}
          >
            {actionLabel}
          </Button>
        </div>
        {closable && onDismiss ? (
          <Button
            type="button"
            variant="ghost"
            size="icon"
            className="-my-1 -mr-2 shrink-0 text-muted max-md:-mt-2"
            aria-label={t('common.close')}
            disabled={busy}
            onClick={onDismiss}
          >
            <X className="size-4" />
          </Button>
        ) : null}
      </div>
    </div>
  );
}

/**
 * Self-contained Owner-only banner mounted under VaultsPage's header so settings reads and
 * permanent dismissal never trigger parent SecretRow re-renders.
 */
export const VaultKeyNoticeBanner = memo(function VaultKeyNoticeBanner({
  enabled,
  externalStatus,
  actionBusy = false,
  onAddSecond,
  onReplaceKey,
  onOpenSettings,
}: {
  enabled: boolean;
  externalStatus: VaultPasskeyStatus | null | undefined;
  actionBusy?: boolean;
  onAddSecond: (firstKey: VaultPasskeyKeySummary | null) => void;
  onReplaceKey: (targetKey: VaultPasskeyKeySummary, otherKey: VaultPasskeyKeySummary) => void;
  onOpenSettings: () => void;
}) {
  const api = useApi();
  const [loadedStatus, setLoadedStatus] = useState<VaultPasskeyStatus | null>(null);
  const [dismissedLocally, setDismissedLocally] = useState(false);
  const [dismissing, setDismissing] = useState(false);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    if (!enabled || !api || typeof api.getVaultSettings !== 'function') return;
    let alive = true;
    const fetchStatus = () => {
      void Promise.resolve()
        .then(() => api.getVaultSettings())
        .then((res) => {
          if (!alive) return;
          if (res?.ok && res.passkey) {
            setLoadedStatus(res.passkey);
            setCachedProtectedPasskeyKeys(res.passkey.keys);
            if (res.passkey.single_key_notice_dismissed) setDismissedLocally(true);
          }
        })
        .catch(() => {
          // Silent: notice is non-blocking; errors stay in VaultSettingsDialog when opened.
        });
    };
    fetchStatus();
    const unsubscribe = subscribeVaultPasskeyStatusChanged(fetchStatus);
    return () => {
      alive = false;
      unsubscribe();
    };
  }, [api, enabled]);

  const effectiveStatus = externalStatus !== undefined ? externalStatus : loadedStatus;
  const effectiveWithDismiss =
    effectiveStatus && dismissedLocally
      ? { ...effectiveStatus, single_key_notice_dismissed: true }
      : effectiveStatus;

  const state = enabled ? deriveVaultKeyNoticeState(effectiveWithDismiss) : null;

  const handleDismiss = useCallback(async () => {
    if (dismissing || !api || typeof api.saveVaultSettings !== 'function') return;
    setDismissing(true);
    setDismissedLocally(true);
    try {
      const res = await api.saveVaultSettings({ single_key_notice_dismissed: true });
      if (!mountedRef.current) return;
      if (res?.ok) {
        if (res.passkey) setLoadedStatus(res.passkey);
      } else {
        setDismissedLocally(false);
      }
    } catch {
      if (mountedRef.current) setDismissedLocally(false);
    } finally {
      if (mountedRef.current) setDismissing(false);
    }
  }, [api, dismissing]);

  if (!state) return null;

  const handleAction = () => {
    if (state.kind === 'one') {
      const keys = effectiveWithDismiss?.keys ?? [];
      onAddSecond(keys[0] ?? null);
    } else if (state.kind === 'stopped') {
      onReplaceKey(state.failed, state.other);
    } else {
      onOpenSettings();
    }
  };

  return (
    <VaultKeyNotice
      state={state}
      busy={dismissing || actionBusy}
      onAction={handleAction}
      onDismiss={state.kind === 'one' ? () => void handleDismiss() : undefined}
    />
  );
});
