import clsx from 'clsx';
import { KeyRound, Loader2, ShieldCheck } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import type { VaultPasskeyStatus } from '@/context/ApiContext';
import { Button } from './button';
import { DialogTitle } from './dialog';

export function VaultPasskeyDialogHead({
  icon: Icon = ShieldCheck,
  title,
  subtitle,
}: {
  icon?: typeof ShieldCheck;
  title: string;
  subtitle?: string;
}) {
  return (
    <div className="flex flex-col gap-3 px-6 pb-4 pt-6 max-md:px-5 max-md:pt-4">
      <div className="flex items-start gap-3 pr-6">
        <span className="flex size-10 shrink-0 items-center justify-center rounded-xl bg-mint-soft text-mint-ink shadow-decor-sm-mint">
          <Icon className="size-5" />
        </span>
        <div className="flex flex-col gap-0.5">
          <span className="text-passkey-title font-semibold text-foreground">{title}</span>
          {subtitle && <span className="text-xs text-muted">{subtitle}</span>}
        </div>
      </div>
    </div>
  );
}

export function VaultPasskeySection({
  children,
  className,
}: {
  children: React.ReactNode;
  className?: string;
}) {
  return (
    <div className={clsx('border-t border-border px-6 py-4 max-md:px-5', className)}>
      {children}
    </div>
  );
}

export function VaultPasskeyFacts({ lines }: { lines: string[] }) {
  return (
    <ul className="flex flex-col gap-2.5">
      {lines.map((line) => (
        <li key={line} className="flex items-start gap-2.5 text-passkey-body leading-relaxed text-foreground">
          <span aria-hidden className="mt-2 size-1.5 shrink-0 rounded-full bg-mint" />
          {line}
        </li>
      ))}
    </ul>
  );
}

export function VaultPasskeyDialogFoot({ children }: { children: React.ReactNode }) {
  return (
    <div className="flex justify-end gap-2 border-t border-border px-6 py-4 max-md:px-5 max-md:pb-6 [&>button]:max-md:h-11 [&>button]:max-md:flex-1">
      {children}
    </div>
  );
}

/**
 * Confirmation step before resetting an empty Vault's passkey
 * (ui/design: vault/passkey/reset-confirm, vault/passkey/phone-reset-confirm).
 */
export function VaultPasskeyResetConfirmView({
  resetting,
  error,
  onCancel,
  onConfirm,
}: {
  resetting: boolean;
  error: string | null;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  const { t } = useTranslation();
  const title = t('vaults.settings.passkey.resetDialog.title');
  return (
    <>
      <DialogTitle className="sr-only">{title}</DialogTitle>
      <VaultPasskeyDialogHead
        icon={KeyRound}
        title={title}
        subtitle={t('vaults.settings.passkey.resetDialog.subtitle')}
      />
      <VaultPasskeySection>
        <VaultPasskeyFacts
          lines={[
            t('vaults.settings.passkey.resetDialog.factNextSetup'),
            t('vaults.settings.passkey.resetDialog.factOldRemains'),
            t('vaults.settings.passkey.resetDialog.factStandardWorks'),
          ]}
        />
        {error ? (
          <div
            role="alert"
            className="mt-3 rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive-ink"
          >
            {error}
          </div>
        ) : null}
      </VaultPasskeySection>
      <VaultPasskeyDialogFoot>
        <Button type="button" variant="ghost" onClick={onCancel} disabled={resetting}>
          {t('vaults.settings.passkey.resetDialog.cancel')}
        </Button>
        <Button type="button" variant="default" onClick={onConfirm} disabled={resetting}>
          {resetting ? <Loader2 className="size-4 animate-spin" /> : null}
          {t('vaults.settings.passkey.resetDialog.confirm')}
        </Button>
      </VaultPasskeyDialogFoot>
    </>
  );
}

/**
 * Shared answer for "Lost your passkey?" opened from Vault Settings or the Protected unlock panel
 * (ui/design: vault/passkey/lost-protected, vault/passkey/lost-empty, vault/passkey/phone-lost-protected).
 */
export function VaultPasskeyLostView({
  passkey,
  onClose,
  onProceedReset,
}: {
  passkey: VaultPasskeyStatus;
  onClose: () => void;
  onProceedReset: () => void;
}) {
  const { t } = useTranslation();
  const title = t('vaults.settings.passkey.lostDialog.title');

  let lines: string[];
  let showResetAction = false;
  if (passkey.protected_count > 0) {
    lines = [
      t('vaults.settings.passkey.lostDialog.protectedFactOnlyKey', { count: passkey.protected_count }),
      t('vaults.settings.passkey.lostDialog.protectedFactSynced'),
      t('vaults.settings.passkey.lostDialog.protectedFactStandard'),
    ];
  } else if (passkey.can_reset) {
    lines = [t('vaults.settings.passkey.lostDialog.emptyCanReset')];
    showResetAction = true;
  } else if (!passkey.is_owner) {
    lines = [t('vaults.settings.passkey.lostDialog.emptyMember')];
  } else if (passkey.reset_blocked_reason === 'conversion_in_flight') {
    lines = [t('vaults.settings.passkey.lostDialog.emptyConversionInFlight')];
  } else {
    lines = [t('vaults.settings.passkey.noteNone')];
  }

  return (
    <>
      <DialogTitle className="sr-only">{title}</DialogTitle>
      <VaultPasskeyDialogHead icon={KeyRound} title={title} />
      <VaultPasskeySection>
        <VaultPasskeyFacts lines={lines} />
      </VaultPasskeySection>
      <VaultPasskeyDialogFoot>
        {showResetAction ? (
          <>
            <Button type="button" variant="ghost" onClick={onClose}>
              {t('vaults.settings.passkey.lostDialog.cancel')}
            </Button>
            <Button type="button" variant="default" onClick={onProceedReset}>
              {t('vaults.settings.passkey.lostDialog.resetAction')}
            </Button>
          </>
        ) : (
          <Button type="button" variant="outline" onClick={onClose}>
            {t('vaults.settings.passkey.lostDialog.gotIt')}
          </Button>
        )}
      </VaultPasskeyDialogFoot>
    </>
  );
}
