import clsx from 'clsx';
import { Check, ExternalLink, Fingerprint, KeyRound, Loader2, Plus, ShieldCheck } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import type { VaultPasskeyKeySummary, VaultPasskeyStatus } from '@/context/ApiContext';
import type { VaultPasskeyHandoff } from '@/lib/vaultBrowserHandoff';
import type { VaultEntryIssue } from '@/lib/vaultEntry';
import { passkeyChangeBlockedMessage } from '@/lib/vaultPasskeyChange';
import {
  formatVaultPasskeyFact,
  formatVaultPasskeyName,
  formatVaultPasskeyNameTag,
  isPasskeyPlaceUnidentified,
  isPasskeyStandardDrifted,
  isPasskeyStopped,
} from '@/lib/vaultPasskeys';
import { isTwoPasskeysAddEnabled, isTwoPasskeysManagementEnabled } from '@/lib/vaultTwoPasskeysGate';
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

function isLaterPasskey(
  vaultKey: Pick<VaultPasskeyKeySummary, 'id' | 'created_at'>,
  beside: Pick<VaultPasskeyKeySummary, 'id' | 'created_at'> | undefined,
  isSecondRow: boolean,
): boolean {
  if (!beside || beside.id === vaultKey.id) return false;
  const selfMs = new Date(vaultKey.created_at).getTime();
  const besideMs = new Date(beside.created_at).getTime();
  if (Number.isFinite(selfMs) && Number.isFinite(besideMs) && selfMs !== besideMs) {
    return selfMs > besideMs;
  }
  return isSecondRow;
}

function PasskeyRowItem({
  vaultKey,
  beside,
  isLaterKey,
  badge,
  isJustAddedOrReplaced,
  canChange,
  busy,
  showAction,
  onChange,
}: {
  vaultKey: VaultPasskeyKeySummary;
  beside?: VaultPasskeyKeySummary;
  isLaterKey: boolean;
  badge?: string;
  isJustAddedOrReplaced: boolean;
  canChange: boolean;
  busy: boolean;
  showAction: boolean;
  onChange: () => void;
}) {
  const { t, i18n } = useTranslation();
  const language = i18n?.language ?? 'en';
  const isStopped = isPasskeyStopped(vaultKey);
  const isStdDrifted = isPasskeyStandardDrifted(vaultKey);
  const hasFault = isStopped || isStdDrifted;
  const faultLabel = isStopped
    ? t('vaults.settings.passkey.faultDeadBadge')
    : isStdDrifted
      ? t('vaults.settings.passkey.faultDriftedBadge')
      : null;
  const factLine = formatVaultPasskeyFact(vaultKey, t, language);
  const nameTag = formatVaultPasskeyNameTag(vaultKey, t, beside);
  const showUnplacedNote = isLaterKey && isPasskeyPlaceUnidentified(vaultKey);

  return (
    <li className="flex flex-col gap-1.5 py-3">
      <div className="flex items-center gap-3">
        <div className="flex min-w-0 flex-1 flex-col gap-0.5">
          <span className="flex flex-wrap items-center gap-x-2 gap-y-1 text-passkey-body font-medium text-foreground">
            {formatVaultPasskeyName(vaultKey, t, language, beside)}
            {nameTag ? (
              <span className="font-mono text-2xs font-normal text-muted">
                {nameTag}
              </span>
            ) : null}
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
          {factLine ? <span className="text-xs text-muted">{factLine}</span> : null}
        </div>
        {showAction ? (
          <Button
            type="button"
            variant={hasFault ? 'default' : 'outline'}
            size="sm"
            className="shrink-0 max-md:h-10"
            disabled={!canChange || busy}
            onClick={onChange}
          >
            {busy ? <Loader2 className="size-3.5 animate-spin" /> : null}
            {t('vaults.settings.passkey.change')}
          </Button>
        ) : null}
      </div>
      {showUnplacedNote ? (
        <p className="text-xs leading-relaxed text-muted">
          {t(
            isJustAddedOrReplaced
              ? 'vaults.settings.passkey.noteUnplacedJustAdded'
              : 'vaults.settings.passkey.noteUnplaced',
          )}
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
  addPasskeyEnabled = isTwoPasskeysAddEnabled(),
  needsBrowserForAdd = false,
  passkeyHandoff = null,
  prfFallback = false,
  entryIssue = null,
  actionBusy = false,
  unlocking = false,
  onUnlockWindowChange,
  onStrictChange,
  onStartChange,
  onStartChangeKey,
  onStartAdd,
  onUnlockNow,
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
  addPasskeyEnabled?: boolean;
  needsBrowserForAdd?: boolean;
  passkeyHandoff?: VaultPasskeyHandoff | null;
  prfFallback?: boolean;
  entryIssue?: Exclude<VaultEntryIssue, 'desktop'> | null;
  actionBusy?: boolean;
  unlocking?: boolean;
  onUnlockWindowChange: (next: VaultUnlockWindowChoice) => void;
  onStrictChange: (next: boolean) => void;
  onStartChange: () => void;
  onStartChangeKey?: (factorId: string) => void;
  onStartAdd?: () => void;
  onUnlockNow?: () => void;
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
  const showStandaloneAdd = Boolean(
    addPasskeyEnabled
      && !showOwnerKeyList
      && passkey
      && passkey.configured
      && passkey.is_owner
      && keyCount < maxKeys
      && onStartAdd,
  );
  const zeroProtectedResetBlockedNote = Boolean(
    passkey
      && passkey.configured
      && passkey.is_owner
      && passkey.protected_count === 0
      && (passkey.reset_blocked_reason === 'conversion_in_flight'
        || passkey.reset_blocked_reason === 'passkey_change_in_flight'),
  );

  const keyRowBadgeText =
    rowNote === 'added'
      ? t('vaults.settings.passkey.addedBadge')
      : rowNote === 'changed'
        ? t('vaults.settings.passkey.changedBadge')
        : undefined;

  const addButtonLabel = t('vaults.settings.passkey.addSecond');

  const blockedByEntry = Boolean(entryIssue) && !needsBrowserForAdd;
  const anyActionBusy = actionBusy || unlocking;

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
                  {t(
                    twoPasskeysEnabled
                      ? 'vaults.settings.passkey.noteMember'
                      : 'vaults.settings.passkey.noteMemberStage1',
                  )}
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
                      disabled={anyActionBusy}
                      onClick={onStartReset}
                    >
                      {t('vaults.settings.passkey.reset')}
                    </Button>
                  ) : null}
                </div>
                <div className="pl-12">
                  <ul className="mt-3 flex flex-col divide-y divide-border border-t border-border">
                    {keys.map((key, index) => {
                      const beside = keys.find((other) => other.id !== key.id);
                      const isJustAddedOrReplaced = Boolean(
                        highlightedKeyId === key.id && (rowNote === 'added' || rowNote === 'changed'),
                      );
                      const badge = keyRowBadgeText && highlightedKeyId === key.id ? keyRowBadgeText : undefined;
                      return (
                        <PasskeyRowItem
                          key={key.id}
                          vaultKey={key}
                          beside={beside}
                          isLaterKey={isLaterPasskey(key, beside, index > 0)}
                          badge={badge}
                          isJustAddedOrReplaced={isJustAddedOrReplaced}
                          canChange={passkey.can_change !== false && !blockedByEntry && !unlocking}
                          busy={actionBusy}
                          showAction={allowTwoKeyManagement}
                          onChange={() => {
                            if (onStartChangeKey) onStartChangeKey(key.id);
                            else onStartChange();
                          }}
                        />
                      );
                    })}
                  </ul>

                  {allowTwoKeyManagement && entryIssue ? (
                    <div className="pb-2">
                      <VaultEntryNotice issue={entryIssue} />
                    </div>
                  ) : null}

                  <div className="flex flex-col gap-1 pb-2 text-xs leading-relaxed">
                    {rowNote === 'added' ? (
                      <span className="text-mint-ink">{t('vaults.settings.passkey.noteAdded')}</span>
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
                        <span>
                          {t(
                            twoPasskeysEnabled
                              ? 'vaults.settings.passkey.noteRevokeRollbackPending'
                              : 'vaults.settings.passkey.noteRevokeRollbackPendingStage1',
                          )}
                        </span>
                        {allowTwoKeyManagement && !blockedByEntry && onUnlockNow ? (
                          <button
                            type="button"
                            disabled={anyActionBusy}
                            aria-busy={unlocking || undefined}
                            onClick={onUnlockNow}
                            className="relative ml-1.5 inline-flex cursor-pointer items-center gap-1 whitespace-nowrap align-baseline font-medium text-cyan-ink hover:underline disabled:cursor-not-allowed disabled:opacity-50 max-md:after:absolute max-md:after:-inset-x-2 max-md:after:-inset-y-2.5 max-md:after:content-['']"
                          >
                            {unlocking ? <Loader2 aria-hidden className="size-3 animate-spin" /> : null}
                            {t('vaults.settings.passkey.openNow')}
                          </button>
                        ) : null}
                      </span>
                    ) : null}
                    {allowTwoKeyManagement && !passkey.revoke_rollback_pending && passkey.can_change === false ? (
                      <span className="text-muted">
                        {passkeyChangeBlockedMessage(t, passkey.change_blocked_reason, twoPasskeysEnabled)}
                      </span>
                    ) : null}
                    {extraAuthzCount > 0 ? (
                      <span className="text-muted">
                        {t('vaults.settings.passkey.noteExtraAuthz', { count: extraAuthzCount })}
                      </span>
                    ) : null}
                    {allowTwoKeyManagement && passkeyHandoff === 'fallback' ? (
                      <span className="text-muted">
                        {t(
                          prfFallback
                            ? 'vaults.protectedUnlock.browserPrfFallbackNote'
                            : 'vaults.settings.passkey.changeDialog.browserFallbackNote',
                        )}
                      </span>
                    ) : null}
                  </div>

                  <div className="flex flex-col items-start gap-1">
                    {allowTwoKeyManagement && addPasskeyEnabled && keys.length < maxKeys && onStartAdd ? (
                      <>
                        <span className="text-xs leading-relaxed text-muted">
                          {t('vaults.settings.passkey.addSecondRollbackNote')}
                        </span>
                        <Button
                          type="button"
                          variant="outline"
                          size="sm"
                          className="mb-1.5 max-md:h-10"
                          disabled={passkey.can_add === false || blockedByEntry || anyActionBusy}
                          onClick={onStartAdd}
                        >
                          {actionBusy ? <Loader2 className="size-3.5 animate-spin" /> : <Plus />}
                          {addButtonLabel}
                        </Button>
                      </>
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
                      disabled={legacyChangeDisabled || anyActionBusy}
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
                      disabled={anyActionBusy}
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
                      {passkeyChangeBlockedMessage(t, passkey.change_blocked_reason, twoPasskeysEnabled)}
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
                  {(rowNote === 'add-interrupted' || rowNote === 'add-interrupted-created') && (
                    <span className="text-mint-ink">{t('vaults.settings.passkey.noteAddInterrupted')}</span>
                  )}
                  {rowNote === 'add-interrupted-created' && (
                    <span className="text-muted">{t('vaults.settings.passkey.noteAddInterruptedCreated')}</span>
                  )}
                  {(showLegacyChangeButton || showStandaloneAdd) && passkeyHandoff === 'fallback' && (
                    <span className="text-muted">
                      {t(
                        prfFallback
                          ? 'vaults.protectedUnlock.browserPrfFallbackNote'
                          : 'vaults.settings.passkey.changeDialog.browserFallbackNote',
                      )}
                    </span>
                  )}
                  {showStandaloneAdd && entryIssue && !needsBrowserForAdd ? (
                    <div className="py-1">
                      <VaultEntryNotice issue={entryIssue} />
                    </div>
                  ) : null}
                  {showStandaloneAdd
                    && passkey.can_add === false
                    && Boolean(passkey.add_blocked_reason)
                    && !(legacyChangeDisabled && passkey.add_blocked_reason === passkey.change_blocked_reason)
                    && !(zeroProtectedResetBlockedNote && passkey.add_blocked_reason === passkey.reset_blocked_reason) && (
                    <span className="text-muted">
                      {passkeyChangeBlockedMessage(t, passkey.add_blocked_reason, twoPasskeysEnabled)}
                    </span>
                  )}
                  {showStandaloneAdd && (
                    <div className="mt-1.5 flex flex-col items-start gap-1.5">
                      <span className="text-muted">
                        {t('vaults.settings.passkey.addSecondRollbackNote')}
                      </span>
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        className="max-md:h-10"
                        disabled={passkey.can_add === false || blockedByEntry || anyActionBusy}
                        onClick={onStartAdd}
                      >
                        {actionBusy ? <Loader2 className="size-3.5 animate-spin" /> : <Plus />}
                        {addButtonLabel}
                      </Button>
                    </div>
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
 * Step 1 of Stage-1 legacy 1-for-1 Passkey Change
 * (ui/design: vault/passkey/change-intro, vault/passkey/phone-change-intro).
 * Truthful to the Stage-1 legacy wire: keeps the old VMK, NEVER promises re-encryption.
 */
export function VaultPasskeyChangeIntroView({
  protectedCount,
  busy,
  error,
  entryIssue,
  browserHandoff,
  passkeyHandoff = null,
  prfFallback = false,
  onOpenInBrowser,
  onCancel,
  onStart,
}: {
  protectedCount: number;
  busy: boolean;
  error: string | null;
  entryIssue?: Exclude<VaultEntryIssue, 'desktop'> | null;
  browserHandoff?: boolean;
  passkeyHandoff?: VaultPasskeyHandoff | null;
  prfFallback?: boolean;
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
            {t(
              prfFallback
                ? 'vaults.protectedUnlock.browserPrfFallbackNote'
                : passkeyHandoff === 'fallback'
                  ? 'vaults.settings.passkey.changeDialog.browserFallbackNote'
                  : 'vaults.settings.passkey.changeDialog.browserNote',
            )}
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
 * Step 2 of Stage-1 legacy 1-for-1 Passkey Change: verify the newly created replacement passkey
 * in a fresh sandbox (ui/design: vault/passkey/change-verify, vault/passkey/phone-change-verify).
 */
export function VaultPasskeyChangeVerifyView({
  mode = 'replace',
  step,
  busy,
  error,
  onCancel,
  onVerify,
}: {
  mode?: 'add' | 'replace';
  step?: string | null;
  busy: boolean;
  error: string | null;
  onCancel: () => void;
  onVerify: () => void;
}) {
  const { t } = useTranslation();
  const title =
    mode === 'add'
      ? t('vaults.settings.passkey.addSecond')
      : t('vaults.settings.passkey.changeDialog.title');
  const resolvedStep = step === undefined ? t('vaults.settings.passkey.changeDialog.step2') : (step ?? undefined);
  return (
    <>
      <DialogTitle className="sr-only">{title}</DialogTitle>
      <VaultPasskeyDialogHead
        icon={KeyRound}
        title={title}
        subtitle={t('vaults.settings.passkey.changeDialog.verifySubtitle')}
        step={resolvedStep}
      />
      <VaultPasskeySection>
        <VaultPasskeyFacts
          lines={[
            t('vaults.settings.passkey.changeDialog.verifyFactTestOpen'),
            t(
              mode === 'add'
                ? 'vaults.settings.passkey.changeDialog.verifyFactStillActiveAdd'
                : 'vaults.settings.passkey.changeDialog.verifyFactStillActive',
            ),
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
 * Uncertain-commit reconciliation state while checking whether `/commit` or `/revoke` landed
 * (ui/design: vault/passkey/change-confirming). When reconciliation itself cannot confirm the
 * outcome, stays neutral (keep both passkeys) with Close and Check again actions.
 */
export function VaultPasskeyChangeConfirmingView({
  mode = 'replace',
  uncertain = false,
  checking = false,
  onClose,
  onRetry,
}: {
  mode?: 'add' | 'replace';
  uncertain?: boolean;
  checking?: boolean;
  onClose?: () => void;
  onRetry?: () => void;
} = {}) {
  const { t } = useTranslation();
  const title =
    mode === 'add'
      ? t('vaults.settings.passkey.addSecond')
      : t('vaults.settings.passkey.changeDialog.title');
  const showChecking = !uncertain || checking;
  return (
    <>
      <DialogTitle className="sr-only">{title}</DialogTitle>
      <VaultPasskeyDialogHead
        icon={KeyRound}
        title={title}
      />
      <VaultPasskeySection>
        {showChecking ? (
          <div role="status" className="flex items-center gap-2.5 text-passkey-body text-foreground">
            <Loader2 className="size-4 animate-spin text-mint-ink" />
            {t('vaults.settings.passkey.changeDialog.confirming')}
          </div>
        ) : (
          <div role="status" className="text-passkey-body leading-relaxed text-foreground">
            {mode === 'add'
              ? t('vaults.settings.passkey.changeDialog.confirmingUncertainAdd')
              : t('vaults.settings.passkey.changeDialog.confirmingUncertain')}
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
    const canManageTwoKeys = isTwoPasskeysManagementEnabled() && passkey.is_owner;
    lines = [
      t('vaults.settings.passkey.lostDialog.twoKeysFactSafe'),
      ...(canManageTwoKeys ? [t('vaults.settings.passkey.lostDialog.twoKeysFactReplace')] : []),
      t('vaults.settings.passkey.lostDialog.twoKeysFactBothLost'),
    ];
    showSettingsAction = Boolean(onOpenSettings) && canManageTwoKeys;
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
