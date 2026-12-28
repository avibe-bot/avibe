import clsx from 'clsx';
import { Check, ExternalLink, Fingerprint, KeyRound, Loader2, Plus, ShieldCheck } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import type { VaultPasskeyKeySummary, VaultPasskeyStatus } from '@/context/ApiContext';
import type { VaultEntryIssue } from '@/lib/vaultEntry';
import { passkeyChangeBlockedMessage } from '@/lib/vaultPasskeyChange';
import {
  formatVaultPasskeyFact,
  formatVaultPasskeyInText,
  formatVaultPasskeyName,
  formatVaultPasskeyShort,
  hasUnverifiedPasskeyIndependence,
  isPasskeyPlaceUnidentified,
} from '@/lib/vaultPasskeys';
import { isTwoPasskeysManagementEnabled } from '@/lib/vaultTwoPasskeysGate';
import { Badge } from './badge';
import { Button } from './button';
import { DialogTitle } from './dialog';
import { SegmentedRadio } from './segmented';
import { Switch } from './switch';
import { VaultEntryNotice } from './vault-entry-notice';

export type VaultUnlockWindowChoice = '300' | '600' | '1800';
export type VaultPasskeyRowNote =
  | 'reset'
  | 'added'
  | 'changed'
  | 'revoked'
  | 'interrupted'
  | 'interrupted-created'
  | 'add-interrupted'
  | 'add-interrupted-created'
  | null;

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

function PasskeyRowItem({
  vaultKey,
  beside,
  badge,
  canChange,
  showAction,
  onChange,
}: {
  vaultKey: VaultPasskeyKeySummary;
  beside?: VaultPasskeyKeySummary;
  badge?: string;
  canChange: boolean;
  showAction: boolean;
  onChange: () => void;
}) {
  const { t, i18n } = useTranslation();
  const isDead = vaultKey.status === 'dead';
  const isDrifted = vaultKey.status === 'drifted';
  const hasFault = isDead || isDrifted;
  const faultLabel = isDead
    ? t('vaults.settings.passkey.faultDeadBadge')
    : isDrifted
      ? t('vaults.settings.passkey.faultDriftedBadge')
      : null;

  return (
    <li className="flex flex-col gap-1.5 py-3">
      <div className="flex items-center gap-3">
        <div className="flex min-w-0 flex-1 flex-col gap-0.5">
          <span className="flex flex-wrap items-center gap-x-2 gap-y-1 text-passkey-body font-medium text-foreground">
            {formatVaultPasskeyName(vaultKey, t, i18n.language, beside)}
            {badge ? (
              <Badge variant="success" className="px-1.5 py-0 text-2xs">
                <Check className="size-2.5" />
                {badge}
              </Badge>
            ) : null}
            {faultLabel ? (
              <Badge variant="warning" className="px-1.5 py-0 text-2xs">
                {faultLabel}
              </Badge>
            ) : null}
          </span>
          <span className="text-xs text-muted">
            {formatVaultPasskeyFact(vaultKey, t, i18n.language)}
          </span>
        </div>
        {showAction ? (
          <Button
            type="button"
            variant={hasFault ? 'default' : 'outline'}
            size="sm"
            className="shrink-0 max-md:h-10"
            disabled={!canChange}
            onClick={onChange}
          >
            {t('vaults.settings.passkey.change')}
          </Button>
        ) : null}
      </div>
      {isPasskeyPlaceUnidentified(vaultKey) ? (
        <p className="text-xs leading-relaxed text-muted">
          {t('vaults.settings.passkey.noteUnplaced')}
        </p>
      ) : null}
    </li>
  );
}

/**
 * Main Protected Vault settings view (unlock window, strict approvals, passkey status/actions)
 * rendered inside `VaultSettingsDialog` (ui/design: vault/passkey/settings-*,
 * vault/two-passkeys/settings-*).
 */
export function VaultPasskeySettingsView({
  loading,
  saving,
  unlockWindow,
  strict,
  passkey,
  rowNote,
  highlightedKeyId,
  error,
  twoPasskeysEnabled = isTwoPasskeysManagementEnabled(),
  needsBrowserForAdd = false,
  onUnlockWindowChange,
  onStrictChange,
  onStartChange,
  onStartChangeKey,
  onStartAdd,
  onStartReset,
  onOpenLost,
}: {
  loading: boolean;
  saving: boolean;
  unlockWindow: VaultUnlockWindowChoice;
  strict: boolean;
  passkey: VaultPasskeyStatus | null;
  rowNote: VaultPasskeyRowNote;
  highlightedKeyId?: string | null;
  error: string | null;
  twoPasskeysEnabled?: boolean;
  needsBrowserForAdd?: boolean;
  onUnlockWindowChange: (next: VaultUnlockWindowChoice) => void;
  onStrictChange: (next: boolean) => void;
  onStartChange: () => void;
  onStartChangeKey?: (factorId: string) => void;
  onStartAdd?: () => void;
  onStartReset: () => void;
  onOpenLost: () => void;
}) {
  const { t } = useTranslation();

  const keys = passkey?.is_owner && Array.isArray(passkey.keys) ? passkey.keys : [];
  const keyCount = passkey?.key_count ?? keys.length;
  const maxKeys = passkey?.max_keys ?? 2;
  const extraAuthzCount = passkey?.is_owner ? (passkey.extra_authz_factor_count ?? 0) : 0;

  // Owner sees the multi-passkey list when management is enabled (Stage 2 / test-app) and the
  // backend supplied `keys[]`. In Stage 1 (gate off), if a rolled-back vault already has 2 keys,
  // render the two keys read-only so rollback stays honest without exposing `[添加第二把]`.
  const showOwnerKeyList = Boolean(
    passkey
      && passkey.configured
      && passkey.is_owner
      && keys.length > 0
      && (twoPasskeysEnabled || keys.length >= 2),
  );
  const allowTwoKeyManagement = showOwnerKeyList && twoPasskeysEnabled;

  // Coarse non-owner Manager view (ui/design: vault/two-passkeys/settings-member):
  // zero key rows, zero action buttons, zero lost-passkey link.
  const isMemberConfigured = Boolean(passkey && passkey.configured && !passkey.is_owner);

  const memberStatusLine = passkey
    ? keyCount > 0
      ? passkey.protected_count > 0
        ? t('vaults.settings.passkey.statusMemberCountProtected', { keyCount, count: passkey.protected_count })
        : t('vaults.settings.passkey.statusMemberCountEmpty', { keyCount })
      : passkey.protected_count > 0
        ? t('vaults.settings.passkey.statusProtected', { count: passkey.protected_count })
        : t('vaults.settings.passkey.statusEmpty')
    : null;

  const ownerListStatusLine = passkey
    ? passkey.protected_count > 0
      ? t('vaults.settings.passkey.statusProtecting', { count: passkey.protected_count })
      : t('vaults.settings.passkey.statusEmptyShort')
    : null;

  const legacyPasskeyStatusLine = passkey
    ? !passkey.configured
      ? t('vaults.settings.passkey.statusNone')
      : passkey.protected_count > 0
        ? t('vaults.settings.passkey.statusProtected', { count: passkey.protected_count })
        : t('vaults.settings.passkey.statusEmpty')
    : null;

  const showLegacyChangeButton = Boolean(
    passkey
      && !showOwnerKeyList
      && passkey.configured
      && passkey.is_owner
      && passkey.protected_count > 0
      && passkey.can_change !== undefined,
  );
  const legacyChangeDisabled = showLegacyChangeButton && passkey?.can_change === false;

  const keyRowBadgeText =
    rowNote === 'added'
      ? t('vaults.settings.passkey.addedBadge')
      : rowNote === 'changed'
        ? t('vaults.settings.passkey.changedBadge')
        : undefined;

  const addButtonLabel = needsBrowserForAdd
    ? t('vaults.settings.passkey.addInBrowser')
    : t('vaults.settings.passkey.addSecond');

  const unverifiedPair = hasUnverifiedPasskeyIndependence(keys);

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

          {/* Passkey section: Member coarse status, Owner multi-key list, or legacy 1-key row. */}
          {passkey ? (
            isMemberConfigured ? (
              <VaultPasskeySection>
                <div className="flex items-center gap-3">
                  <span className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-field text-mint-ink">
                    <KeyRound className="size-4" />
                  </span>
                  <div className="flex min-w-0 flex-1 flex-col gap-0.5">
                    <span className="text-passkey-body font-semibold text-foreground">
                      {t('vaults.settings.passkey.title')}
                    </span>
                    <span className="text-xs text-muted">{memberStatusLine}</span>
                  </div>
                </div>
                <p className="mt-2 pl-12 text-xs leading-relaxed text-muted">
                  {t('vaults.settings.passkey.noteMember')}
                </p>
              </VaultPasskeySection>
            ) : showOwnerKeyList ? (
              <VaultPasskeySection>
                <div className="flex items-center gap-3">
                  <span className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-field text-mint-ink">
                    <KeyRound className="size-4" />
                  </span>
                  <div className="flex min-w-0 flex-1 flex-col gap-0.5">
                    <span className="text-passkey-body font-semibold text-foreground">
                      {t('vaults.settings.passkey.title')}
                    </span>
                    <span className="text-xs text-muted">{ownerListStatusLine}</span>
                  </div>
                  {passkey.can_reset ? (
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
                <div className="pl-12">
                  <ul className="mt-3 flex flex-col divide-y divide-border border-t border-border">
                    {keys.map((key) => {
                      const beside = keys.find((other) => other.id !== key.id);
                      const badge = keyRowBadgeText && highlightedKeyId === key.id ? keyRowBadgeText : undefined;
                      return (
                        <PasskeyRowItem
                          key={key.id}
                          vaultKey={key}
                          beside={beside}
                          badge={badge}
                          canChange={passkey.can_change !== false}
                          showAction={allowTwoKeyManagement}
                          onChange={() => {
                            if (onStartChangeKey) onStartChangeKey(key.id);
                            else onStartChange();
                          }}
                        />
                      );
                    })}
                  </ul>

                  <div className="flex flex-col gap-1 pb-2 text-xs leading-relaxed">
                    {rowNote === 'added' ? (
                      <span className="text-mint-ink">
                        {unverifiedPair
                          ? t('vaults.settings.passkey.noteAddedUnverified')
                          : t('vaults.settings.passkey.noteAdded')}
                      </span>
                    ) : null}
                    {rowNote === 'changed' ? (
                      <span className="text-mint-ink">{t('vaults.settings.passkey.noteReplaced')}</span>
                    ) : null}
                    {rowNote === 'revoked' ? (
                      <span className="text-mint-ink">{t('vaults.settings.passkey.noteRevoked')}</span>
                    ) : null}
                    {(rowNote === 'interrupted' || rowNote === 'interrupted-created') ? (
                      <span className="text-mint-ink">{t('vaults.settings.passkey.noteInterrupted')}</span>
                    ) : null}
                    {rowNote === 'interrupted-created' ? (
                      <span className="text-muted">{t('vaults.settings.passkey.noteInterruptedCreated')}</span>
                    ) : null}
                    {(rowNote === 'add-interrupted' || rowNote === 'add-interrupted-created') ? (
                      <span className="text-mint-ink">{t('vaults.settings.passkey.noteAddInterrupted')}</span>
                    ) : null}
                    {rowNote === 'add-interrupted-created' ? (
                      <span className="text-muted">{t('vaults.settings.passkey.noteAddInterruptedCreated')}</span>
                    ) : null}
                    {passkey.revoke_rollback_pending ? (
                      <span className="text-muted">
                        {t('vaults.settings.passkey.noteRevokeRollbackPending')}
                      </span>
                    ) : null}
                    {allowTwoKeyManagement && !passkey.revoke_rollback_pending && passkey.can_change === false ? (
                      <span className="text-muted">
                        {passkeyChangeBlockedMessage(t, passkey.change_blocked_reason)}
                      </span>
                    ) : null}
                    {extraAuthzCount > 0 ? (
                      <span className="text-muted">
                        {t('vaults.settings.passkey.noteExtraAuthz', { count: extraAuthzCount })}
                      </span>
                    ) : null}
                  </div>

                  <div className="flex flex-col items-start gap-1">
                    {allowTwoKeyManagement && keys.length < maxKeys && onStartAdd ? (
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        className="mb-1.5 max-md:h-10"
                        disabled={passkey.can_add === false}
                        onClick={onStartAdd}
                      >
                        <Plus />
                        {addButtonLabel}
                      </Button>
                    ) : null}
                    <button
                      type="button"
                      onClick={onOpenLost}
                      className="inline-flex w-fit cursor-pointer items-center text-left text-xs font-medium text-cyan-ink hover:underline max-md:min-h-10 max-md:py-1.5"
                    >
                      {t('vaults.settings.passkey.lostLink')}
                    </button>
                  </div>
                </div>
              </VaultPasskeySection>
            ) : (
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
                    <span className="text-xs text-muted">{legacyPasskeyStatusLine}</span>
                  </div>
                  {showLegacyChangeButton ? (
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      className="shrink-0 max-md:h-10"
                      disabled={legacyChangeDisabled}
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
                  {legacyChangeDisabled && (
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
                  {extraAuthzCount > 0 && (
                    <span className="text-muted">
                      {t('vaults.settings.passkey.noteExtraAuthz', { count: extraAuthzCount })}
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
            )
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
 * Step 1 of Passkey Change (1-key or 2-key targeted replace)
 * (ui/design: vault/passkey/change-intro, vault/two-passkeys-window/replace-1*).
 * Never mentions item counts in any sentence.
 */
export function VaultPasskeyChangeIntroView({
  protectedCount,
  otherKey,
  targetKey,
  busy,
  error,
  aside,
  entryIssue,
  browserHandoff,
  onOpenInBrowser,
  onCancel,
  onStart,
}: {
  protectedCount: number;
  otherKey?: VaultPasskeyKeySummary | null;
  targetKey?: VaultPasskeyKeySummary | null;
  busy: boolean;
  error: string | null;
  aside?: string | null;
  entryIssue?: Exclude<VaultEntryIssue, 'desktop'> | null;
  browserHandoff?: boolean;
  onOpenInBrowser?: () => void;
  onCancel: () => void;
  onStart: () => void;
}) {
  const { t, i18n } = useTranslation();
  const title = t('vaults.settings.passkey.changeDialog.title');
  const otherShort = otherKey ? formatVaultPasskeyShort(otherKey, t, i18n.language, targetKey) : null;
  const lines = otherShort
    ? [
        t('vaults.settings.passkey.changeDialog.introFactConfirmOther', { other: otherShort.trim() }),
        t('vaults.settings.passkey.changeDialog.introFactBackupTruth'),
      ]
    : [
        t('vaults.settings.passkey.changeDialog.introFactConfirm'),
        t('vaults.settings.passkey.changeDialog.introFactActiveUntilVerify'),
        t('vaults.settings.passkey.changeDialog.introFactBackupTruth'),
      ];
  const actionLabel = otherShort
    ? t('vaults.settings.passkey.changeDialog.introActionOther', { other: otherShort })
    : t('vaults.settings.passkey.changeDialog.introAction');

  return (
    <>
      <DialogTitle className="sr-only">{title}</DialogTitle>
      <VaultPasskeyDialogHead
        icon={KeyRound}
        title={title}
        subtitle={t('vaults.settings.passkey.changeDialog.introSubtitle', { count: protectedCount })}
        step={otherKey ? t('vaults.settings.passkey.changeDialog.step1of3') : t('vaults.settings.passkey.changeDialog.step1')}
      />
      <VaultPasskeySection>
        <VaultPasskeyFacts lines={lines} />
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
        {aside ? <p className="mt-2 text-xs leading-relaxed text-muted">{aside}</p> : null}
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
            {actionLabel}
          </Button>
        )}
      </VaultPasskeyDialogFoot>
    </>
  );
}

/**
 * Step 1 of adding a second independent passkey (ui/design: vault/two-passkeys-window/add-1).
 */
export function VaultPasskeyAddIntroView({
  busy,
  error,
  aside,
  entryIssue,
  browserHandoff,
  onOpenInBrowser,
  onCancel,
  onStart,
}: {
  busy: boolean;
  error: string | null;
  aside?: string | null;
  entryIssue?: Exclude<VaultEntryIssue, 'desktop'> | null;
  browserHandoff?: boolean;
  onOpenInBrowser?: () => void;
  onCancel: () => void;
  onStart: () => void;
}) {
  const { t } = useTranslation();
  const title = t('vaults.settings.passkey.addDialog.title');
  return (
    <>
      <DialogTitle className="sr-only">{title}</DialogTitle>
      <VaultPasskeyDialogHead
        icon={KeyRound}
        title={title}
        step={t('vaults.settings.passkey.addDialog.step1')}
      />
      <VaultPasskeySection>
        <VaultPasskeyFacts
          lines={[
            t('vaults.settings.passkey.addDialog.introFactConfirm'),
            t('vaults.settings.passkey.addDialog.introFactElsewhere'),
          ]}
        />
        {entryIssue ? (
          <div className="mt-3">
            <VaultEntryNotice issue={entryIssue} />
          </div>
        ) : null}
        {error ? (
          <div
            role="alert"
            className="mt-3 rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive-ink"
          >
            {error}
          </div>
        ) : null}
        {aside ? <p className="mt-2 text-xs leading-relaxed text-muted">{aside}</p> : null}
      </VaultPasskeySection>
      <VaultPasskeyDialogFoot>
        <Button type="button" variant="ghost" onClick={onCancel} disabled={busy}>
          {t('vaults.settings.passkey.changeDialog.cancel')}
        </Button>
        {browserHandoff && onOpenInBrowser ? (
          <Button type="button" variant="default" className="gap-1.5" onClick={onOpenInBrowser}>
            <ExternalLink className="size-4" />
            {t('vaults.settings.passkey.addInBrowser')}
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
            {t('vaults.settings.passkey.addDialog.introAction')}
          </Button>
        )}
      </VaultPasskeyDialogFoot>
    </>
  );
}

/**
 * Step 2 of 2-key Replace (after Tap 1 authorize): create a new replacement passkey OR take the
 * halfway revocation link (`手边没有新的，先让旧的作废`, zero extra WebAuthn tap).
 * (ui/design: vault/two-passkeys-window/replace-2)
 */
export function VaultPasskeyReplaceStep2View({
  otherKey,
  targetKey,
  busy,
  error,
  aside,
  onCancel,
  onCreateNew,
  onChooseRevoke,
}: {
  otherKey: VaultPasskeyKeySummary | null;
  targetKey: VaultPasskeyKeySummary | null;
  busy: boolean;
  error: string | null;
  aside?: string | null;
  onCancel: () => void;
  onCreateNew: () => void;
  onChooseRevoke?: () => void;
}) {
  const { t, i18n } = useTranslation();
  const title = t('vaults.settings.passkey.changeDialog.createTitle');
  const otherInText = otherKey ? formatVaultPasskeyInText(otherKey, t, i18n.language, targetKey) : null;
  return (
    <>
      <DialogTitle className="sr-only">{title}</DialogTitle>
      <VaultPasskeyDialogHead
        icon={KeyRound}
        title={title}
        step={t('vaults.settings.passkey.changeDialog.step2of3')}
      />
      <VaultPasskeySection>
        <p className="text-passkey-body leading-relaxed text-foreground">
          {otherInText
            ? t('vaults.settings.passkey.changeDialog.createBodyOther', { other: otherInText })
            : t('vaults.settings.passkey.changeDialog.createBodyOnly')}
        </p>
        {error ? (
          <div
            role="alert"
            className="mt-3 rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive-ink"
          >
            {error}
          </div>
        ) : null}
        {aside ? <p className="mt-2 text-xs leading-relaxed text-muted">{aside}</p> : null}
        {onChooseRevoke ? (
          <button
            type="button"
            disabled={busy}
            onClick={onChooseRevoke}
            className="mt-4 inline-flex min-h-10 w-fit cursor-pointer items-center text-left text-passkey-body font-medium text-cyan-ink hover:underline disabled:opacity-50"
          >
            {t('vaults.settings.passkey.revokeDialog.link')}
          </button>
        ) : null}
      </VaultPasskeySection>
      <VaultPasskeyDialogFoot>
        <Button type="button" variant="ghost" onClick={onCancel} disabled={busy}>
          {t('vaults.settings.passkey.changeDialog.cancel')}
        </Button>
        <Button type="button" variant="default" className="gap-1.5" onClick={onCreateNew} disabled={busy}>
          {busy ? <Loader2 className="size-4 animate-spin" /> : <Fingerprint className="size-4" />}
          {t('vaults.settings.passkey.changeDialog.createAction')}
        </Button>
      </VaultPasskeyDialogFoot>
    </>
  );
}

/**
 * Halfway 2 -> 1 revoke confirmation (`手边没有新的，先让旧的作废`, zero extra WebAuthn tap).
 * (ui/design: vault/two-passkeys-window/replace-2-revoke)
 */
export function VaultPasskeyRevokeConfirmView({
  targetKey,
  otherKey,
  busy,
  error,
  onBack,
  onConfirmRevoke,
}: {
  targetKey: VaultPasskeyKeySummary;
  otherKey: VaultPasskeyKeySummary;
  busy: boolean;
  error: string | null;
  onBack: () => void;
  onConfirmRevoke: () => void;
}) {
  const { t, i18n } = useTranslation();
  const title = t('vaults.settings.passkey.revokeDialog.title');
  const oldText = formatVaultPasskeyInText(targetKey, t, i18n.language, otherKey);
  const otherText = formatVaultPasskeyInText(otherKey, t, i18n.language, targetKey);
  return (
    <>
      <DialogTitle className="sr-only">{title}</DialogTitle>
      <VaultPasskeyDialogHead icon={KeyRound} title={title} />
      <VaultPasskeySection>
        {busy ? (
          <div role="status" className="flex items-center gap-2.5 text-passkey-body text-foreground">
            <Loader2 className="size-4 shrink-0 animate-spin text-mint-ink" />
            {t('vaults.settings.passkey.revokeDialog.working')}
          </div>
        ) : (
          <VaultPasskeyFacts
            lines={[
              t('vaults.settings.passkey.revokeDialog.factReencrypt', { old: oldText }),
              t('vaults.settings.passkey.revokeDialog.factRemaining', { other: otherText }),
              t('vaults.settings.passkey.revokeDialog.factBackupTruth'),
            ]}
          />
        )}
        {error ? (
          <div
            role="alert"
            className="mt-3 rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive-ink"
          >
            {error}
          </div>
        ) : null}
      </VaultPasskeySection>
      {!busy ? (
        <VaultPasskeyDialogFoot>
          <Button type="button" variant="ghost" onClick={onBack}>
            {t('vaults.settings.passkey.revokeDialog.back')}
          </Button>
          <Button type="button" variant="default" onClick={onConfirmRevoke}>
            {t('vaults.settings.passkey.revokeDialog.confirm')}
          </Button>
        </VaultPasskeyDialogFoot>
      ) : (
        <div className="h-2" />
      )}
    </>
  );
}

/**
 * Step 2/3 of Passkey Change or Add: verify the newly created passkey in a fresh sandbox
 * (ui/design: vault/passkey/change-verify, vault/two-passkeys-window/add-3, replace-3).
 */
export function VaultPasskeyChangeVerifyView({
  mode,
  busy,
  error,
  onCancel,
  onVerify,
}: {
  mode?: 'add' | 'replace';
  busy: boolean;
  error: string | null;
  onCancel: () => void;
  onVerify: () => void;
}) {
  const { t } = useTranslation();
  const isAdd = mode === 'add';
  const title = isAdd
    ? t('vaults.settings.passkey.addDialog.verifyTitle')
    : t('vaults.settings.passkey.changeDialog.title');
  const step = isAdd
    ? t('vaults.settings.passkey.addDialog.step3')
    : mode === 'replace'
      ? t('vaults.settings.passkey.changeDialog.step3of3')
      : t('vaults.settings.passkey.changeDialog.step2');
  const lines = isAdd
    ? [t('vaults.settings.passkey.addDialog.verifyFactTestOpen')]
    : [
        t('vaults.settings.passkey.changeDialog.verifyFactTestOpen'),
        t('vaults.settings.passkey.changeDialog.verifyFactStillActive'),
      ];
  return (
    <>
      <DialogTitle className="sr-only">{title}</DialogTitle>
      <VaultPasskeyDialogHead
        icon={KeyRound}
        title={title}
        subtitle={isAdd ? undefined : t('vaults.settings.passkey.changeDialog.verifySubtitle')}
        step={step}
      />
      <VaultPasskeySection>
        <VaultPasskeyFacts lines={lines} />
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
          {isAdd
            ? t('vaults.settings.passkey.addDialog.verifyAction')
            : t('vaults.settings.passkey.changeDialog.verifyAction')}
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
 * (ui/design: vault/passkey/lost-protected, vault/two-passkeys/lost-two, vault/two-passkeys/lost-two-in-settings).
 */
export function VaultPasskeyLostView({
  passkey,
  onClose,
  onProceedReset,
  onOpenSettings,
}: {
  passkey: VaultPasskeyStatus;
  onClose: () => void;
  onProceedReset: () => void;
  onOpenSettings?: () => void;
}) {
  const { t } = useTranslation();
  const title = t('vaults.settings.passkey.lostDialog.title');
  const keyCount = passkey.key_count ?? passkey.keys?.length ?? 0;

  let lines: string[];
  let showResetAction = false;
  let showSettingsAction = false;
  if (passkey.protected_count > 0 && keyCount >= 2) {
    lines = [
      t('vaults.settings.passkey.lostDialog.twoKeysFactSafe'),
      t('vaults.settings.passkey.lostDialog.twoKeysFactReplace'),
      t('vaults.settings.passkey.lostDialog.twoKeysFactBothLost'),
    ];
    showSettingsAction = Boolean(onOpenSettings);
  } else if (passkey.protected_count > 0) {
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
        ) : showSettingsAction && onOpenSettings ? (
          <>
            <Button type="button" variant="ghost" onClick={onClose}>
              {t('vaults.settings.passkey.lostDialog.gotIt')}
            </Button>
            <Button type="button" variant="default" onClick={onOpenSettings}>
              {t('vaults.settings.passkey.lostDialog.openSettings')}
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
