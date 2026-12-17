import clsx from 'clsx';
import { Check, ExternalLink, Fingerprint, KeyRound, Loader2, ShieldCheck } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import type { VaultPasskeyStatus } from '@/context/ApiContext';
import type { VaultEntryIssue } from '@/lib/vaultEntry';
import { passkeyChangeBlockedMessage } from '@/lib/vaultPasskeyChange';
import { Badge } from './badge';
import { Button } from './button';
import { DialogTitle } from './dialog';
import { SegmentedRadio } from './segmented';
import { Switch } from './switch';
import { VaultEntryNotice } from './vault-entry-notice';

export type VaultUnlockWindowChoice = '300' | '600' | '1800';
export type VaultPasskeyRowNote = 'reset' | 'changed' | 'interrupted' | 'interrupted-created' | null;

export function VaultPasskeyDialogHead({
  icon: Icon = ShieldCheck,
  title,
  subtitle,
  step,
}: {
  icon?: typeof ShieldCheck;
  title: string;
  subtitle?: string;
  step?: string;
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
      {step && <span className="text-xs font-medium text-muted">{step}</span>}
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
 * Main Protected Vault settings view (unlock window, strict approvals, passkey status/actions)
 * rendered inside `VaultSettingsDialog` (ui/design: vault/passkey/settings-*, vault/passkey/change-done,
 * vault/passkey/change-left-*, vault/passkey/reset-done).
 */
export function VaultPasskeySettingsView({
  loading,
  saving,
  unlockWindow,
  strict,
  passkey,
  rowNote,
  error,
  onUnlockWindowChange,
  onStrictChange,
  onStartChange,
  onStartReset,
  onOpenLost,
}: {
  loading: boolean;
  saving: boolean;
  unlockWindow: VaultUnlockWindowChoice;
  strict: boolean;
  passkey: VaultPasskeyStatus | null;
  rowNote: VaultPasskeyRowNote;
  error: string | null;
  onUnlockWindowChange: (next: VaultUnlockWindowChoice) => void;
  onStrictChange: (next: boolean) => void;
  onStartChange: () => void;
  onStartReset: () => void;
  onOpenLost: () => void;
}) {
  const { t } = useTranslation();

  const passkeyStatusLine = passkey
    ? !passkey.configured
      ? t('vaults.settings.passkey.statusNone')
      : passkey.protected_count > 0
        ? t('vaults.settings.passkey.statusProtected', { count: passkey.protected_count })
        : t('vaults.settings.passkey.statusEmpty')
    : null;

  const showChangeButton = Boolean(
    passkey
      && passkey.configured
      && passkey.is_owner
      && passkey.protected_count > 0
      && passkey.can_change !== undefined,
  );
  const changeDisabled = showChangeButton && passkey?.can_change === false;

  return (
    <>
      <DialogTitle className="sr-only">{t('vaults.settings.title')}</DialogTitle>
      <VaultPasskeyDialogHead
        title={t('vaults.settings.title')}
        subtitle={t('vaults.settings.subtitle')}
      />

      {loading ? (
        <VaultPasskeySection>
          <div className="flex items-center gap-2 text-sm text-muted">
            <Loader2 className="size-4 animate-spin" />
            {t('vaults.settings.loading')}
          </div>
        </VaultPasskeySection>
      ) : (
        <>
          {/* Unlock window — "解锁窗口 / Unlock window" language (§8): the browser session, not the
              agent grant. Changes apply on the next unlock. */}
          <VaultPasskeySection>
            <div className="flex flex-col gap-1.5">
              <span className="text-passkey-body font-medium text-foreground">
                {t('vaults.settings.unlockWindow')}
              </span>
              <SegmentedRadio<VaultUnlockWindowChoice>
                value={unlockWindow}
                onChange={onUnlockWindowChange}
                disabled={saving}
                ariaLabel={t('vaults.settings.unlockWindow')}
                options={[
                  { id: '300', label: t('vaults.settings.minutes', { count: 5 }) },
                  { id: '600', label: t('vaults.settings.minutes', { count: 10 }) },
                  { id: '1800', label: t('vaults.settings.minutes', { count: 30 }) },
                ]}
              />
              <span className="text-passkey-meta text-muted">
                {t('vaults.settings.unlockWindowHelp')}
              </span>
            </div>
          </VaultPasskeySection>

          {/* Strict approvals — R2 behaves like R3 (a passkey every approve/reveal). */}
          <VaultPasskeySection>
            <div className="flex items-start gap-3">
              <div className="flex min-w-0 flex-1 flex-col gap-1">
                <span className="text-passkey-body font-semibold text-foreground">
                  {t('vaults.settings.strict')}
                </span>
                <span className="text-passkey-note leading-snug text-muted">
                  {t('vaults.settings.strictHelp')}
                </span>
              </div>
              <Switch
                checked={strict}
                onCheckedChange={onStrictChange}
                disabled={saving}
                label={t('vaults.settings.strict')}
              />
            </div>
          </VaultPasskeySection>

          {/* Passkey status, change (when Protected items exist), & reset (when empty). */}
          {passkey ? (
            <VaultPasskeySection>
              <div className="flex items-center gap-3">
                <span className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-field text-mint-ink">
                  <KeyRound className="size-4" />
                </span>
                <div className="flex min-w-0 flex-1 flex-col gap-0.5">
                  <span className="flex items-center gap-2 text-passkey-body font-semibold text-foreground">
                    {t('vaults.settings.passkey.title')}
                    {rowNote === 'reset' && (
                      <Badge variant="success" className="px-1.5 py-0 text-2xs">
                        <Check className="size-2.5" />
                        {t('vaults.settings.passkey.resetBadge')}
                      </Badge>
                    )}
                    {rowNote === 'changed' && (
                      <Badge variant="success" className="px-1.5 py-0 text-2xs">
                        <Check className="size-2.5" />
                        {t('vaults.settings.passkey.changedBadge')}
                      </Badge>
                    )}
                  </span>
                  <span className="text-xs text-muted">{passkeyStatusLine}</span>
                </div>
                {showChangeButton ? (
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    className="shrink-0 max-md:h-10"
                    disabled={changeDisabled}
                    onClick={onStartChange}
                  >
                    {t('vaults.settings.passkey.change')}
                  </Button>
                ) : passkey.can_reset ? (
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    className="shrink-0 max-md:h-10"
                    onClick={onStartReset}
                  >
                    {t('vaults.settings.passkey.reset')}
                  </Button>
                ) : null}
              </div>
              <div className="mt-2 flex flex-col gap-1 pl-12 text-xs leading-relaxed">
                {!passkey.configured && (
                  <span className="text-muted">{t('vaults.settings.passkey.noteNone')}</span>
                )}
                {passkey.configured && !passkey.is_owner && (
                  <span className="text-muted">{t('vaults.settings.passkey.noteMember')}</span>
                )}
                {changeDisabled && (
                  <span className="text-muted">
                    {passkeyChangeBlockedMessage(t, passkey.change_blocked_reason)}
                  </span>
                )}
                {passkey.configured
                  && passkey.is_owner
                  && passkey.protected_count === 0
                  && passkey.reset_blocked_reason === 'conversion_in_flight' && (
                  <span className="text-muted">
                    {t('vaults.settings.passkey.noteConversionInFlight')}
                  </span>
                )}
                {passkey.configured
                  && passkey.is_owner
                  && passkey.protected_count === 0
                  && passkey.reset_blocked_reason === 'passkey_change_in_flight' && (
                  <span className="text-muted">
                    {t('vaults.settings.passkey.notePasskeyChangeInFlight')}
                  </span>
                )}
                {rowNote === 'changed' && (
                  <span className="text-mint-ink">{t('vaults.settings.passkey.noteChanged')}</span>
                )}
                {(rowNote === 'interrupted' || rowNote === 'interrupted-created') && (
                  <span className="text-mint-ink">{t('vaults.settings.passkey.noteInterrupted')}</span>
                )}
                {rowNote === 'interrupted-created' && (
                  <span className="text-muted">{t('vaults.settings.passkey.noteInterruptedCreated')}</span>
                )}
                {passkey.configured && passkey.is_owner && (
                  <button
                    type="button"
                    onClick={onOpenLost}
                    className="inline-flex w-fit cursor-pointer items-center text-left font-medium text-cyan-ink hover:underline max-md:min-h-10 max-md:py-1.5"
                  >
                    {t('vaults.settings.passkey.lostLink')}
                  </button>
                )}
              </div>
            </VaultPasskeySection>
          ) : null}
        </>
      )}

      {error ? (
        <VaultPasskeySection>
          <div
            role="alert"
            className="rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-sm text-destructive-ink"
          >
            {error}
          </div>
        </VaultPasskeySection>
      ) : null}
      <div className="h-2" />
    </>
  );
}

/**
 * Step 1 of 1-for-1 Passkey Change
 * (ui/design: vault/passkey/change-intro, vault/passkey/phone-change-intro).
 */
export function VaultPasskeyChangeIntroView({
  protectedCount,
  busy,
  error,
  entryIssue,
  browserHandoff,
  onOpenInBrowser,
  onCancel,
  onStart,
}: {
  protectedCount: number;
  busy: boolean;
  error: string | null;
  entryIssue?: Exclude<VaultEntryIssue, 'desktop'> | null;
  browserHandoff?: boolean;
  onOpenInBrowser?: () => void;
  onCancel: () => void;
  onStart: () => void;
}) {
  const { t } = useTranslation();
  const title = t('vaults.settings.passkey.changeDialog.title');
  return (
    <>
      <DialogTitle className="sr-only">{title}</DialogTitle>
      <VaultPasskeyDialogHead
        icon={KeyRound}
        title={title}
        subtitle={t('vaults.settings.passkey.changeDialog.introSubtitle', { count: protectedCount })}
        step={t('vaults.settings.passkey.changeDialog.step1')}
      />
      <VaultPasskeySection>
        <VaultPasskeyFacts
          lines={[
            t('vaults.settings.passkey.changeDialog.introFactConfirm'),
            t('vaults.settings.passkey.changeDialog.introFactActiveUntilVerify'),
          ]}
        />
        {entryIssue ? (
          <div className="mt-3">
            <VaultEntryNotice issue={entryIssue} />
          </div>
        ) : null}
        {browserHandoff ? (
          <p className="mt-3 text-xs text-muted">
            {t('vaults.settings.passkey.changeDialog.browserNote')}
          </p>
        ) : null}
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
        <Button type="button" variant="ghost" onClick={onCancel} disabled={busy}>
          {t('vaults.settings.passkey.changeDialog.cancel')}
        </Button>
        {browserHandoff && onOpenInBrowser ? (
          <Button type="button" variant="default" className="gap-1.5" onClick={onOpenInBrowser}>
            <ExternalLink className="size-4" />
            {t('vaults.settings.passkey.changeDialog.openInBrowser')}
          </Button>
        ) : (
          <Button
            type="button"
            variant="default"
            className="gap-1.5"
            onClick={onStart}
            disabled={busy || Boolean(entryIssue)}
          >
            {busy ? <Loader2 className="size-4 animate-spin" /> : <Fingerprint className="size-4" />}
            {t('vaults.settings.passkey.changeDialog.introAction')}
          </Button>
        )}
      </VaultPasskeyDialogFoot>
    </>
  );
}

/**
 * Step 2 of 1-for-1 Passkey Change: verify the newly created replacement passkey in a fresh sandbox
 * (ui/design: vault/passkey/change-verify, vault/passkey/phone-change-verify).
 */
export function VaultPasskeyChangeVerifyView({
  busy,
  error,
  onCancel,
  onVerify,
}: {
  busy: boolean;
  error: string | null;
  onCancel: () => void;
  onVerify: () => void;
}) {
  const { t } = useTranslation();
  const title = t('vaults.settings.passkey.changeDialog.title');
  return (
    <>
      <DialogTitle className="sr-only">{title}</DialogTitle>
      <VaultPasskeyDialogHead
        icon={KeyRound}
        title={title}
        subtitle={t('vaults.settings.passkey.changeDialog.verifySubtitle')}
        step={t('vaults.settings.passkey.changeDialog.step2')}
      />
      <VaultPasskeySection>
        <VaultPasskeyFacts
          lines={[
            t('vaults.settings.passkey.changeDialog.verifyFactTestOpen'),
            t('vaults.settings.passkey.changeDialog.verifyFactStillActive'),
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
        <Button type="button" variant="ghost" onClick={onCancel} disabled={busy}>
          {t('vaults.settings.passkey.changeDialog.cancel')}
        </Button>
        <Button type="button" variant="default" className="gap-1.5" onClick={onVerify} disabled={busy}>
          {busy ? <Loader2 className="size-4 animate-spin" /> : <Fingerprint className="size-4" />}
          {t('vaults.settings.passkey.changeDialog.verifyAction')}
        </Button>
      </VaultPasskeyDialogFoot>
    </>
  );
}

/**
 * Uncertain-commit reconciliation state while checking whether `/commit` landed
 * (ui/design: vault/passkey/change-confirming). When reconciliation itself cannot confirm the
 * outcome, stays neutral (keep both passkeys) with Close and Check again actions instead of
 * advising removal of either passkey.
 */
export function VaultPasskeyChangeConfirmingView({
  uncertain = false,
  checking = false,
  onClose,
  onRetry,
}: {
  uncertain?: boolean;
  checking?: boolean;
  onClose?: () => void;
  onRetry?: () => void;
} = {}) {
  const { t } = useTranslation();
  const title = t('vaults.settings.passkey.changeDialog.title');
  const showChecking = !uncertain || checking;
  return (
    <>
      <DialogTitle className="sr-only">{title}</DialogTitle>
      <VaultPasskeyDialogHead
        icon={KeyRound}
        title={title}
        step={t('vaults.settings.passkey.changeDialog.step2')}
      />
      <VaultPasskeySection>
        {showChecking ? (
          <div role="status" className="flex items-center gap-2.5 text-passkey-body text-foreground">
            <Loader2 className="size-4 animate-spin text-mint-ink" />
            {t('vaults.settings.passkey.changeDialog.confirming')}
          </div>
        ) : (
          <div role="status" className="text-passkey-body leading-relaxed text-foreground">
            {t('vaults.settings.passkey.changeDialog.confirmingUncertain')}
          </div>
        )}
      </VaultPasskeySection>
      {uncertain && !checking ? (
        <VaultPasskeyDialogFoot>
          <Button type="button" variant="ghost" onClick={onClose}>
            {t('vaults.settings.passkey.changeDialog.close')}
          </Button>
          <Button type="button" variant="default" onClick={onRetry}>
            {t('vaults.settings.passkey.changeDialog.checkAgain')}
          </Button>
        </VaultPasskeyDialogFoot>
      ) : (
        <div className="h-2" />
      )}
    </>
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
  } else if (passkey.reset_blocked_reason === 'passkey_change_in_flight') {
    lines = [t('vaults.settings.passkey.notePasskeyChangeInFlight')];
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
