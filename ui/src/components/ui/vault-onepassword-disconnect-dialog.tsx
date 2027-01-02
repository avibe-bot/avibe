// Shipped 1Password disconnect confirmation dialog (ui/design: vault/onepassword/disconnect).
// Disconnecting removes the whole token and all of its vault groups from Avibe; nothing in 1Password is touched.
import { useCallback, useState } from 'react';
import { AlertTriangle, ExternalLink } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { useApi } from '@/context/ApiContext';
import {
  OP_SERVICE_ACCOUNT_DIRECTORY_URL,
  formatVaultList,
  onePasswordErrorMessage,
} from '@/lib/vaultOnePassword';

import { ConfirmDialog } from './confirm-dialog';
import { InfoHint } from './info-hint';

export type VaultOnePasswordDisconnectViewProps = {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** Disambiguated vault labels belonging to this token (every group that will leave the list). */
  vaults: string[];
  error?: string | null;
  onConfirm: () => void | Promise<void>;
};

/** Pure props-only view shared by the shipped dialog and `ui/design: vault/onepassword/disconnect`. */
export function VaultOnePasswordDisconnectView({
  open,
  onOpenChange,
  vaults,
  error = null,
  onConfirm,
}: VaultOnePasswordDisconnectViewProps) {
  const { t, i18n } = useTranslation();
  const lang = i18n.resolvedLanguage || i18n.language || 'en';
  const descriptionText =
    vaults.length <= 1
      ? t('vaults.onepassword.disconnectDescriptionSingle', { vault: vaults[0] ?? '' })
      : t('vaults.onepassword.disconnectDescriptionMulti', {
          vaults: formatVaultList(vaults, lang),
          count: vaults.length,
        });

  return (
    <ConfirmDialog
      open={open}
      onOpenChange={onOpenChange}
      onConfirm={onConfirm}
      destructive
      title={t('vaults.onepassword.disconnectTitle')}
      description={
        <span className="inline-flex items-start gap-1.5">
          <span>{descriptionText}</span>
          <InfoHint
            className="mt-0.5"
            label={t('vaults.onepassword.disconnectHintLabel')}
            content={t('vaults.onepassword.disconnectHint')}
          />
        </span>
      }
      confirmLabel={t('vaults.onepassword.disconnectConfirm')}
    >
      <p className="flex flex-wrap items-center gap-x-2 gap-y-1 text-sm leading-relaxed text-foreground">
        <span>{t('vaults.onepassword.disconnectReminder')}</span>
        <a
          href={OP_SERVICE_ACCOUNT_DIRECTORY_URL}
          target="_blank"
          rel="noopener noreferrer"
          className="inline-flex items-center gap-1 text-xs font-medium text-accent-ink underline-offset-2 hover:underline"
        >
          {t('vaults.onepassword.openPage')}
          <ExternalLink className="size-3" />
        </a>
      </p>
      {error ? (
        <div
          role="alert"
          className="flex items-start gap-2 rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive-ink"
        >
          <AlertTriangle className="mt-0.5 size-3.5 shrink-0" />
          <span>{error}</span>
        </div>
      ) : null}
    </ConfirmDialog>
  );
}

/** Stateful container wired to DELETE /api/vault/sources/{source_id}. */
export function VaultOnePasswordDisconnectDialog({
  open,
  onOpenChange,
  sourceId,
  vaults,
  onDisconnected,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  sourceId: string;
  vaults: string[];
  onDisconnected: () => void;
}) {
  const { t } = useTranslation();
  const api = useApi();
  const [error, setError] = useState<string | null>(null);

  const handleConfirm = useCallback(async () => {
    setError(null);
    try {
      const res = await api.disconnectVaultSource(sourceId);
      if (!res?.ok) {
        setError(onePasswordErrorMessage(t, res));
        return;
      }
      onOpenChange(false);
      onDisconnected();
    } catch (err: unknown) {
      const payload =
        typeof err === 'object' && err !== null && 'payload' in err && typeof err.payload === 'object' && err.payload !== null
          ? (err.payload as { code?: string; message?: string })
          : {
              code: typeof err === 'object' && err !== null && 'code' in err && typeof err.code === 'string' ? err.code : undefined,
              message: err instanceof Error ? err.message : undefined,
            };
      setError(onePasswordErrorMessage(t, payload));
    }
  }, [api, onDisconnected, onOpenChange, sourceId, t]);

  return (
    <VaultOnePasswordDisconnectView
      open={open}
      onOpenChange={(next) => {
        if (!next) setError(null);
        onOpenChange(next);
      }}
      vaults={vaults}
      error={error}
      onConfirm={handleConfirm}
    />
  );
}
