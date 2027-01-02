import { memo, useCallback, useDeferredValue, useEffect, useMemo, useRef, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import { AlertTriangle, ChevronRight, Clock, ExternalLink, Eye, FileUp, Globe, History, KeyRound, Link2, Loader2, Lock, MoreHorizontal, Pencil, Plus, Puzzle, RefreshCw, Settings, ShieldCheck, Tag, Trash2, Upload, Wallet, WalletCards, X } from 'lucide-react';
import type { TFunction } from 'i18next';
import { useTranslation } from 'react-i18next';
import { CapabilityTabs } from './CapabilityTabs';
import { WorkbenchPageHeader } from './WorkbenchPageHeader';
import { AvaultAuthorizationNotice } from '../ui/avault-authorization-notice';
import { Badge } from '../ui/badge';
import { Button } from '../ui/button';
import { ConfirmDialog } from '../ui/confirm-dialog';
import { Popover, PopoverContent, PopoverTrigger } from '../ui/popover';
import { isHdWallet, useAccountName } from '@/lib/vaultHdAccounts';
import { isHdWalletBlocked, pruneHdWalletBlocks, unblockHdWallet } from '@/lib/vaultHdQuarantine';
import { AccountIndex, HdWalletBadges, VaultHdWalletDialog } from '../ui/vault-hd-wallet-detail';
import { VaultLockIndicator } from '../ui/vault-lock-indicator';
import { onPageReactivated } from '../../lib/pageActivity';
import { useLatestRef } from '../../lib/useLatestRef';
import { LazyDialogSlot } from '../ui/lazy-dialog-slot';
import { cn } from '../../lib/utils';
import { isSkillTag, partitionTags, skillName, toSkillTag } from '../../lib/vaultTags';
import { isVaultTotpField, vaultDefaultField, vaultFieldFingerprint, vaultFieldNames, vaultHasNamedFieldShape, vaultRecordName, vaultTotpFields } from '../../lib/vaultFields';
import { vaultErrorMessage } from '../../lib/vaultErrors';
import { matchesVaultQuery, vaultSearchTerms } from '../../lib/vaultSearch';
import { formatRelativeTime } from '../../lib/relativeTime';
import { useRouteSurfaceWindowEvent } from '../../lib/routeSurfaceActivity';
import { SearchBox } from '../ui/search-box';
import { InfoHint } from '../ui/info-hint';
import { Select } from '../ui/select';
import { SegmentedRadio } from '../ui/segmented';
import { VaultFilterTag, VaultRowTags, VaultTagDropdown } from './VaultListTags';
import { useIncrementalList } from './useIncrementalList';
import {
  useApi,
  type VaultAuditEvent,
  type VaultCapabilities,
  type VaultGrant,
  type VaultPasskeyKeySummary,
  type VaultPasskeyStatus,
  type VaultRequest,
  type VaultRevealContextResult,
  type VaultSecret,
  type VaultSourceSummary,
} from '../../context/ApiContext';
import { useToast } from '../../context/ToastContext';
import { KeyAddressList } from '../ui/btc-address-row';
import { VaultHandoffDone } from '../ui/vault-handoff-done';
import { VaultPendingRequests } from '../ui/vault-pending-requests';
import { VaultGeneratedOriginBadge } from '../ui/vault-generated-origin';
import { VaultEnvImportDialog } from '../ui/vault-env-import-dialog';
import { VaultOnePasswordConnectDialog } from '../ui/vault-onepassword-connect';
import { VaultOnePasswordDisconnectDialog } from '../ui/vault-onepassword-disconnect-dialog';
import { VaultOnePasswordEntryDialog } from '../ui/vault-onepassword-entry-dialog';
import { VaultOnePasswordAccount, VaultOnePasswordGroup } from '../ui/vault-onepassword-group';
import { VaultKeyNoticeBanner } from '../ui/vault-key-notice';
import { VaultSecretDialog } from '../ui/vault-secret-dialog';
import { VaultSettingsDialog } from '../ui/vault-settings-dialog';
import { VaultTotpRevealDialog } from '../ui/vault-totp-reveal-dialog';
import { VaultStandardRevealDialog, VaultStandardRevealSetupDialog } from '../ui/vault-standard-reveal-dialog';
import { VaultStandardUpgradeDialog } from '../ui/vault-standard-upgrade-dialog';
import { applyPasskeyChangedState, useProtectedVault, useVaultSandboxWarm } from '../../lib/useProtectedVault';
import {
  runTwoPasskeysSingleWindowFlow,
  type VaultSettingsInitialFlowOutcome,
} from '../../lib/vaultPasskeyChange';
import { isTwoPasskeysManagementEnabled } from '../../lib/vaultTwoPasskeysGate';
import {
  revealStandardSecret,
  type RevealedStandardField,
  type StandardRevealFailure,
} from '../../lib/vaultStandardReveal';
import {
  cancelStandardKeyUpgrade,
  stageStandardKeyUpgrade,
  upgradeStandardSecret,
  verifyAndCommitStandardKeyUpgrade,
  type StagedStandardKeyUpgrade,
  type StandardUpgradeFailure,
} from '../../lib/vaultStandardUpgrade';
import {
  openVaultsInBrowser,
  readDesktopVaultHandoff,
  readVaultBrowserStep,
  isVaultPasskeyFallback,
  useVaultPasskeyHandoff,
  vaultPasskeyNeedsBrowser,
  withoutVaultBrowserStep,
} from '../../lib/vaultBrowserHandoff';
import { isReviewableVaultRequest } from '../../lib/vaultPendingRequests';
import { isTemporaryVaultSecret } from '../../lib/vaultTemporary';
import {
  accountStateFromCode,
  displayVaultTitles,
  formatRetryUntil,
  isOnePasswordSecret,
  onePasswordAccountErrorMessage,
} from '../../lib/vaultOnePassword';
import { usePreparedRequest } from '../../lib/usePreparedRequest';
import { vaultEntryIssue } from '../../lib/vaultEntry';
import { VaultEntryNotice } from '../ui/vault-entry-notice';
import {
  getVaultSandboxClient,
  openVaultAuthorizationWindow,
  resetVaultSandboxClient,
  type VaultAuthorizationWindow,
} from '../../lib/vaultSandboxClient';
import { useVaultRequestRefresh } from '../../lib/useVaultRequestRefresh';
import {
  useInstanceAuthorization,
} from '../../context/InstanceAuthorizationContext';

const PENDING_REQUEST_EXPIRY_GRACE_MS = 100;
const TEMP_SECRET_EXPIRY_GRACE_MS = 150;
const SEARCH_URL_SETTLE_MS = 150;
const MAX_BROWSER_TIMEOUT_MS = 2_147_483_647;
// A reveal context stays valid for two minutes; the one an open row menu keeps ready for its click is
// at most half a minute old.
const PREPARED_REVEAL = { maxAgeMs: 30_000, refreshMs: 20_000, latestOnly: false };
const revealContextIssued = (reply: VaultRevealContextResult) => Boolean(reply?.ok && reply.context);
type RevealKey = { name: string; fields: string[]; version: string };
type RevealContexts = { ok: true; replies: VaultRevealContextResult[] } | { ok: false; failed: VaultRevealContextResult };
const revealContextsIssued = (reply: RevealContexts) => reply.ok;

const messageFromError = (t: TFunction, err: unknown) => vaultErrorMessage(t, err, err instanceof Error ? err.message : String(err));
/** All allowed proxy-fetch hosts on a secret (for the `proxy · <host> +N` badge). */
const proxyHosts = (s: VaultSecret): string[] => {
  const hosts = (s.policy as { allowed_hosts?: string[] })?.allowed_hosts;
  return Array.isArray(hosts) ? hosts : [];
};

const MemoVaultTagDropdown = memo(VaultTagDropdown);
const MemoVaultFilterTag = memo(VaultFilterTag);

const SearchHighlight = memo(function SearchHighlight({ text, terms }: { text: string; terms: string[] }) {
  const regex = useMemo(() => {
    if (!terms.length) return null;
    const escaped = [...terms].sort((a, b) => b.length - a.length).map((term) => term.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'));
    return new RegExp(`(${escaped.join('|')})`, 'ig');
  }, [terms]);
  if (!regex) return <>{text}</>;
  return <>{text.split(regex).map((part, index) =>
    index % 2 ? <mark key={index} className="rounded-sm bg-gold/20 text-inherit">{part}</mark> : part,
  )}</>;
});

// ui/design: vault/signing/capabilities
const SecretRow: React.FC<{
  secret: VaultSecret;
  terms: string[];
  now: number;
  selected: string[];
  onToggleTag: (tag: string) => void;
  onEdit: (secret: VaultSecret) => void;
  onDelete: (secret: VaultSecret) => void;
  /** Opens the secure window showing all or targeted fields of a protected static secret. */
  onReveal: (secret: VaultSecret, targetFields?: string[]) => void;
  /** Opens the Standard-tier owner view & copy flow (Passkey assertion -> in-memory sheet). */
  onRevealStandard: (secret: VaultSecret) => void;
  /** Opens the Standard-tier live 2FA code viewer for a TOTP field. */
  onViewTotp: (secret: VaultSecret, field: string) => void;
  /** Warms the sandbox client and single-field reveal context before a Protected 2FA chip click. */
  onPrepareTotpChip: (secret: VaultSecret, field: string) => void;
  /** Stops refreshing a chip's prepared reveal context once interaction leaves the chip. */
  onCancelTotpChipPrepare: (secretName: string, field: string) => void;
  /** Opens the Standard -> Protected conversion confirmation dialog (Owner only). */
  onUpgradeStandard: (secret: VaultSecret) => void;
  totpStandardSupported: boolean;
  totpProtectedSupported: boolean;
  isInstanceOwner: boolean;
  canManage: boolean;
  canUse: boolean;
  /** Opens a seed-phrase wallet's accounts. */
  onOpenWallet: (secret: VaultSecret) => void;
  menuOpen: boolean;
  onMenuOpenChange: (secretName: string, open: boolean) => void;
  /** The open menu's reveal context or sandbox client is not ready yet. */
  revealPreparing: boolean;
  /** Bumps when an in-app passkey step falls back to the browser hand-off so entryIssue recomputes. */
  passkeyHandoff: unknown;
}> = memo(function SecretRow({ secret: s, terms, now, selected, onToggleTag, onEdit, onDelete, onReveal, onRevealStandard, onViewTotp, onPrepareTotpChip, onCancelTotpChipPrepare, onUpgradeStandard, totpStandardSupported, totpProtectedSupported, isInstanceOwner, canManage, canUse, onOpenWallet, menuOpen, onMenuOpenChange, revealPreparing, passkeyHandoff: _passkeyHandoff }) {
  const { t } = useTranslation();
  const setMenuOpen = useCallback((open: boolean) => onMenuOpenChange(s.name, open), [onMenuOpenChange, s.name]);
  const isKeypair = s.kind === 'keypair';
  const isWallet = isHdWallet(s);
  // A wallet whose post-save address check failed stays blocked here until it is deleted.
  const walletBlocked = isWallet && isHdWalletBlocked(s.name);
  const accountName = useAccountName();
  const isTemporary = isTemporaryVaultSecret(s);
  const tempRemaining = isTemporary && s.expires_at ? remaining(s.expires_at, now) : null;
  const isProtected = !isTemporary && s.protection === 'protected';
  // Reveal is only meaningful for a protected static secret: its plaintext lives sealed and can be
  // shown in-sandbox. Standard values aren't sandbox-sealed, and a keypair has no plaintext value.
  // Temporary secrets never offer reveal or edit.
  const canReveal = canUse && isProtected && !isKeypair && !isTemporary;
  const canEdit = canManage && !isTemporary;
  const fields = vaultFieldNames(s);
  const defaultField = vaultDefaultField(s);
  const hosts = proxyHosts(s);
  const totpFields = isKeypair || isTemporary ? [] : vaultTotpFields(s);
  const nonTotpFields = isKeypair || isTemporary ? [] : fields.filter((field) => !isVaultTotpField(s, field));
  const canRevealStandard = canManage && !isProtected && !isKeypair && !isTemporary && nonTotpFields.length > 0;
  const showUpgradeEntry = isInstanceOwner && !isProtected;
  const isExternalOrMpcSigner =
    isKeypair &&
    s.signer_kind != null &&
    s.signer_kind !== 'local' &&
    s.signer_kind !== 'hd-seed';
  const hasCorruptHdAccounts = isWallet && (!Array.isArray(s.accounts) || s.accounts.length === 0);
  const upgradeRefusedReason = !showUpgradeEntry
    ? null
    : isTemporary
      ? t('vaults.standardUpgrade.refusedTemporary')
      : isExternalOrMpcSigner
        ? t('vaults.standardUpgrade.refusedExternal')
        : walletBlocked || hasCorruptHdAccounts
          ? t('vaults.standardUpgrade.refusedBlocked')
          : null;
  const canUpgradeStandard = showUpgradeEntry && upgradeRefusedReason === null;
  const totpSupported = isProtected ? totpProtectedSupported : totpStandardSupported;
  const canViewStandardTotp = canUse && !isProtected && totpStandardSupported && totpFields.length > 0;
  const canViewProtectedTotp = canReveal && totpProtectedSupported && totpFields.length > 0;
  const showProtectedViewValue = canReveal && (nonTotpFields.length > 0 || !canViewProtectedTotp);
  // The sandbox reveal/upgrade needs its authorization window; a desktop app that cannot host it sends it to the browser.
  const entryIssue = (canReveal || canRevealStandard || canUpgradeStandard) ? vaultEntryIssue() : null;
  const revealInBrowser = entryIssue === 'desktop';
  const revealBlocked = !!entryIssue && !revealInBrowser;
  const hasMenu = canManage || canReveal || canRevealStandard || canViewStandardTotp || showUpgradeEntry;
  const canPrepareProtectedTotpChip = canReveal && !revealInBrowser && !revealBlocked;
  const prepareTotpChipProps = (field: string) =>
    canPrepareProtectedTotpChip
      ? {
          onPointerEnter: () => onPrepareTotpChip(s, field),
          onFocus: () => onPrepareTotpChip(s, field),
          onPointerDown: () => onPrepareTotpChip(s, field),
          onPointerLeave: (event: React.PointerEvent<HTMLButtonElement>) => {
            if (document.activeElement !== event.currentTarget) onCancelTotpChipPrepare(s.name, field);
          },
          onBlur: () => onCancelTotpChipPrepare(s.name, field),
        }
      : undefined;
  const handleTotpChip = (field: string) => {
    if (isProtected) {
      if (revealInBrowser) {
        openVaultsInBrowser({ kind: 'reveal', secretName: s.name });
      } else if (revealBlocked) {
        // Open the row menu so VaultEntryNotice explains why Passkey reveal is unavailable here.
        setMenuOpen(true);
      } else {
        onReveal(s, [field]);
      }
    } else {
      onViewTotp(s, field);
    }
  };
  return (
    <li className="flex flex-wrap items-center gap-x-3.5 gap-y-2 rounded-xl border border-edge bg-surface px-4 py-3 md:flex-nowrap shadow-elevation-0">
      <div
        className={`flex size-9 shrink-0 items-center justify-center rounded-lg ${
          isKeypair ? 'bg-violet/10 text-violet-ink' : 'bg-accent/10 text-accent-ink'
        }`}
      >
        {isWallet ? <WalletCards className="size-4" /> : isKeypair ? <Wallet className="size-4" /> : <KeyRound className="size-4" />}
      </div>
      <div className="flex min-w-0 flex-1 flex-col gap-1">
        <div className="flex flex-wrap items-center gap-2">
          <span className="truncate font-mono text-sm font-semibold"><SearchHighlight text={s.name} terms={terms} /></span>
          {isTemporary ? (
            <>
              <Badge variant="secondary">{t('vaults.temp.badge')}</Badge>
              {tempRemaining && !tempRemaining.expired ? (
                <TemporaryCountdownChip
                  h={tempRemaining.h}
                  m={tempRemaining.m}
                  s={tempRemaining.s}
                  urgent={tempRemaining.urgent}
                />
              ) : null}
            </>
          ) : isWallet ? <HdWalletBadges count={s.accounts?.length ?? 0} protectedWallet={isProtected} /> : isProtected ? (
            <Badge variant="warning">{t('vaults.protected')}</Badge>
          ) : (
            <Badge variant="secondary">{t('vaults.standard')}</Badge>
          )}
          {isKeypair && !isWallet ? (
            <Badge variant="outline" className="border-violet/40 bg-violet-soft text-violet-ink">
              <Wallet className="size-3" />
              {t('vaults.signing')}
            </Badge>
          ) : null}
          <VaultGeneratedOriginBadge secret={s} />
        </div>
        <span className="truncate text-xs text-muted">
          {s.description ? <><SearchHighlight text={s.description} terms={terms} /> · </> : null}
          {s.last_used_at ? <>{t('vaults.used', { count: s.use_count })} · {formatRelativeTime(s.last_used_at, t, now, { alwaysRelative: true })}</> : t('vaults.neverUsed')}
        </span>
        {s.fields_state === 'corrupt' ? (
          <span role="alert" className="text-xs text-destructive-ink">{t('errors.fields_corrupt')}</span>
        ) : null}
        {walletBlocked ? (
          <span role="alert" className="mt-1 text-xs font-semibold text-destructive-ink">{t(isProtected ? 'vaults.hd.protected.blocked' : 'vaults.hd.blocked')}</span>
        ) : isWallet ? (
          // A wallet's accounts at a glance; their addresses are one click away, in the accounts dialog.
          <div className="mt-1 flex flex-wrap items-center gap-1.5">
            {[...(s.accounts ?? [])].sort((a, b) => a.account - b.account).map((account) => (
              <span key={account.account} className="inline-flex items-center gap-1.5 rounded-lg border border-edge bg-field py-0.5 pl-0.5 pr-2 text-[12px] text-foreground">
                <AccountIndex index={account.account} />
                {accountName(account)}
              </span>
            ))}
            <Button type="button" variant="secondary" size="xs" onClick={() => onOpenWallet(s)}>
              {t('vaults.hd.wallet.open')}
              <ChevronRight className="size-3.5" />
            </Button>
          </div>
        ) : isKeypair && s.signing_addresses ? <KeyAddressList addresses={s.signing_addresses} types={s.bitcoin_address_types} className="mt-1" /> : null}
        {!isKeypair && vaultHasNamedFieldShape(s) ? (
          <div className="flex flex-wrap gap-1">
            {fields.map((field) => {
              const isDefault = field === defaultField;
              if (isVaultTotpField(s, field) && !isTemporary && totpSupported) {
                if (!canUse) {
                  return (
                    <Badge key={field} variant="info" className="gap-1 font-mono">
                      <Clock className="size-3" />
                      {field}
                    </Badge>
                  );
                }
                return (
                  <button
                    key={field}
                    type="button"
                    {...prepareTotpChipProps(field)}
                    onClick={() => handleTotpChip(field)}
                    aria-label={t(isProtected ? 'vaults.totp.chipAriaProtected' : 'vaults.totp.chipAria', { name: s.name, field })}
                    className="inline-flex cursor-pointer items-center gap-1 rounded-full border border-cyan/50 bg-cyan-soft px-2.5 py-0.5 font-mono text-2xs font-semibold text-cyan-ink transition-colors hover:border-cyan hover:bg-cyan/20 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                  >
                    <Clock className="size-3" />
                    {field}
                    <ChevronRight className="size-3 opacity-75" />
                  </button>
                );
              }
              return (
                <Badge key={field} variant="outline" className="font-mono">
                  {field}{isDefault ? ` · ${t('vaults.fields.default')}` : ''}
                </Badge>
              );
            })}
          </div>
        ) : !isKeypair && !isTemporary && totpSupported && totpFields.length > 0 ? (
          <div className="flex flex-wrap gap-1">
            {canUse ? (
              <button
                type="button"
                {...prepareTotpChipProps(totpFields[0])}
                onClick={() => handleTotpChip(totpFields[0])}
                aria-label={t(isProtected ? 'vaults.totp.chipAriaProtectedSingle' : 'vaults.totp.chipAriaSingle', { name: s.name })}
                className="inline-flex cursor-pointer items-center gap-1 rounded-full border border-cyan/50 bg-cyan-soft px-2.5 py-0.5 font-mono text-2xs font-semibold text-cyan-ink transition-colors hover:border-cyan hover:bg-cyan/20 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              >
                <Clock className="size-3" />
                {t('vaults.totp.chipSingleLabel')}
                <ChevronRight className="size-3 opacity-75" />
              </button>
            ) : (
              <Badge variant="info" className="gap-1 font-mono">
                <Clock className="size-3" />
                {t('vaults.totp.chipSingleLabel')}
              </Badge>
            )}
          </div>
        ) : null}
        {isProtected && Boolean(s.wal_cleanup_pending) ? (
          <span className="text-xs text-muted">{t('vaults.standardUpgrade.walCleanupRowStatus')}</span>
        ) : null}
      </div>
      <div className="order-last flex w-full min-w-0 flex-wrap items-center gap-1.5 md:order-none md:w-auto md:max-w-sm md:flex-col md:items-end">
        <VaultRowTags secret={s} selected={selected} onToggle={onToggleTag} />
        {hosts.length > 0 ? (
          <Badge variant="info" className="max-w-full" title={hosts.join(', ')}>
            <span className="truncate">{t('vaults.proxyHost', { host: hosts[0] })}</span>
            {hosts.length > 1 ? ` +${hosts.length - 1}` : ''}
          </Badge>
        ) : null}
      </div>
      {hasMenu ? <div className="shrink-0">
        <Popover open={menuOpen} onOpenChange={setMenuOpen}>
          <PopoverTrigger asChild>
            <Button variant="ghost" size="icon" aria-label={t('vaults.rowActions')} aria-haspopup="menu">
              <MoreHorizontal className="size-4" />
            </Button>
          </PopoverTrigger>
          <PopoverContent align="end" className={cn(revealBlocked ? 'w-80 max-w-[calc(100vw-2rem)]' : upgradeRefusedReason ? 'w-64 max-w-[calc(100vw-2rem)]' : 'w-52', 'max-h-[var(--radix-popover-content-available-height)] overflow-y-auto p-1')} role="menu">
            {revealBlocked && <VaultEntryNotice issue={entryIssue} />}
            {(showProtectedViewValue || canRevealStandard) && revealInBrowser ? (
              <button
                type="button"
                role="menuitem"
                onClick={() => {
                  setMenuOpen(false);
                  openVaultsInBrowser({ kind: 'reveal', secretName: s.name });
                }}
                className="flex w-full items-center gap-2 rounded-md px-2.5 py-2 text-left text-sm text-foreground transition-colors hover:bg-wash"
              >
                <ExternalLink className="size-4 text-muted" />
                {t('vaults.reveal.viewInBrowser')}
              </button>
            ) : showProtectedViewValue ? (
              // One entry for the whole secret (owner, 2026-11-16): the secure window shows every field,
              // each with its own Show and Copy. No value, masked or not, is ever drawn on this page.
              <button
                type="button"
                role="menuitem"
                disabled={revealPreparing || revealBlocked}
                onClick={() => {
                  setMenuOpen(false);
                  onReveal(s);
                }}
                className="flex w-full items-center gap-2 rounded-md px-2.5 py-2 text-left text-sm text-foreground transition-colors hover:bg-wash disabled:cursor-default disabled:opacity-50 disabled:hover:bg-transparent"
              >
                {revealPreparing ? <Loader2 className="size-4 animate-spin text-muted" /> : <Eye className="size-4 text-muted" />}
                {t('vaults.reveal.view')}
              </button>
            ) : canRevealStandard ? (
              <button
                type="button"
                role="menuitem"
                disabled={revealPreparing || revealBlocked}
                onClick={() => {
                  setMenuOpen(false);
                  onRevealStandard(s);
                }}
                className="flex w-full items-center gap-2 rounded-md px-2.5 py-2 text-left text-sm text-foreground transition-colors hover:bg-wash disabled:cursor-default disabled:opacity-50 disabled:hover:bg-transparent"
              >
                {revealPreparing ? <Loader2 className="size-4 animate-spin text-muted" /> : <Eye className="size-4 text-muted" />}
                {t('vaults.standardReveal.menuAction')}
              </button>
            ) : null}
            {canViewProtectedTotp ? (
              revealInBrowser ? (
                !showProtectedViewValue ? (
                  <button
                    type="button"
                    role="menuitem"
                    onClick={() => {
                      setMenuOpen(false);
                      openVaultsInBrowser({ kind: 'reveal', secretName: s.name });
                    }}
                    className="flex w-full items-center gap-2 rounded-md px-2.5 py-2 text-left text-sm text-foreground transition-colors hover:bg-wash"
                  >
                    <ExternalLink className="size-4 text-muted" />
                    {t('vaults.totp.menuViewInBrowser')}
                  </button>
                ) : null
              ) : (
                <button
                  type="button"
                  role="menuitem"
                  disabled={revealPreparing || revealBlocked}
                  onClick={() => {
                    setMenuOpen(false);
                    onReveal(s, totpFields);
                  }}
                  className="flex w-full items-center gap-2 rounded-md px-2.5 py-2 text-left text-sm font-medium text-foreground transition-colors hover:bg-wash disabled:cursor-default disabled:opacity-50 disabled:hover:bg-transparent"
                >
                  {revealPreparing ? <Loader2 className="size-4 animate-spin text-muted" /> : <Clock className="size-4 text-mint-ink" />}
                  {t('vaults.totp.menuView')}
                </button>
              )
            ) : null}
            {canViewStandardTotp ? (
              <button
                type="button"
                role="menuitem"
                onClick={() => {
                  setMenuOpen(false);
                  onViewTotp(s, totpFields[0]);
                }}
                className="flex w-full items-center gap-2 rounded-md px-2.5 py-2 text-left text-sm font-medium text-foreground transition-colors hover:bg-wash"
              >
                <Clock className="size-4 text-mint-ink" />
                {t('vaults.totp.menuView')}
              </button>
            ) : null}
            {canUpgradeStandard ? (
              <button
                type="button"
                role="menuitem"
                disabled={revealBlocked}
                onClick={() => {
                  setMenuOpen(false);
                  onUpgradeStandard(s);
                }}
                className="flex w-full items-center gap-2 rounded-md px-2.5 py-2 text-left text-sm text-foreground transition-colors hover:bg-wash disabled:cursor-default disabled:opacity-50 disabled:hover:bg-transparent"
              >
                {revealInBrowser ? <ExternalLink className="size-4 text-muted" /> : <ShieldCheck className="size-4 text-gold-ink" />}
                {revealInBrowser ? t('vaults.standardUpgrade.menuActionInBrowser') : t('vaults.standardUpgrade.menuAction')}
              </button>
            ) : upgradeRefusedReason ? (
              <div className="px-2.5 py-1.5">
                <div
                  role="menuitem"
                  aria-disabled="true"
                  className="flex items-center gap-2 text-sm text-muted opacity-60"
                >
                  <ShieldCheck className="size-4 shrink-0" />
                  {t('vaults.standardUpgrade.menuAction')}
                </div>
                <p className="mt-1 pl-6 text-[11px] leading-snug text-muted">{upgradeRefusedReason}</p>
              </div>
            ) : null}
            {canManage && (canReveal || canRevealStandard || canViewStandardTotp || showUpgradeEntry) ? <div className="my-1 h-px bg-border" /> : null}
            {canManage ? <>
            {canEdit ? (
              <button
                type="button"
                role="menuitem"
                onClick={() => {
                  setMenuOpen(false);
                  onEdit(s);
                }}
                className="flex w-full items-center gap-2 rounded-md px-2.5 py-2 text-left text-sm text-foreground transition-colors hover:bg-wash"
              >
                <Pencil className="size-4 text-muted" />
                {t('vaults.editSecret')}
              </button>
            ) : null}
            <button
              type="button"
              role="menuitem"
              onClick={() => {
                setMenuOpen(false);
                onDelete(s);
              }}
              className="flex w-full items-center gap-2 rounded-md px-2.5 py-2 text-left text-sm text-destructive-ink transition-colors hover:bg-destructive/10"
            >
              <Trash2 className="size-4" />
              {isTemporary ? t('vaults.temp.deleteNow') : t('vaults.delete')}
            </button>
            </> : null}
          </PopoverContent>
        </Popover>
      </div> : null}
    </li>
  );
});

/** Break a grant's time-to-expiry into parts; the units are localized in the row. */
function remaining(expiresAt: string, now: number): { h: number; m: number; s: number; expired: boolean; urgent: boolean } {
  const end = Date.parse(expiresAt);
  const secs = Math.floor((end - now) / 1000);
  if (Number.isNaN(end) || secs <= 0) return { h: 0, m: 0, s: 0, expired: true, urgent: true };
  return { h: Math.floor(secs / 3600), m: Math.floor((secs % 3600) / 60), s: secs % 60, expired: false, urgent: secs <= 60 };
}

function isExpired(expiresAt: string, now: number): boolean {
  const end = Date.parse(expiresAt);
  return !Number.isNaN(end) && end <= now;
}

function isExpiredTemporarySecret(secret: VaultSecret, now: number): boolean {
  return isTemporaryVaultSecret(secret) && Boolean(secret.expires_at) && isExpired(secret.expires_at!, now);
}

function earliestTemporarySecretExpiry(secrets: VaultSecret[]): number | null {
  let earliest: number | null = null;
  for (const secret of secrets) {
    if (!isTemporaryVaultSecret(secret) || !secret.expires_at) continue;
    const expiresAt = Date.parse(secret.expires_at);
    if (Number.isNaN(expiresAt)) continue;
    earliest = earliest == null ? expiresAt : Math.min(earliest, expiresAt);
  }
  return earliest;
}

function earliestRequestExpiry(requests: VaultRequest[]): number | null {
  let earliest: number | null = null;
  for (const request of requests) {
    if (!request.expires_at) continue;
    const expiresAt = Date.parse(request.expires_at);
    if (Number.isNaN(expiresAt)) continue;
    earliest = earliest == null ? expiresAt : Math.min(earliest, expiresAt);
  }
  return earliest;
}

/** A list that could not be read says so, and says nothing of how much is in it. */
function ReadFailed({ older, busy = false, onRetry }: { older: boolean; busy?: boolean; onRetry: () => void }) {
  const { t } = useTranslation();
  return (
    <div
      role="alert"
      className="flex items-center justify-between gap-3 rounded-xl border border-dashed border-border-strong px-4 py-4 text-sm leading-relaxed text-muted"
    >
      <span>{t(older ? 'waits.loadError' : 'waits.loadErrorInitial')}</span>
      <Button type="button" variant="secondary" size="xs" disabled={busy} onClick={onRetry}>{t('common.retry')}</Button>
    </div>
  );
}

/** Compact mm:ss / h:mm:ss countdown for a grant chip (ui/design: vault/page/default shows `12:34`). */
function chipCountdown(rem: { h: number; m: number; s: number }): string {
  const pad = (n: number) => n.toString().padStart(2, '0');
  return rem.h > 0 ? `${rem.h}:${pad(rem.m)}:${pad(rem.s)}` : `${pad(rem.m)}:${pad(rem.s)}`;
}

/** Countdown chip on a temporary secret row, styled after GrantChip (ui/design: vault/temporary-secret/list). */
const TemporaryCountdownChip: React.FC<{ h: number; m: number; s: number; urgent: boolean }> = memo(
  function TemporaryCountdownChip({ h, m, s, urgent }) {
    const { t } = useTranslation();
    const countdown = chipCountdown({ h, m, s });
    const parts = t('vaults.temp.deletesIn', { time: '\u0000' }).split('\u0000');
    const timeNode = (
      <span className={cn('font-mono font-semibold tabular-nums', urgent && 'text-gold-ink')}>
        {countdown}
      </span>
    );
    return (
      <span className="inline-flex items-center gap-1.5 whitespace-nowrap rounded-full border border-mint/40 bg-mint-soft px-2.5 py-0.5 text-[11px] font-medium text-mint-ink">
        <Clock className="size-3 shrink-0" />
        <span>
          {parts.length === 2 ? <>{parts[0]}{timeNode}{parts[1]}</> : t('vaults.temp.deletesIn', { time: countdown })}
        </span>
      </span>
    );
  },
);

/**
 * Icon + labels for an active grant. Builds from EVERY populated `source_selector` bucket
 * (skills, tags, explicit env), so a mixed grant (e.g. same skill but a different `--tag`
 * or `--env`) stays distinguishable and revoke targets the right access. Returns a compact
 * `label` (truncated for the chip) and a `full` form (every token) for the tooltip and the
 * revoke confirmation.
 */
function describeGrant(g: VaultGrant, t: TFunction): { Icon: typeof KeyRound; label: string; full: string } {
  const compact = (tokens: string[]): string =>
    tokens.length > 2 ? t('vaults.grants.moreLabel', { names: tokens.slice(0, 2).join(', '), extra: tokens.length - 2 }) : tokens.join(', ');

  const selector = g.source_selector ?? {};
  const { tags, skills } = partitionTags(selector.tags);
  const env = [
    ...(selector.env ?? []),
    ...(selector.env_from ?? []).map((name) => t('vaults.approval.sourceEnvFrom', { name })),
  ];
  const tokens = [...skills, ...tags, ...env];
  if (tokens.length) {
    // Icon reflects the primary bucket, but the label spans all of them.
    const Icon = skills.length ? Puzzle : tags.length ? Tag : KeyRound;
    return { Icon, label: compact(tokens), full: tokens.join(', ') };
  }
  const names = g.member_snapshot ?? [];
  if (names.length) return { Icon: KeyRound, label: compact(names), full: names.join(', ') };
  const count = t('vaults.grants.secretCount', { count: g.member_count || 0 });
  return { Icon: KeyRound, label: count, full: count };
}

/**
 * Active-grant chip (ui/design: vault/page/default, the active grants row): a compact mint pill describing
 * how the protected set was selected (explicit secrets, a tag, or a skill), a live countdown,
 * and an inline × to revoke. A grant is a fixed protected set keyed by grant_id — the chip
 * summarizes its `source_selector`, never a group.
 */
// ``onRevoke`` is omitted when the current runtime policy withholds revocation,
// which renders the chip read-only.
const GrantChip: React.FC<{ grant: VaultGrant; now: number; onRevoke?: (grant: VaultGrant) => void }> = memo(
  function GrantChip({ grant: g, now, onRevoke }) {
    const { t } = useTranslation();
    const rem = remaining(g.expires_at, now);
    const { Icon, label, full } = useMemo(() => describeGrant(g, t), [g, t]);
    // Tooltip carries the full selector plus the covered secret names, so a truncated label
    // never hides which grant this is.
    const tip = [full, g.member_snapshot?.length ? g.member_snapshot.join(', ') : '']
      .filter(Boolean)
      .join(' · ');
    return (
      <span
        className="inline-flex items-center gap-2 rounded-full border border-mint/40 bg-mint-soft py-1 pl-2.5 pr-1.5 text-xs text-mint-ink"
        title={tip || undefined}
      >
        <Icon className="size-3.5 shrink-0" />
        <span className="font-medium">{label}</span>
        <span
          className="flex shrink-0"
          title={g.session_id ? t('vaults.grants.session.bound') : t('vaults.grants.session.any')}
        >
          {g.session_id ? <Link2 className="size-3 opacity-70" /> : <Globe className="size-3 opacity-70" />}
        </span>
        <span className={cn('font-mono tabular-nums', rem.urgent ? 'text-gold-ink' : 'text-mint-ink/80')}>
          {rem.expired ? t('vaults.grants.expired') : chipCountdown(rem)}
        </span>
        {onRevoke ? (
          <button
            type="button"
            onClick={() => onRevoke(g)}
            aria-label={t('vaults.grants.revoke')}
            className="flex size-4 items-center justify-center rounded-full text-mint-ink/70 transition-colors hover:bg-mint/15 hover:text-mint-ink"
          >
            <X className="size-3" />
          </button>
        ) : null}
      </span>
    );
  },
);

/**
 * Pending approvals strip for the hub: lists requests an agent is waiting on, follows Vault events
 * with disconnected polling as a fallback, and hands the rows and their dialogs to
 * {@link VaultPendingRequests}. Best-effort — a requests fetch failure must not surface an error or
 * blank the rest of the hub.
 */
const PendingRequestsSection: React.FC<{
  onResolved: (requestId: string) => void;
  focusRequestId?: string | null;
  /** Open a focused provision request on the Protected tier (the desktop app's handoff). */
  focusStartProtected?: boolean;
  onFocusRequestOpened?: () => void;
}> = memo(function PendingRequestsSection({ onResolved, focusRequestId, focusStartProtected = false, onFocusRequestOpened }) {
  const api = useApi();
  const [requests, setRequests] = useState<VaultRequest[]>([]);

  const load = useCallback(async () => {
    try {
      // Best-effort with suppressed errors so an older backend without the route
      // does not spam global toasts while fallback polling is active.
      const res = await api.getVaultRequests({ status: 'pending' }, { handleError: false });
      setRequests((res.requests ?? []).filter(isReviewableVaultRequest));
    } catch {
      // Keep the last successful snapshot. A transient poll failure should not
      // unmount an active approval/provision dialog for a still-pending request.
    }
  }, [api]);

  useVaultRequestRefresh(load);

  useEffect(() => {
    const expiresAt = earliestRequestExpiry(requests);
    if (expiresAt == null) return;
    const delay = Math.min(
      Math.max(0, expiresAt - Date.now() + PENDING_REQUEST_EXPIRY_GRACE_MS),
      MAX_BROWSER_TIMEOUT_MS,
    );
    const timer = window.setTimeout(() => {
      void load();
    }, delay);
    return () => window.clearTimeout(timer);
  }, [requests, load]);

  // Drop the row immediately so it doesn't linger behind the poll; the next load
  // reconciles against the server.
  const onSettled = useCallback((requestId: string) => {
    setRequests((prev) => prev.filter((r) => r.id !== requestId));
    void load();
    onResolved(requestId);
  }, [load, onResolved]);

  return (
    <VaultPendingRequests
      surface="vaults"
      requests={requests}
      onSettled={onSettled}
      focusRequestId={focusRequestId}
      focusStartProtected={focusStartProtected}
      onFocusRequestOpened={onFocusRequestOpened}
    />
  );
});

const QUICK_FILTERS = ['all', 'protected', 'signing', 'unused'] as const;
// Most recent activity first is the default (owner decision, 2026-11-12): last used, or added when never used.
const SORT_ORDERS = ['recent', 'name', 'added'] as const;
const DEFAULT_SORT = 'recent';
const timestamp = (value: string | null) => value ? Date.parse(value) || 0 : 0;

/** A Protected key was asked to sign only a digest, so nobody could see what it was: the history says so for good. */
function signedUnread(event: VaultAuditEvent): boolean {
  try {
    return JSON.parse(event.delivery ?? 'null')?.review_mode === 'digest_only';
  } catch {
    return false;
  }
}

export const VaultsPage: React.FC = () => {
  const { t, i18n } = useTranslation();
  const api = useApi();
  const { showToast } = useToast();
  const vault = useProtectedVault();
  // Rows read the entry issue as they render; this re-renders them when an in-app passkey step
  // fails and the desktop app moves to the browser hand-off.
  const passkeyHandoff = useVaultPasskeyHandoff();
  const { capabilities } = useInstanceAuthorization();
  const isInstanceOwner = capabilities.is_instance_owner === true;
  const canManageVaultSecrets = capabilities.can_manage_instance;
  const canManageVaultSecretsRef = useLatestRef(canManageVaultSecrets);
  const canUseVaultSecrets = capabilities.can_use_vault_secrets;
  const canReadVaultState = canUseVaultSecrets;
  const [searchParams, setSearchParams] = useSearchParams();
  const [secrets, setSecrets] = useState<VaultSecret[]>([]);
  const [sources, setSources] = useState<VaultSourceSummary[]>([]);
  const [sourcesFetchedAt, setSourcesFetchedAt] = useState<number>(() => Date.now());
  const sourcesRef = useLatestRef(sources);
  // Only a list that was read can be empty: until then the page says neither how many secrets there are nor "none".
  const [listed, setListed] = useState(false);
  const [listFailed, setListFailed] = useState(false);
  const [vaultCapabilities, setVaultCapabilities] = useState<VaultCapabilities>({});
  const vaultCapabilitiesRef = useLatestRef(vaultCapabilities);
  const [syncingSources, setSyncingSources] = useState(false);
  const canManageOnePassword = vaultCapabilities.onepassword_manage === true;
  const canConnectOnePassword = vaultCapabilities.onepassword === true && canManageOnePassword;
  // Keep each dialog's payload in state while its close animation finishes (open -> false);
  // bump `seq` on each new open so reopening the same source/entry starts fresh.
  const opDialogSeqRef = useRef(0);
  const opReturnFocusRef = useRef<HTMLButtonElement | null>(null);
  const onOpDialogCloseAutoFocus = useCallback((event: Event) => {
    const trigger = opReturnFocusRef.current;
    opReturnFocusRef.current = null;
    if (trigger?.isConnected) {
      event.preventDefault();
      trigger.focus({ preventScroll: true });
    }
  }, []);
  const [opReplaceDialog, setOpReplaceDialog] = useState<{ open: boolean; seq: number; sourceId: string } | null>(null);
  const [opDisconnectDialog, setOpDisconnectDialog] = useState<{ open: boolean; sourceId: string; vaults: string[] } | null>(null);
  const [opEntryDialog, setOpEntryDialog] = useState<{ open: boolean; seq: number; secret: VaultSecret; vaultTitle: string } | null>(null);
  const secretsByName = useMemo(() => {
    const map = new Map<string, VaultSecret>();
    for (const secret of secrets) map.set(secret.name, secret);
    return map;
  }, [secrets]);
  // The seed-phrase wallet whose accounts dialog is open, by name: it shows the listed secret, so an
  // account change the server answers with replaces the row and the dialog together.
  const [walletName, setWalletName] = useState<string | null>(null);
  const openWallet = walletName ? secretsByName.get(walletName) ?? null : null;
  const [grants, setGrants] = useState<VaultGrant[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // The Add dialog while open: a new secret, or one resumed from the desktop app's handoff.
  const [adding, setAdding] = useState<{ name?: string; startProtected: boolean; desktopHandoff?: boolean } | null>(null);
  const [importing, setImporting] = useState<{ startProtected?: boolean; desktopHandoff?: boolean } | null>(null);
  const [totpTarget, setTotpTarget] = useState<{ secretName: string; field: string } | null>(null);
  const [showSettings, setShowSettings] = useState(false);
  const [settingsFlowOutcome, setSettingsFlowOutcome] = useState<VaultSettingsInitialFlowOutcome | null>(null);
  const flowOutcomeSeqRef = useRef(0);
  const [passkeyStatusOverride, setPasskeyStatusOverride] = useState<VaultPasskeyStatus | null | undefined>(undefined);
  const [bannerFlowBusy, setBannerFlowBusy] = useState(false);
  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);
  const [showAudit, setShowAudit] = useState(false);
  const [audit, setAudit] = useState<VaultAuditEvent[] | null>(null);
  const [auditFailed, setAuditFailed] = useState(false);
  // URL state has one owner; handoff and unrelated parameters are never rebuilt from scratch.
  const urlQuery = searchParams.get('q') ?? '';
  const [query, setQuery] = useState(urlQuery);
  const urlSyncTimerRef = useRef<number | undefined>(undefined);
  const desiredQueryRef = useRef(urlQuery);
  const pendingUrlWritesRef = useRef<string[]>([]);
  const activeTags = useMemo(() => [...new Set(searchParams.getAll('tag').filter(Boolean))], [searchParams]);
  const activeSkills = useMemo(() => [...new Set(searchParams.getAll('skill').filter(Boolean))], [searchParams]);
  const quick = QUICK_FILTERS.find((value) => value === searchParams.get('filter')) ?? 'all';
  const sort = SORT_ORDERS.find((value) => value === searchParams.get('sort')) ?? DEFAULT_SORT;
  const searchRef = useRef<HTMLInputElement>(null);
  // Last revealed/edited/created/imported secret name so the progressive slice always
  // expands to include it (even for Editors on ?edit= or after save/create/import).
  const [pinnedSecretName, setPinnedSecretName] = useState<string | null>(null);
  const updateView = useCallback((changes: Record<string, string[]>) => {
    setPinnedSecretName(null);
    setSearchParams((prev) => {
      const next = new URLSearchParams(prev);
      for (const [key, values] of Object.entries(changes)) {
        next.delete(key);
        for (const value of values) if (value) next.append(key, value);
      }
      return next;
    }, { replace: true });
  }, [setSearchParams]);
  const cancelUrlSync = useCallback(() => {
    window.clearTimeout(urlSyncTimerRef.current);
    urlSyncTimerRef.current = undefined;
  }, []);
  const syncQueryToUrl = useCallback((next: string) => {
    cancelUrlSync();
    setSearchParams((prev) => {
      if ((prev.get('q') ?? '') === next) return prev;
      if (pendingUrlWritesRef.current.at(-1) !== next) pendingUrlWritesRef.current.push(next);
      const updated = new URLSearchParams(prev);
      if (next) updated.set('q', next);
      else updated.delete('q');
      return updated;
    }, { replace: true });
  }, [cancelUrlSync, setSearchParams]);
  const scheduleUrlSync = useCallback((next: string) => {
    cancelUrlSync();
    urlSyncTimerRef.current = window.setTimeout(() => {
      urlSyncTimerRef.current = undefined;
      syncQueryToUrl(next);
    }, SEARCH_URL_SETTLE_MS);
  }, [cancelUrlSync, syncQueryToUrl]);
  useEffect(() => cancelUrlSync, [cancelUrlSync]);
  useEffect(() => {
    const pending = pendingUrlWritesRef.current;
    const matched = pending.indexOf(urlQuery);
    if (matched >= 0) {
      pending.splice(0, matched + 1);
      return;
    }
    if (urlQuery === desiredQueryRef.current) {
      pending.length = 0;
      return;
    }
    cancelUrlSync();
    pending.length = 0;
    desiredQueryRef.current = urlQuery;
    setQuery(urlQuery);
  }, [urlQuery, cancelUrlSync]);
  const handleQueryChange = useCallback((next: string) => {
    setPinnedSecretName(null);
    setQuery(next);
    desiredQueryRef.current = next;
    scheduleUrlSync(next);
  }, [scheduleUrlSync]);
  const clearSearch = useCallback(() => {
    setPinnedSecretName(null);
    desiredQueryRef.current = '';
    setQuery('');
    syncQueryToUrl('');
  }, [syncQueryToUrl]);
  useRouteSurfaceWindowEvent('keydown', (event) => {
    const target = document.activeElement;
    const editing = target instanceof HTMLElement && (target.matches('input, textarea, select') || target.isContentEditable || target.closest('[contenteditable]:not([contenteditable="false"])'));
    if (event.key === '/' && !editing && !event.defaultPrevented && !event.ctrlKey && !event.metaKey && !event.altKey) {
      event.preventDefault();
      searchRef.current?.focus();
    }
  });
  const [now, setNow] = useState(() => Date.now());
  const [eventBridgeConnected, setEventBridgeConnected] = useState(false);
  // A request linked from IM, or a step the desktop app handed to this browser (`openVaultsInBrowser`),
  // resumed below; each drops the step from the URL once resumed so a reload doesn't resume it again.
  const step = useMemo(() => readVaultBrowserStep(searchParams), [searchParams]);
  // The step the desktop app handed to this tab, read once on arrival: the URL drops it once resumed.
  const [desktopHandoff] = useState(() => readDesktopVaultHandoff(searchParams));
  const [desktopHandoffDone, setDesktopHandoffDone] = useState(false);
  const handoffRequestId = desktopHandoff?.step.kind === 'request' ? desktopHandoff.step.requestId : null;
  // The secret whose row menu is open; a reveal handed off from the desktop app reopens it.
  const [menuSecret, setMenuSecret] = useState<string | null>(null);

  const clearStep = useCallback(() => {
    setSearchParams((prev) => withoutVaultBrowserStep(prev), { replace: true });
  }, [setSearchParams]);

  useEffect(() => {
    if (!canUseVaultSecrets || (step?.kind !== 'add' && step?.kind !== 'import')) return;
    if (step.kind === 'add') setAdding({ name: step.name, startProtected: true, desktopHandoff: true });
    else setImporting({ startProtected: true, desktopHandoff: true });
    clearStep();
  }, [canUseVaultSecrets, step, clearStep]);

  useEffect(() => {
    if (!canManageVaultSecrets || (step?.kind !== 'passkey-change' && step?.kind !== 'passkey-add')) return;
    setSettingsFlowOutcome(null);
    setShowSettings(true);
    clearStep();
  }, [canManageVaultSecrets, step, clearStep]);

  const openSettingsDialog = useCallback((flowOutcome: VaultSettingsInitialFlowOutcome | null = null) => {
    setSettingsFlowOutcome(flowOutcome);
    setShowSettings(true);
  }, []);

  const handleSettingsOpenChange = useCallback((open: boolean) => {
    setShowSettings(open);
    if (!open) setSettingsFlowOutcome(null);
  }, []);

  const runBannerPasskeyFlow = useCallback(
    async (
      mode: 'add' | 'replace',
      targetKey: VaultPasskeyKeySummary | null,
      otherKey: VaultPasskeyKeySummary | null,
    ) => {
      if (bannerFlowBusy) return;
      if (!isTwoPasskeysManagementEnabled()) {
        openSettingsDialog(null);
        return;
      }
      if (vaultPasskeyNeedsBrowser()) {
        openVaultsInBrowser({ kind: mode === 'add' ? 'passkey-add' : 'passkey-change' });
        return;
      }
      const entry = vaultEntryIssue();
      if (entry && entry !== 'desktop') {
        openSettingsDialog(null);
        return;
      }
      setBannerFlowBusy(true);
      setError(null);
      const beforeKeyIds = [targetKey?.id, otherKey?.id].filter((id): id is string => Boolean(id));
      try {
        const uiContext =
          mode === 'add'
            ? (targetKey ? { firstKey: { providerId: targetKey.is_legacy ? undefined : targetKey.provider_id, createdAt: targetKey.created_at } } : undefined)
            : (targetKey
              ? {
                  targetKey: { providerId: targetKey.is_legacy ? undefined : targetKey.provider_id, createdAt: targetKey.created_at },
                  otherKey: otherKey
                    ? { providerId: otherKey.is_legacy ? undefined : otherKey.provider_id, createdAt: otherKey.created_at }
                    : null,
                }
              : undefined);
        const outcome = await runTwoPasskeysSingleWindowFlow(
          { api },
          {
            mode,
            ...(mode === 'replace' && targetKey ? { targetFactorId: targetKey.id } : {}),
            ...(uiContext ? { uiContext } : {}),
          },
        );
        if (outcome.ok) {
          applyPasskeyChangedState(outcome.wrapMeta);
          if (!mountedRef.current || !canManageVaultSecretsRef.current) return;
          if (outcome.passkey) setPasskeyStatusOverride(outcome.passkey);
          flowOutcomeSeqRef.current += 1;
          openSettingsDialog({
            id: flowOutcomeSeqRef.current,
            mode,
            beforeKeyIds,
            outcome,
          });
          return;
        }
        if (!mountedRef.current || !canManageVaultSecretsRef.current) {
          if (outcome.reason === 'verify_window_needed' && outcome.staged) {
            void api.cancelVaultPasskeyChange({ rotation_id: outcome.staged.rotationId }).catch(() => {});
          }
          return;
        }
        if (outcome.reason === 'browser_fallback') {
          flowOutcomeSeqRef.current += 1;
          openSettingsDialog({
            id: flowOutcomeSeqRef.current,
            mode,
            beforeKeyIds,
            outcome,
          });
          return;
        }
        // Leaving before a passkey was made stays silent, as approved.
        if (
          (outcome.reason === 'cancelled' || outcome.code === 'passkey_rotate_expired')
          && outcome.stage === 'before-create'
        ) {
          return;
        }
        // Step-3 leave after a passkey was made, unknown commit outcome, or failure all open
        // VaultSettingsDialog through the same finish handler as Settings-initiated flows.
        flowOutcomeSeqRef.current += 1;
        openSettingsDialog({
          id: flowOutcomeSeqRef.current,
          mode,
          beforeKeyIds,
          outcome,
        });
      } finally {
        if (mountedRef.current) setBannerFlowBusy(false);
      }
    },
    [api, bannerFlowBusy, openSettingsDialog],
  );

  const onBannerAddSecond = useCallback(
    (firstKey: VaultPasskeyKeySummary | null) => {
      void runBannerPasskeyFlow('add', firstKey, null);
    },
    [runBannerPasskeyFlow],
  );
  const onBannerReplaceKey = useCallback(
    (targetKey: VaultPasskeyKeySummary, otherKey: VaultPasskeyKeySummary) => {
      void runBannerPasskeyFlow('replace', targetKey, otherKey);
    },
    [runBannerPasskeyFlow],
  );
  const onBannerOpenSettings = useCallback(() => openSettingsDialog(null), [openSettingsDialog]);

  /** `unanswered: 'fail'`: for a press that is held until the list is here. */
  const refresh = useCallback(async (opts?: { cache?: boolean; unanswered?: 'fail' }): Promise<VaultSecret[] | null> => {
    const held = opts?.unanswered ? { unanswered: opts.unanswered } : {};
    let liveSecrets: VaultSecret[] | null = null;
    setLoading(true);
    setError(null);
    try {
      const requestedAt = Date.now();
      const res = await api.listVaultSecrets({ quiet: true, ...(opts?.cache === false ? { cache: false } : {}), ...held });
      const fetchedAt = Date.now();
      const current = (res.secrets ?? []).filter((s) => !isExpiredTemporarySecret(s, fetchedAt));
      setSecrets(current);
      setSources(res.sources ?? []);
      setSourcesFetchedAt(fetchedAt);
      setListed(true);
      setListFailed(false);
      setVaultCapabilities(res.capabilities ?? {});
      pruneHdWalletBlocks(current.map((secret) => secret.name), requestedAt);
      liveSecrets = current;
      setNow(fetchedAt);
    } catch {
      setListFailed(true);
    } finally {
      setLoading(false);
    }
    if (!canReadVaultState) {
      setGrants([]);
      return liveSecrets;
    }
    // Active grants are a best-effort control strip; a grants failure (e.g. an
    // older backend without the route) must neither blank out the secret
    // inventory nor surface an error toast, so suppress error handling here.
    try {
      const res = await api.getVaultGrants({ status: 'active' }, { handleError: false, ...held });
      setGrants(res.grants ?? []);
    } catch {
      setGrants([]);
    }
    return liveSecrets;
  }, [api, canReadVaultState]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  // On page open, trigger a non-blocking external-source look beside the ordinary list request.
  // Never polls on a timer; refreshes the list only if sources actually changed.
  useEffect(() => {
    if (!canReadVaultState || typeof api.syncVaultSources !== 'function') return;
    let cancelled = false;
    void api
      .syncVaultSources({ force: false })
      .then((res) => {
        if (cancelled || !mountedRef.current || !res?.ok || !Array.isArray(res.sources)) return;
        const changed = JSON.stringify(res.sources) !== JSON.stringify(sourcesRef.current);
        setSources(res.sources);
        setSourcesFetchedAt(Date.now());
        if (changed) {
          void refresh({ cache: false });
        }
      })
      .catch(() => {
        // Older backends without /api/vault/sources/sync or transient errors stay quiet on page open.
      });
    return () => {
      cancelled = true;
    };
  }, [api, canReadVaultState, refresh, sourcesRef]);

  const handleManualRefresh = useCallback(async () => {
    if (syncingSources) return;
    const shouldSyncSources =
      typeof api.syncVaultSources === 'function' &&
      (sourcesRef.current.length > 0 || Boolean(vaultCapabilitiesRef.current.onepassword));
    if (!shouldSyncSources) {
      void refresh({ cache: false });
      return;
    }
    setSyncingSources(true);
    let syncFailed = false;
    try {
      try {
        const syncRes = await api.syncVaultSources({ force: true });
        if (!syncRes?.ok) syncFailed = true;
      } catch {
        syncFailed = true;
      }
      await refresh({ cache: false, unanswered: 'fail' });
      if (syncFailed && mountedRef.current) setListFailed(true);
    } finally {
      if (mountedRef.current) setSyncingSources(false);
    }
  }, [api, refresh, sourcesRef, syncingSources, vaultCapabilitiesRef]);

  const onRequestResolved = useCallback((requestId: string) => {
    if (requestId === handoffRequestId) setDesktopHandoffDone(true);
    refresh();
  }, [handoffRequestId, refresh]);

  useEffect(() => {
    return api.connectWorkbenchEvents({
      // Every gap ends here, whichever leg it was on, so this is the catch-up.
      // The bridge report is only the indicator's level: it comes with its own
      // `onConnected`, and refetching from both would pay twice for one gap.
      onConnected: () => refresh(),
      onEventBridgeStatus: ({ connected }) => setEventBridgeConnected(connected),
      onError: () => setEventBridgeConnected(false),
      onVaultsUpdated: () => refresh(),
      onAuthorizationChanged: () => refresh(),
    });
  }, [api, refresh]);

  useEffect(() => {
    if (eventBridgeConnected) return;
    let timer: number | undefined;
    let cancelled = false;
    let inFlight = false;
    let pendingWake = false;

    const tick = async () => {
      if (cancelled) return;
      if (document.visibilityState !== 'visible') {
        timer = window.setTimeout(tick, 5000);
        return;
      }
      if (inFlight) {
        pendingWake = true;
        return;
      }
      inFlight = true;
      window.clearTimeout(timer);
      try {
        await refresh();
      } finally {
        inFlight = false;
      }
      if (cancelled) return;
      if (pendingWake) {
        pendingWake = false;
        void tick();
        return;
      }
      timer = window.setTimeout(tick, 5000);
    };

    void tick();
    const stopReactivation = onPageReactivated(() => void tick());
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
      stopReactivation();
    };
  }, [eventBridgeConnected, refresh]);

  // One page clock serves grant countdowns, temporary secret countdowns, and relative last-use labels.
  // Live grants and temporary secrets need seconds; an otherwise idle, SSE-connected inventory still
  // needs minutes even though it has neither countdowns nor fallback polling.
  const hasGrants = grants.length > 0;
  const hasTemporarySecrets = useMemo(
    () => secrets.some((secret) => isTemporaryVaultSecret(secret) && Boolean(secret.expires_at)),
    [secrets],
  );
  const hasLastUse = useMemo(() => secrets.some((secret) => Boolean(secret.last_used_at)), [secrets]);
  const hasLimitSources = useMemo(
    () => sources.some((source) => source.last_code === 'limit' && (source.retry_after_secs ?? 0) > 0),
    [sources],
  );
  const secretsRef = useLatestRef(secrets);
  const lastTempDeadlineRef = useRef<number | null>(null);
  const tempGraceRefreshTimerRef = useRef<number | undefined>(undefined);
  useEffect(() => () => window.clearTimeout(tempGraceRefreshTimerRef.current), []);
  const scheduleTempExpiryRefresh = useCallback(() => {
    if (tempGraceRefreshTimerRef.current !== undefined) return;
    tempGraceRefreshTimerRef.current = window.setTimeout(() => {
      tempGraceRefreshTimerRef.current = undefined;
      void refresh();
    }, TEMP_SECRET_EXPIRY_GRACE_MS);
  }, [refresh]);

  useEffect(() => {
    if (!hasGrants && !hasTemporarySecrets && !hasLastUse && !hasLimitSources) return;
    const id = setInterval(() => {
      const t = Date.now();
      setNow(t);
      setGrants((prev) => {
        const live = prev.filter((g) => !isExpired(g.expires_at, t));
        return live.length === prev.length ? prev : live;
      });
      if (secretsRef.current.some((s) => isExpiredTemporarySecret(s, t))) {
        setSecrets((prev) => prev.filter((s) => !isExpiredTemporarySecret(s, t)));
        scheduleTempExpiryRefresh();
      }
    }, hasGrants || hasTemporarySecrets ? 1000 : 60_000);
    return () => clearInterval(id);
  }, [hasGrants, hasTemporarySecrets, hasLastUse, hasLimitSources, secretsRef, scheduleTempExpiryRefresh]);

  // Refetch silently at the earliest temporary secret expiry so server state is reconciled without any toast.
  const nextTempExpiry = useMemo(() => earliestTemporarySecretExpiry(secrets), [secrets]);
  useEffect(() => {
    if (nextTempExpiry == null || nextTempExpiry === lastTempDeadlineRef.current) return;
    const delay = Math.min(
      Math.max(0, nextTempExpiry - Date.now() + TEMP_SECRET_EXPIRY_GRACE_MS),
      MAX_BROWSER_TIMEOUT_MS,
    );
    const timer = window.setTimeout(() => {
      lastTempDeadlineRef.current = nextTempExpiry;
      window.clearTimeout(tempGraceRefreshTimerRef.current);
      tempGraceRefreshTimerRef.current = undefined;
      const nowMs = Date.now();
      setNow(nowMs);
      setSecrets((prev) => {
        const live = prev.filter((s) => !isExpiredTemporarySecret(s, nowMs));
        return live.length === prev.length ? prev : live;
      });
      void refresh();
    }, delay);
    return () => window.clearTimeout(timer);
  }, [nextTempExpiry, refresh]);

  // While a temporary secret is listed and SSE is connected, also reconcile on focus / page reactivation
  // so rows that expired while the tab was backgrounded disappear promptly.
  useEffect(() => {
    if (!hasTemporarySecrets || !eventBridgeConnected) return;
    return onPageReactivated(() => {
      setNow(Date.now());
      void refresh();
    });
  }, [hasTemporarySecrets, eventBridgeConnected, refresh]);

  const deferredQuery = useDeferredValue(query);
  const terms = useMemo(() => vaultSearchTerms(deferredQuery), [deferredQuery]);
  const selected = useMemo(() => [...activeSkills.map(toSkillTag), ...activeTags], [activeSkills, activeTags]);
  const tempExpiryNow = hasTemporarySecrets ? now : 0;
  const minuteNow = Math.floor(now / 60_000) * 60_000;
  const visibleSecrets = useMemo(() => {
    const matches = secrets.filter((secret) => {
      if (tempExpiryNow > 0 && isExpiredTemporarySecret(secret, tempExpiryNow)) return false;
      const parts = partitionTags(secret.tags);
      if (!activeTags.every((tag) => parts.tags.includes(tag)) || !activeSkills.every((skill) => parts.skills.includes(skill))) return false;
      if (quick === 'protected' && (isTemporaryVaultSecret(secret) || secret.protection !== 'protected')) return false;
      if (quick === 'signing' && secret.kind !== 'keypair') return false;
      if (quick === 'unused' && secret.last_used_at) return false;
      return matchesVaultQuery(secret, terms, [
        t(isTemporaryVaultSecret(secret) ? 'vaults.temp.badge' : secret.protection === 'protected' ? 'vaults.protected' : 'vaults.standard'),
        t(secret.kind === 'keypair' ? 'vaults.dialog.kindKeypair' : 'vaults.dialog.kindStatic'),
        ...(secret.kind === 'keypair' ? [t('vaults.signing')] : []),
        // A Solana key is found by its chain as well as by its address.
        ...(secret.signing_curve === 'ed25519' ? [t('vaults.dialog.chainSolana')] : []),
      ]);
    });
    return matches.sort((a, b) => {
      if (sort === 'recent') {
        // Last activity: when it was last used, or added when it never was.
        const delta = timestamp(b.last_used_at ?? b.created_at) - timestamp(a.last_used_at ?? a.created_at);
        if (delta) return delta;
      }
      if (sort === 'added') {
        const delta = timestamp(b.created_at) - timestamp(a.created_at);
        if (delta) return delta;
      }
      return a.name.localeCompare(b.name);
    });
  }, [secrets, tempExpiryNow, activeTags, activeSkills, quick, sort, terms, t]);
  const visibleSecretNames = useMemo(() => {
    const names = new Set<string>();
    for (const entry of visibleSecrets) names.add(entry.name);
    return names;
  }, [visibleSecrets]);

  // Explicit row handoffs win over a hiding view. Clear only the view filters,
  // preserve sort/unrelated params, and consume reveal/edit/upgrade atomically.
  // An upgrade handoff opens the confirmation dialog and waits for explicit click.
  useEffect(() => {
    if (!canUseVaultSecrets || (step?.kind !== 'reveal' && step?.kind !== 'edit' && step?.kind !== 'upgrade')) return;
    const secret = secretsByName.get(step.secretName);
    if (!secret) return;
    const hidden = !visibleSecretNames.has(secret.name);
    if (step.kind === 'reveal') {
      // A link naming one field (older handoffs) opens the same menu: the window shows every field.
      if (!isTemporaryVaultSecret(secret) && !isOnePasswordSecret(secret)) setMenuSecret(secret.name);
    } else if (step.kind === 'edit') {
      if (isOnePasswordSecret(secret)) {
        opDialogSeqRef.current += 1;
        const resolvedVaultTitle = secret.onepassword
          ? vaultDisplayTitlesRef.current.get(`${secret.onepassword.source_id}:${secret.onepassword.vault_id}`) ??
            secret.onepassword.vault_title
          : '';
        setOpEntryDialog({
          open: true,
          seq: opDialogSeqRef.current,
          secret,
          vaultTitle: resolvedVaultTitle,
        });
      } else if (canManageVaultSecrets && !isTemporaryVaultSecret(secret)) {
        setEditTarget(secret);
      }
    } else if (
      isInstanceOwner &&
      secret.protection !== 'protected' &&
      !isTemporaryVaultSecret(secret) &&
      !isOnePasswordSecret(secret) &&
      (secret.kind !== 'keypair' ||
        ((secret.signer_kind == null || secret.signer_kind === 'local' || secret.signer_kind === 'hd-seed') &&
          !(isHdWallet(secret) && (isHdWalletBlocked(secret.name) || !Array.isArray(secret.accounts) || secret.accounts.length === 0))))
    ) {
      setStandardUpgrade({
        secret,
        busy: false,
        needsSetup: false,
        staged: null,
        error: null,
        desktopHandoff: desktopHandoff?.step.kind === 'upgrade',
      });
    }
    setPinnedSecretName(secret.name);
    setSearchParams((prev) => {
      const next = withoutVaultBrowserStep(prev);
      if (hidden) for (const key of ['q', 'tag', 'skill', 'filter']) next.delete(key);
      return next;
    }, { replace: true });
  }, [canManageVaultSecrets, canUseVaultSecrets, isInstanceOwner, step, desktopHandoff?.step.kind, secretsByName, visibleSecretNames, setSearchParams]);

  const activeSkillsRef = useLatestRef(activeSkills);
  const activeTagsRef = useLatestRef(activeTags);
  const toggleTag = useCallback((tag: string) => {
    const key = isSkillTag(tag) ? 'skill' : 'tag';
    const values = key === 'skill' ? activeSkillsRef.current : activeTagsRef.current;
    const value = skillName(tag);
    updateView({ [key]: values.includes(value) ? values.filter((item) => item !== value) : [...values, value] });
  }, [activeSkillsRef, activeTagsRef, updateView]);
  const clearTagFilters = useCallback(() => updateView({ tag: [], skill: [] }), [updateView]);
  const clearFilters = useCallback(() => {
    cancelUrlSync();
    setPinnedSecretName(null);
    desiredQueryRef.current = '';
    setQuery('');
    setSearchParams((prev) => {
      if ((prev.get('q') ?? '') !== '' && pendingUrlWritesRef.current.at(-1) !== '') {
        pendingUrlWritesRef.current.push('');
      }
      const next = new URLSearchParams(prev);
      for (const key of ['q', 'tag', 'skill', 'filter']) next.delete(key);
      return next;
    }, { replace: true });
  }, [cancelUrlSync, setSearchParams]);
  const hasActiveFilter = terms.length > 0 || selected.length > 0 || quick !== 'all';
  const quickFilterOptions = useMemo(
    () => QUICK_FILTERS.map((id) => ({ id, label: t(`vaults.filter.${id}`) })),
    [t],
  );
  const onQuickFilterChange = useCallback(
    (value: (typeof QUICK_FILTERS)[number]) => updateView({ filter: value === 'all' ? [] : [value] }),
    [updateView],
  );
  const onSortChange = useCallback(
    (event: React.ChangeEvent<HTMLSelectElement>) =>
      updateView({ sort: event.target.value === DEFAULT_SORT ? [] : [event.target.value] }),
    [updateView],
  );

  const readAudit = useCallback(async () => {
    try {
      const res = await api.getVaultAudit({ limit: 50 }, { quiet: true });
      setAudit(res.events ?? []);
      setAuditFailed(false);
    } catch {
      setAuditFailed(true);
    }
  }, [api]);
  const toggleAudit = useCallback(() => {
    const next = !showAudit;
    setShowAudit(next);
    if (next) void readAudit();
  }, [readAudit, showAudit]);

  const localVisibleSecrets = useMemo(
    () => visibleSecrets.filter((secret) => !isOnePasswordSecret(secret)),
    [visibleSecrets],
  );
  const opVisibleByGroup = useMemo(() => {
    const grouped = new Map<string, VaultSecret[]>();
    for (const secret of visibleSecrets) {
      if (!isOnePasswordSecret(secret) || !secret.onepassword) continue;
      const key = `${secret.onepassword.source_id}:${secret.onepassword.vault_id}`;
      const list = grouped.get(key);
      if (list) list.push(secret);
      else grouped.set(key, [secret]);
    }
    return grouped;
  }, [visibleSecrets]);
  const vaultDisplayTitles = useMemo(() => displayVaultTitles(sources), [sources]);
  const vaultDisplayTitlesRef = useLatestRef(vaultDisplayTitles);
  const listResetKey = `${quick}\0${sort}\0${deferredQuery}\0${selected.join('\u0001')}`;

  const [deleteTarget, setDeleteTarget] = useState<VaultSecret | null>(null);
  const [editTarget, setEditTarget] = useState<VaultSecret | null>(null);
  const minVisibleSecrets = useMemo(() => {
    let maxIndex = -1;
    if (menuSecret) maxIndex = Math.max(maxIndex, localVisibleSecrets.findIndex((entry) => entry.name === menuSecret));
    if (editTarget) maxIndex = Math.max(maxIndex, localVisibleSecrets.findIndex((entry) => entry.name === editTarget.name));
    if (pinnedSecretName) maxIndex = Math.max(maxIndex, localVisibleSecrets.findIndex((entry) => entry.name === pinnedSecretName));
    return maxIndex >= 0 ? maxIndex + 1 : 0;
  }, [editTarget, localVisibleSecrets, menuSecret, pinnedSecretName]);
  const {
    visibleCount: renderedSecretCount,
    hasMore: hasMoreSecrets,
    loadMore: loadMoreSecrets,
    sentinelRef: secretsSentinelRef,
  } = useIncrementalList(
    localVisibleSecrets.length,
    listResetKey,
    { minVisibleCount: minVisibleSecrets },
  );
  const renderedSecrets = useMemo(
    () => localVisibleSecrets.slice(0, renderedSecretCount),
    [localVisibleSecrets, renderedSecretCount],
  );
  const onOpenOpEntry = useCallback(
    (entry: VaultSecret, trigger?: HTMLButtonElement | null) => {
      const vaultTitle = entry.onepassword
        ? vaultDisplayTitles.get(`${entry.onepassword.source_id}:${entry.onepassword.vault_id}`) ??
          entry.onepassword.vault_title
        : '';
      opReturnFocusRef.current = trigger ?? null;
      opDialogSeqRef.current += 1;
      setOpEntryDialog({ open: true, seq: opDialogSeqRef.current, secret: entry, vaultTitle });
    },
    [vaultDisplayTitles],
  );
  const onOpenOpReplace = useCallback((sourceId: string, trigger?: HTMLButtonElement | null) => {
    opReturnFocusRef.current = trigger ?? null;
    opDialogSeqRef.current += 1;
    setOpReplaceDialog({ open: true, seq: opDialogSeqRef.current, sourceId });
  }, []);
  const onOpenOpDisconnect = useCallback(
    (sourceId: string, vaults: string[], trigger?: HTMLButtonElement | null) => {
      opReturnFocusRef.current = trigger ?? null;
      setOpDisconnectDialog({ open: true, sourceId, vaults });
    },
    [],
  );
  const activeDeleteTarget = deleteTarget && secretsByName.has(deleteTarget.name) ? deleteTarget : null;
  const activeEditSecret = editTarget
    ? secretsByName.get(editTarget.name) ?? editTarget
    : null;
  const onDelete = setDeleteTarget;
  const onEdit = setEditTarget;
  const [chipRevealTarget, setChipRevealTarget] = useState<{ name: string; field: string } | null>(null);
  const onViewTotp = useCallback((secret: VaultSecret, field: string) => setTotpTarget({ secretName: secret.name, field }), []);
  const onPrepareTotpChip = useCallback((secret: VaultSecret, field: string) => {
    setChipRevealTarget((prev) =>
      prev && prev.name === secret.name && prev.field === field ? prev : { name: secret.name, field },
    );
  }, []);
  const onCancelTotpChipPrepare = useCallback((secretName: string, field: string) => {
    setChipRevealTarget((prev) => (prev && prev.name === secretName && prev.field === field ? null : prev));
  }, []);
  const onOpenWallet = useCallback((secret: VaultSecret) => setWalletName(secret.name), []);
  const onMenuOpenChange = useCallback((secretName: string, open: boolean) => {
    if (open) setChipRevealTarget(null);
    setMenuSecret((prev) => (open ? secretName : prev === secretName ? null : prev));
  }, []);

  // Reveal a protected static value inside the sandbox frame (protocol v2 §7.4): fetch a signed
  // reveal context + the sealed envelope, then let the sandbox open + display it. Plaintext never
  // returns to Avibe; the sandbox confirms in its top-level authorization window (and passkey when
  // locked/Strict), which this click opens before any await. Nothing that window needs may wait on
  // the daemon after the click (`usePreparedRequest`), so an open row menu or an interacted
  // Protected 2FA chip keeps the context and the sandbox client ready, and the click claims them.
  // One signed context per field (the existing endpoint): the window shows all or targeted fields.
  const requestRevealContext = useCallback(
    async ({ name, fields }: RevealKey): Promise<RevealContexts> => {
      const replies = await Promise.all(fields.map((field) => api.createVaultRevealContext(name, { session_label: t('vaults.title'), field })));
      const failed = replies.find((reply) => !revealContextIssued(reply));
      return failed ? { ok: false, failed } : { ok: true, replies };
    },
    [api, t],
  );
  const menuRevealKey = useMemo(() => {
    if (!canUseVaultSecrets || vaultEntryIssue()) return null;
    const secret = menuSecret ? secretsByName.get(menuSecret) : undefined;
    if (!secret || isTemporaryVaultSecret(secret) || secret.protection !== 'protected' || secret.kind === 'keypair') return null;
    return { name: secret.name, fields: vaultFieldNames(secret), version: vaultFieldFingerprint(secret) };
  }, [canUseVaultSecrets, secretsByName, menuSecret, passkeyHandoff]);
  const chipRevealKey = useMemo(() => {
    if (menuRevealKey !== null || !chipRevealTarget || !canUseVaultSecrets || vaultEntryIssue()) return null;
    const secret = secretsByName.get(chipRevealTarget.name);
    if (!secret || isTemporaryVaultSecret(secret) || secret.protection !== 'protected' || secret.kind === 'keypair') return null;
    if (!vaultFieldNames(secret).includes(chipRevealTarget.field)) return null;
    return { name: secret.name, fields: [chipRevealTarget.field], version: vaultFieldFingerprint(secret) };
  }, [menuRevealKey, chipRevealTarget, canUseVaultSecrets, secretsByName, passkeyHandoff]);
  const activeRevealKey = menuRevealKey ?? chipRevealKey;
  const activeRevealKeyRef = useLatestRef(activeRevealKey);
  const menuStandardRevealName = useMemo(() => {
    if (!canManageVaultSecrets || vaultEntryIssue()) return null;
    const secret = menuSecret ? secretsByName.get(menuSecret) : undefined;
    if (!secret || isTemporaryVaultSecret(secret) || secret.protection === 'protected' || secret.kind === 'keypair') return null;
    const hasNonTotp = vaultFieldNames(secret).some((field) => !isVaultTotpField(secret, field));
    return hasNonTotp ? secret.name : null;
  }, [canManageVaultSecrets, secretsByName, menuSecret, passkeyHandoff]);
  const revealContext = usePreparedRequest(activeRevealKey, requestRevealContext, revealContextsIssued, PREPARED_REVEAL);
  const revealContextRef = useLatestRef(revealContext);
  const vaultRef = useLatestRef(vault);
  const [standardUpgrade, setStandardUpgrade] = useState<{
    secret: VaultSecret;
    busy: boolean;
    needsSetup: boolean;
    staged?: StagedStandardKeyUpgrade | null;
    walCleanupPending?: boolean;
    error: string | null;
    desktopHandoff?: boolean;
  } | null>(null);
  const revealSandboxReady = useVaultSandboxWarm(
    activeRevealKey !== null ||
      menuStandardRevealName !== null ||
      (standardUpgrade !== null && !standardUpgrade.staged && !standardUpgrade.walCleanupPending),
  );
  // Show and Copy wait for both, so their click never waits on either.
  const revealPreparing = !revealSandboxReady || revealContext.pending;
  const [standardReveal, setStandardReveal] = useState<{
    secret: string;
    description?: string | null;
    defaultField: string;
    items: RevealedStandardField[];
  } | null>(null);
  const [standardRevealSetup, setStandardRevealSetup] = useState<{
    secretName: string;
    busy: boolean;
    error: string | null;
  } | null>(null);
  const onUpgradeStandard = useCallback(
    (secret: VaultSecret) => {
      if (vaultPasskeyNeedsBrowser()) {
        openVaultsInBrowser({ kind: 'upgrade', secretName: secret.name });
        return;
      }
      setStandardUpgrade({
        secret,
        busy: false,
        needsSetup: false,
        staged: null,
        error: null,
      });
    },
    [],
  );
  const closeStandardUpgrade = useCallback(() => {
    const active = standardUpgrade;
    if (!active || active.busy) return;
    if (active.walCleanupPending && active.desktopHandoff) {
      setDesktopHandoffDone(true);
    }
    if (active.staged) {
      void cancelStandardKeyUpgrade(
        api,
        active.staged.secretName,
        active.staged.verifyContext.verifyChallengeId,
      );
    }
    setStandardUpgrade(null);
  }, [api, standardUpgrade]);
  if (!isInstanceOwner && standardUpgrade !== null) {
    setStandardUpgrade(null);
  }
  const confirmUpgradeStandard = useCallback(async () => {
    const active = standardUpgrade;
    if (!active || active.busy) return;
    if (vaultPasskeyNeedsBrowser()) {
      openVaultsInBrowser({ kind: 'upgrade', secretName: active.secret.name });
      setStandardUpgrade(null);
      return;
    }
    if (active.needsSetup) {
      setStandardUpgrade((prev) => (prev ? { ...prev, busy: true, needsSetup: true, error: null } : prev));
      try {
        await vaultRef.current.setupPasskey();
        setStandardUpgrade((prev) => (prev ? { ...prev, busy: false, needsSetup: false, error: null } : prev));
        showToast(t('vaults.standardReveal.setupDone'), 'success');
      } catch (err: unknown) {
        const alreadyInitialized =
          typeof err === 'object' &&
          err !== null &&
          'code' in err &&
          (err as { code?: unknown }).code === 'vault_already_initialized';
        setStandardUpgrade((prev) =>
          prev
            ? {
                ...prev,
                busy: false,
                needsSetup: alreadyInitialized ? false : prev.needsSetup,
                error: alreadyInitialized
                  ? null
                  : vaultErrorMessage(t, err, t('vaults.standardUpgrade.errors.failed'), i18n?.language),
              }
            : prev,
        );
      }
      return;
    }

    let authorizationWindow: VaultAuthorizationWindow | null = null;
    setStandardUpgrade((prev) => (prev ? { ...prev, busy: true, error: null } : prev));
    try {
      authorizationWindow = openVaultAuthorizationWindow('standard_upgrade');
      const messageByReason: Partial<Record<StandardUpgradeFailure, string>> = {
        popup_blocked: t('vaults.standardUpgrade.errors.popupBlocked'),
        app_unavailable: t('errors.sandbox_app_unavailable'),
        passkey_refused: t('errors.passkey_refused_in_app'),
        browser_fallback: t('vaults.reveal.browserFallback'),
        passkey_wrong_credential: t('errors.passkey_wrong_credential'),
        passkey_uv_missing: t('errors.passkey_uv_missing'),
        passkey_prf_mismatch: t('errors.passkey_prf_mismatch'),
        rebox_unavailable: t('vaults.standardUpgrade.errors.reboxUnavailable'),
        sandbox_unavailable: t('vaults.standardUpgrade.errors.sandboxUnavailable'),
        expired: t('vaults.standardUpgrade.errors.expired'),
        changed: t('vaults.standardUpgrade.errors.changed'),
        self_verify_failed: t('vaults.standardUpgrade.errors.selfVerifyFailed'),
        root_mismatch: t('vaults.standardUpgrade.errors.selfVerifyFailed'),
      };
      if (active.secret.kind === 'keypair' && !active.staged) {
        const stageOutcome = await stageStandardKeyUpgrade(
          api,
          getVaultSandboxClient,
          resetVaultSandboxClient,
          active.secret.name,
          authorizationWindow?.id,
        );
        if (stageOutcome.ok) {
          setStandardUpgrade((prev) =>
            prev
              ? {
                  ...prev,
                  busy: false,
                  needsSetup: false,
                  staged: stageOutcome.staged,
                  error: null,
                }
              : prev,
          );
          return;
        }
        if (stageOutcome.reason === 'cancelled') {
          setStandardUpgrade((prev) => (prev ? { ...prev, busy: false } : prev));
          return;
        }
        if (stageOutcome.reason === 'setup_required') {
          setStandardUpgrade((prev) => (prev ? { ...prev, busy: false, needsSetup: true, error: null } : prev));
          return;
        }
        const errorText =
          messageByReason[stageOutcome.reason] ?? stageOutcome.message ?? t('vaults.standardUpgrade.errors.failed');
        setStandardUpgrade((prev) => (prev ? { ...prev, busy: false, error: errorText } : prev));
        return;
      }

      const outcome = active.staged
        ? await verifyAndCommitStandardKeyUpgrade(
            api,
            getVaultSandboxClient,
            resetVaultSandboxClient,
            active.staged,
            authorizationWindow?.id,
          )
        : await upgradeStandardSecret(
            api,
            getVaultSandboxClient,
            active.secret.name,
            authorizationWindow?.id,
          );
      if (outcome.ok) {
        setPinnedSecretName(outcome.secret.name);
        refresh();
        if (outcome.walCleanupPending) {
          setStandardUpgrade((prev) =>
            prev
              ? {
                  ...prev,
                  secret: outcome.secret,
                  busy: false,
                  needsSetup: false,
                  staged: null,
                  walCleanupPending: true,
                  error: null,
                }
              : prev,
          );
          return;
        }
        if (active.desktopHandoff) setDesktopHandoffDone(true);
        setStandardUpgrade(null);
        showToast(t('vaults.standardUpgrade.done', { name: outcome.secret.name }), 'success');
        return;
      }
      if (outcome.reason === 'cancelled') {
        setStandardUpgrade((prev) => (prev ? { ...prev, busy: false } : prev));
        return;
      }
      if (outcome.reason === 'setup_required') {
        if (active.staged) {
          void cancelStandardKeyUpgrade(api, active.staged.secretName, active.staged.verifyContext.verifyChallengeId);
        }
        setStandardUpgrade((prev) => (prev ? { ...prev, busy: false, staged: null, needsSetup: true, error: null } : prev));
        return;
      }
      if (outcome.reason === 'commit_uncertain') {
        // The commit's answer was lost: the list is the truth, so read it before saying anything.
        const listed = await refresh({ cache: false, unanswered: 'fail' });
        const current = listed?.find((row) => row.name === active.secret.name);
        if (current?.protection === 'protected') {
          setPinnedSecretName(current.name);
          if (current.wal_cleanup_pending) {
            setStandardUpgrade((prev) =>
              prev
                ? { ...prev, secret: current, busy: false, needsSetup: false, staged: null, walCleanupPending: true, error: null }
                : prev,
            );
            return;
          }
          if (active.desktopHandoff) setDesktopHandoffDone(true);
          setStandardUpgrade(null);
          showToast(t('vaults.standardUpgrade.done', { name: current.name }), 'success');
          return;
        }
        setStandardUpgrade((prev) =>
          prev
            ? {
                ...prev,
                busy: false,
                staged: null,
                error: current
                  ? t('vaults.standardUpgrade.errors.commitStillStandard')
                  : t('vaults.standardUpgrade.errors.commitUnreadable'),
              }
            : prev,
        );
        return;
      }
      const errorText =
        messageByReason[outcome.reason] ?? outcome.message ?? t('vaults.standardUpgrade.errors.failed');
      // If Phase 2 expired, changed, or hit an unrecoverable server state, drop stale staged state cleanly.
      const dropStaged =
        outcome.reason === 'expired'
        || outcome.reason === 'changed'
        || outcome.reason === 'root_mismatch'
        || outcome.reason === 'commit_invalid'
        || outcome.reason === 'already_protected'
        || outcome.reason === 'factor_unavailable'
        || outcome.reason === 'legacy_registration';
      if (dropStaged && active.staged) {
        void cancelStandardKeyUpgrade(api, active.staged.secretName, active.staged.verifyContext.verifyChallengeId);
      }
      if (outcome.reason === 'already_protected' || outcome.reason === 'changed') {
        void refresh();
      }
      setStandardUpgrade((prev) =>
        prev ? { ...prev, busy: false, staged: dropStaged ? null : prev.staged, error: errorText } : prev,
      );
    } catch (err: unknown) {
      const errorText = isVaultPasskeyFallback(err)
        ? t('vaults.reveal.browserFallback')
        : vaultErrorMessage(t, err, t('vaults.standardUpgrade.errors.failed'), i18n?.language);
      setStandardUpgrade((prev) => (prev ? { ...prev, busy: false, error: errorText } : prev));
    } finally {
      authorizationWindow?.close();
    }
  }, [api, refresh, showToast, standardUpgrade, t, vaultRef]);
  if (!canManageVaultSecrets && (standardReveal !== null || standardRevealSetup !== null)) {
    if (standardReveal !== null) setStandardReveal(null);
    if (standardRevealSetup !== null) setStandardRevealSetup(null);
  }
  const revealStandard = useCallback(
    async (secret: VaultSecret) => {
      let authorizationWindow: VaultAuthorizationWindow | null = null;
      try {
        authorizationWindow = openVaultAuthorizationWindow('standard_reveal');
        const outcome = await revealStandardSecret(
          api,
          getVaultSandboxClient,
          secret.name,
          authorizationWindow?.id,
        );
        if (outcome.ok) {
          if (document.visibilityState === 'hidden') return;
          setStandardReveal({
            secret: outcome.secret,
            description: secret.description,
            defaultField: outcome.defaultField,
            items: outcome.items,
          });
          refresh();
          return;
        }
        if (outcome.reason === 'cancelled') return;
        if (outcome.reason === 'setup_required') {
          setStandardRevealSetup({ secretName: secret.name, busy: false, error: null });
          return;
        }
        const messageByReason: Partial<Record<StandardRevealFailure, string>> = {
          popup_blocked: t('vaults.standardReveal.errors.popupBlocked'),
          app_unavailable: t('errors.sandbox_app_unavailable'),
          passkey_refused: t('errors.passkey_refused_in_app'),
          browser_fallback: t('vaults.reveal.browserFallback'),
          passkey_wrong_credential: t('errors.passkey_wrong_credential'),
          passkey_uv_missing: t('errors.passkey_uv_missing'),
          passkey_prf_mismatch: t('errors.passkey_prf_mismatch'),
          binary_value: t('vaults.standardReveal.errors.binaryValue'),
          rebox_unavailable: t('vaults.standardReveal.errors.reboxUnavailable'),
          sandbox_unavailable: t('vaults.standardReveal.errors.sandboxUnavailable'),
          expired: t('vaults.standardReveal.errors.expired'),
        };
        const serverReasonMessage =
          outcome.reason === 'legacy_registration' ||
          outcome.reason === 'factor_unavailable' ||
          outcome.reason === 'keychain_auth_required' ||
          outcome.reason === 'changed'
            ? outcome.message
            : undefined;
        showToast(
          messageByReason[outcome.reason] ?? serverReasonMessage ?? t('vaults.standardReveal.errors.failed'),
          'warning',
        );
      } catch (err: unknown) {
        showToast(
          isVaultPasskeyFallback(err)
            ? t('vaults.reveal.browserFallback')
            : t('vaults.standardReveal.errors.failed'),
          'warning',
        );
      } finally {
        authorizationWindow?.close();
      }
    },
    [api, refresh, showToast, t],
  );
  const revealSecret = useCallback(
    async (secret: VaultSecret, targetFields?: string[]) => {
      let authorizationWindow: VaultAuthorizationWindow | null = null;
      try {
        authorizationWindow = openVaultAuthorizationWindow('reveal');
        const requestedFields = targetFields && targetFields.length > 0 ? targetFields : vaultFieldNames(secret);
        const defaultField = vaultDefaultField(secret);
        const version = vaultFieldFingerprint(secret);
        const prepared = activeRevealKeyRef.current;
        const reusePrepared =
          prepared !== null &&
          prepared.name === secret.name &&
          prepared.version === version &&
          requestedFields.every((field) => prepared.fields.includes(field));
        const claimKey: RevealKey = reusePrepared ? prepared : { name: secret.name, fields: requestedFields, version };
        setChipRevealTarget(null);
        const res = await revealContextRef.current.claim(claimKey);
        if (!res.ok) {
          const failed = res.failed;
          const message = vaultErrorMessage(t, failed, t('vaults.reveal.errors.contextFailed'));
          const code = typeof failed === 'object' && failed !== null && 'code' in failed && typeof failed.code === 'string' ? failed.code : null;
          throw Object.assign(new Error(message), code ? { code } : {});
        }
        const replyByField = new Map<string, VaultRevealContextResult>();
        claimKey.fields.forEach((field, index) => {
          const reply = res.replies[index];
          if (reply) replyByField.set(field, reply);
        });
        const items = requestedFields.map((field) => {
          const reply = replyByField.get(field);
          // The sandbox needs each sealed record to open it. The daemon returns it alongside the signed
          // reveal context; if it's absent, surface a clear message rather than a cryptic sandbox error.
          if (!reply?.context || !reply.envelope) throw new Error(t('vaults.reveal.errors.unavailable'));
          const wrapMeta = typeof reply.envelope.wrap_meta === 'string' ? reply.envelope.wrap_meta : JSON.stringify(reply.envelope.wrap_meta);
          return {
            material: { name: vaultRecordName(secret.name, field, defaultField), kind: 'static' as const, envelope: { ciphertext: reply.envelope.ciphertext, nonce: reply.envelope.nonce, wrap_meta: wrapMeta } },
            context: reply.context,
            ...(reply.field_type === 'totp' ? { fieldType: 'totp' as const } : {}),
          };
        });
        await vaultRef.current.revealProtectedSecret(items, defaultField, authorizationWindow?.id);
      } catch (err: unknown) {
        // This attempt moved the app to the browser hand-off: the row's menu now offers View in browser.
        showToast(isVaultPasskeyFallback(err)
          ? t('vaults.reveal.browserFallback')
          : vaultErrorMessage(t, err, t('vaults.reveal.errors.contextFailed'), i18n?.language), 'warning');
      } finally {
        authorizationWindow?.close();
      }
    },
    [activeRevealKeyRef, revealContextRef, vaultRef, showToast, t],
  );
  const confirmDelete = async () => {
    const secret = activeDeleteTarget;
    if (!secret) return;
    try {
      setError(null);
      const removed = await api.deleteVaultSecret(secret.name);
      // Only a confirmed delete counts: a blocked wallet stays blocked, and no "deleted" toast.
      if (!removed?.ok) {
        setError(removed?.message || t('vaults.request.saveFailed'));
        return;
      }
      unblockHdWallet(secret.name);
      showToast(t('vaults.deleted', { name: secret.name }), 'success');
      refresh();
    } catch (err: unknown) {
      setError(messageFromError(t, err));
    } finally {
      setDeleteTarget(null);
    }
  };

  const onRevokeGrant = useCallback(async (g: VaultGrant) => {
    // Name the grant by its FULL selector in the confirm/toast so two grants that share a
    // bucket (e.g. the same skill but a different tag/env) aren't confused.
    const { label, full } = describeGrant(g, t);
    if (!window.confirm(t('vaults.grants.revokeConfirm', { target: full }))) return;
    try {
      await api.revokeVaultGrant(g.id);
      showToast(t('vaults.grants.revoked', { target: label }), 'success');
      refresh();
    } catch (err: unknown) {
      setError(messageFromError(t, err));
    }
  }, [api, refresh, showToast, t]);

  return (
    <div className="mx-auto flex w-full max-w-[1200px] flex-col gap-5 py-2">
      <CapabilityTabs />
      <WorkbenchPageHeader
        icon={<KeyRound className="size-6" />}
        title={t('vaults.title')}
        subtitle={t('vaults.subtitle')}
        stackActionsOnMobile
        actions={
          <>
            {canUseVaultSecrets ? <VaultLockIndicator className="max-sm:order-last max-sm:w-full max-sm:justify-between" /> : null}
            {canReadVaultState ? <Button
              variant={showAudit ? 'secondary' : 'ghost'}
              size="icon"
              className="max-sm:border max-sm:border-border max-sm:bg-surface"
              onClick={toggleAudit}
              aria-label={t('vaults.history')}
            >
              <History className="size-4" />
            </Button> : null}
            {canManageVaultSecrets ? <Button
              variant={showSettings ? 'secondary' : 'ghost'}
              size="icon"
              className="max-sm:border max-sm:border-border max-sm:bg-surface"
              onClick={() => openSettingsDialog(null)}
              aria-label={t('vaults.settings.title')}
            >
              <Settings className="size-4" />
            </Button> : null}
            <Button
              variant="ghost"
              size="icon"
              className="max-sm:border max-sm:border-border max-sm:bg-surface"
              disabled={syncingSources}
              onClick={() => { void handleManualRefresh(); }}
              aria-label={t('vaults.refresh')}
            >
              <RefreshCw className={cn('size-4', syncingSources && 'animate-spin')} />
            </Button>
            {canUseVaultSecrets ? (
              <>
                <Button variant="secondary" className="max-sm:flex-1" onClick={() => setImporting({})}>
                  <Upload className="size-4" />
                  {t('vaults.envImport.button')}
                </Button>
                <Button className="max-sm:flex-1" onClick={() => setAdding({ startProtected: false })}>
                  <Plus className="size-4" />
                  {t('vaults.add')}
                </Button>
              </>
            ) : !capabilities.can_use_vault_secrets ? (
              <Badge variant="secondary" title={t('vaults.remoteReadOnlyHint')}>
                <Lock className="size-3" />
                {t('vaults.remoteReadOnly')}
              </Badge>
            ) : null}
          </>
        }
      />
      {canManageVaultSecrets && isInstanceOwner ? (
        <VaultKeyNoticeBanner
          enabled={canManageVaultSecrets && isInstanceOwner}
          externalStatus={passkeyStatusOverride}
          actionBusy={bannerFlowBusy}
          onAddSecond={onBannerAddSecond}
          onReplaceKey={onBannerReplaceKey}
          onOpenSettings={onBannerOpenSettings}
        />
      ) : null}
      {error && (
        <div className="rounded-xl border border-destructive/40 bg-destructive/10 px-4 py-3 text-sm text-destructive-ink">{error}</div>
      )}
      {desktopHandoffDone ? <VaultHandoffDone session={desktopHandoff?.session ?? null} /> : null}
      {canReadVaultState ? <AvaultAuthorizationNotice /> : null}
      {canUseVaultSecrets ? (
        <PendingRequestsSection
          onResolved={onRequestResolved}
          focusRequestId={step?.kind === 'request' ? step.requestId : null}
          focusStartProtected={step?.kind === 'request' && step.startProtected}
          onFocusRequestOpened={clearStep}
        />
      ) : null}
      {canReadVaultState && grants.length > 0 && (
        <div className="flex flex-col gap-2">
          <div className="flex items-center gap-2 px-1">
            <ShieldCheck className="size-4 text-mint-ink" />
            <span className="text-sm font-semibold">{t('vaults.grants.title')}</span>
            <Badge variant="secondary">{grants.length}</Badge>
            <span className="hidden text-xs text-muted sm:inline">{t('vaults.grants.subtitle')}</span>
          </div>
          <div className="flex flex-wrap gap-2">
            {grants.map((g) => (
              <GrantChip key={g.id} grant={g} now={now} onRevoke={canUseVaultSecrets ? onRevokeGrant : undefined} />
            ))}
          </div>
        </div>
      )}
      <div className="flex flex-col gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <SearchBox
            ref={searchRef}
            value={query}
            onValueChange={handleQueryChange}
            onCompositionStart={cancelUrlSync}
            onBlur={() => { if (urlSyncTimerRef.current !== undefined) syncQueryToUrl(desiredQueryRef.current); }}
            onClear={clearSearch}
            clearOnEscape
            clearLabel={t('vaults.search.clear')}
            shortcut="/"
            aria-label={t('vaults.search.label')}
            placeholder={t('vaults.search.placeholder')}
            className="min-w-48 flex-1"
          />
          <MemoVaultTagDropdown secrets={secrets} selected={selected} onToggle={toggleTag} onClear={clearTagFilters} />
          <SegmentedRadio
            value={quick}
            options={quickFilterOptions}
            ariaLabel={t('vaults.filter.quick')}
            onChange={onQuickFilterChange}
            // One text size across the toolbar row (13px, the Tags button's): the
            // segmented items default to 12px.
            className="h-auto min-h-9 max-w-full flex-wrap [&>button]:text-[13px]"
          />
          <Select aria-label={t('vaults.sort.label')} value={sort} onChange={onSortChange} wrapperClassName="w-auto" className="text-[13px]">
            {SORT_ORDERS.map((value) => <option key={value} value={value}>{t(`vaults.sort.${value}`)}</option>)}
          </Select>
        </div>
        <div className="flex min-h-6 flex-wrap items-center gap-1.5 text-xs text-muted">
          <span role="status" className="tabular-nums">
            {!listed ? null : hasActiveFilter
              ? t('vaults.search.filtered', { visible: visibleSecrets.length, total: secrets.length })
              : t('vaults.search.count', { count: secrets.length })}
          </span>
          {selected.map((tag) => <MemoVaultFilterTag key={tag} tag={tag} active onToggle={toggleTag} removable />)}
          {hasActiveFilter ? <Button variant="ghost" size="sm" onClick={clearFilters}>{t('vaults.filter.clearAll')}</Button> : null}
        </div>
      </div>
      {listFailed ? (
        <ReadFailed
          older={listed}
          busy={loading || syncingSources}
          onRetry={() => { void handleManualRefresh(); }}
        />
      ) : null}
      {!listed ? (
        listFailed ? null : (
          <div className="flex items-center gap-2 px-1 text-sm text-muted">
            <Loader2 className="size-4 animate-spin" />
            {t('vaults.loading')}
          </div>
        )
      ) : secrets.length === 0 && sources.length === 0 ? (
        canUseVaultSecrets ? (
          <div className="flex flex-col items-center gap-4 rounded-2xl border border-edge bg-surface px-6 py-12 text-center shadow-elevation-0">
            <span className="flex size-12 items-center justify-center rounded-2xl bg-accent/10 text-accent-ink">
              <KeyRound className="size-6" />
            </span>
            <div className="flex max-w-md flex-col gap-1">
              <span className="text-base font-semibold text-foreground">{t('vaults.envImport.emptyTitle')}</span>
              <span className="text-xs leading-relaxed text-muted">
                {t(canConnectOnePassword ? 'vaults.onepassword.emptyBody' : 'vaults.envImport.emptyBody')}
              </span>
            </div>
            <div className="flex flex-wrap items-center justify-center gap-2.5">
              <Button type="button" onClick={() => setAdding({ startProtected: false })}>
                <Plus className="size-4" />
                {t('vaults.add')}
              </Button>
              <Button type="button" variant="secondary" onClick={() => setImporting({})}>
                <FileUp className="size-4" />
                {t('vaults.envImport.emptyImportCta')}
              </Button>
            </div>
          </div>
        ) : (
          <div className="rounded-2xl border border-edge bg-surface p-8 text-center text-sm text-muted shadow-elevation-0">{t('vaults.empty')}</div>
        )
      ) : hasActiveFilter && visibleSecrets.length === 0 ? (
        <div className="flex flex-col items-center gap-2 rounded-2xl border border-edge bg-surface p-8 text-center text-sm text-muted shadow-elevation-0">
          {t('vaults.filter.empty')}
          <Button variant="ghost" size="sm" onClick={clearFilters}>{t('vaults.filter.reset')}</Button>
        </div>
      ) : (
        <>
          {renderedSecrets.length > 0 ? (
            <>
              <ul aria-label={t('vaults.title')} className="flex flex-col gap-2">
                {renderedSecrets.map((s) => (
                  <SecretRow
                    key={s.name}
                    secret={s}
                    terms={terms}
                    now={isTemporaryVaultSecret(s) ? now : s.last_used_at ? minuteNow : 0}
                    selected={selected}
                    onToggleTag={toggleTag}
                    onEdit={onEdit}
                    onDelete={onDelete}
                    onReveal={revealSecret}
                    onRevealStandard={revealStandard}
                    onViewTotp={onViewTotp}
                    onPrepareTotpChip={onPrepareTotpChip}
                    onCancelTotpChipPrepare={onCancelTotpChipPrepare}
                    onUpgradeStandard={onUpgradeStandard}
                    totpStandardSupported={Boolean(vaultCapabilities.totp_standard)}
                    totpProtectedSupported={Boolean(vaultCapabilities.totp_protected)}
                    isInstanceOwner={isInstanceOwner}
                    canManage={canManageVaultSecrets}
                    canUse={canUseVaultSecrets}
                    onOpenWallet={onOpenWallet}
                    menuOpen={s.name === menuSecret}
                    revealPreparing={(s.name === menuRevealKey?.name && revealPreparing) || (s.name === menuStandardRevealName && !revealSandboxReady)}
                    onMenuOpenChange={onMenuOpenChange}
                    passkeyHandoff={passkeyHandoff}
                  />
                ))}
              </ul>
              {hasMoreSecrets ? (
                <div ref={secretsSentinelRef} className="flex justify-center py-2">
                  <Button type="button" variant="outline" size="xs" onClick={loadMoreSecrets}>
                    {t('workbench.inbox.loadMore')}
                  </Button>
                </div>
              ) : null}
            </>
          ) : null}
          {sources.map((source) => {
            const accountState = accountStateFromCode(source.last_code);
            const until =
              accountState === 'limit'
                ? formatRetryUntil(source.retry_after_secs, t, now, sourcesFetchedAt)
                : null;
            const fallbackError =
              accountState === 'error'
                ? onePasswordAccountErrorMessage(t, source.last_code)
                : null;
            const errorHint =
              source.last_code === 'pipe_untrusted' ? (
                <InfoHint
                  label={t('vaults.onepassword.errors.pipe_untrusted_hint_label')}
                  content={t('vaults.onepassword.errors.pipe_untrusted_hint')}
                />
              ) : null;
            const allSourceVaultLabels = source.vaults.map(
              (v) => vaultDisplayTitles.get(`${source.source_id}:${v.id}`) ?? v.title,
            );
            const visibleVaults = hasActiveFilter
              ? source.vaults.filter(
                  (v) => (opVisibleByGroup.get(`${source.source_id}:${v.id}`)?.length ?? 0) > 0,
                )
              : source.vaults;
            if (visibleVaults.length === 0) return null;
            return (
              <VaultOnePasswordAccount
                key={source.source_id}
                state={accountState}
                until={until}
                errorMessage={fallbackError}
                errorHint={errorHint}
                canReplace={canConnectOnePassword}
                onReplace={() => onOpenOpReplace(source.source_id)}
              >
                {visibleVaults.map((vaultItem) => {
                  const key = `${source.source_id}:${vaultItem.id}`;
                  const vaultLabel = vaultDisplayTitles.get(key) ?? vaultItem.title;
                  const groupEntries = opVisibleByGroup.get(key) ?? [];
                  const badgeCount = hasActiveFilter
                    ? groupEntries.length
                    : groupEntries.length || vaultItem.active_items;
                  return (
                    <VaultOnePasswordGroup
                      key={vaultItem.id}
                      vaultLabel={vaultLabel}
                      count={badgeCount}
                      state={vaultItem.state}
                      dim={accountState !== 'ok'}
                      entries={groupEntries}
                      listResetKey={listResetKey}
                      pinnedEntryName={opEntryDialog?.open ? opEntryDialog.secret.name : pinnedSecretName}
                      terms={terms}
                      now={minuteNow}
                      selectedTags={selected}
                      canEdit={canManageVaultSecrets}
                      onToggleTag={toggleTag}
                      onOpenEntry={onOpenOpEntry}
                      canManage={canManageOnePassword}
                      canReplace={canConnectOnePassword}
                      onReplace={(trigger) => onOpenOpReplace(source.source_id, trigger)}
                      onDisconnect={(trigger) =>
                        onOpenOpDisconnect(source.source_id, allSourceVaultLabels, trigger)
                      }
                    />
                  );
                })}
              </VaultOnePasswordAccount>
            );
          })}
        </>
      )}
      {canReadVaultState && showAudit && (
        <div className="rounded-2xl border border-edge bg-surface p-4 shadow-elevation-0">
          <div className="mb-2 text-sm font-semibold">{t('vaults.audit.title')}</div>
          {auditFailed ? <ReadFailed older={audit !== null} onRetry={readAudit} /> : null}
          {audit === null ? (
            auditFailed ? null : <div className="text-sm text-muted">{t('common.loading')}</div>
          ) : audit.length === 0 ? (
            <div className="text-sm text-muted">{t('vaults.audit.empty')}</div>
          ) : (
            <ul className="flex flex-col gap-1.5">
              {audit.map((e) => (
                <li key={e.id} className="flex items-center gap-2 text-xs">
                  <Badge variant="secondary">{e.event}</Badge>
                  {e.secret_name ? <span className="font-mono">{e.secret_name}</span> : null}
                  {signedUnread(e) ? <Badge variant="warning">{t('vaults.audit.digestOnly')}</Badge> : null}
                  <span className="ml-auto text-muted">{new Date(e.ts).toLocaleString()}</span>
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
      {canManageVaultSecrets ? (
        <LazyDialogSlot
          open={showSettings}
          render={() => (
            <VaultSettingsDialog
              open={showSettings}
              onOpenChange={handleSettingsOpenChange}
              initialFlowOutcome={settingsFlowOutcome}
              onPasskeyStatusChange={setPasskeyStatusOverride}
            />
          )}
        />
      ) : null}
      {canUseVaultSecrets && totpTarget ? (
        <VaultTotpRevealDialog
          open
          onOpenChange={(o) => {
            if (!o) setTotpTarget(null);
          }}
          secretName={totpTarget.secretName}
          field={totpTarget.field}
        />
      ) : null}
      {canManageVaultSecrets && standardReveal ? (
        <VaultStandardRevealDialog
          open
          onClose={() => setStandardReveal(null)}
          secretName={standardReveal.secret}
          description={standardReveal.description}
          defaultField={standardReveal.defaultField}
          items={standardReveal.items}
        />
      ) : null}
      {isInstanceOwner && standardUpgrade ? (
        <VaultStandardUpgradeDialog
          open
          secretName={standardUpgrade.secret.name}
          description={standardUpgrade.secret.description}
          secretKind={standardUpgrade.secret.kind === 'keypair' ? 'keypair' : 'static'}
          isWallet={isHdWallet(standardUpgrade.secret)}
          accountCount={Array.isArray(standardUpgrade.secret.accounts) ? standardUpgrade.secret.accounts.length : 1}
          fieldCount={vaultFieldNames(standardUpgrade.secret).length}
          hasTotp={standardUpgrade.secret.kind !== 'keypair' && vaultTotpFields(standardUpgrade.secret).length > 0}
          tags={standardUpgrade.secret.tags ?? []}
          step={standardUpgrade.staged ? 2 : 1}
          needsSetup={standardUpgrade.needsSetup}
          walCleanupPending={Boolean(standardUpgrade.walCleanupPending)}
          busy={standardUpgrade.busy}
          error={standardUpgrade.error}
          onConfirm={() => { void confirmUpgradeStandard(); }}
          onClose={closeStandardUpgrade}
        />
      ) : null}
      {canManageVaultSecrets && standardRevealSetup ? (
        <VaultStandardRevealSetupDialog
          open
          secretName={standardRevealSetup.secretName}
          busy={standardRevealSetup.busy}
          error={standardRevealSetup.error}
          onClose={() => setStandardRevealSetup(null)}
          onStartSetup={() => {
            setStandardRevealSetup((prev) => (prev ? { ...prev, busy: true, error: null } : prev));
            void vault.setupPasskey()
              .then(() => {
                setStandardRevealSetup(null);
                showToast(t('vaults.standardReveal.setupDone'), 'success');
              })
              .catch((err: unknown) => {
                setStandardRevealSetup((prev) =>
                  prev
                    ? {
                        ...prev,
                        busy: false,
                        error: vaultErrorMessage(t, err, t('vaults.standardReveal.errors.failed')),
                      }
                    : prev,
                );
              });
          }}
        />
      ) : null}
      {canUseVaultSecrets ? (
        <LazyDialogSlot
          open={importing != null}
          render={() => (
            <VaultEnvImportDialog
              open={importing != null}
              startProtected={importing?.startProtected}
              canConnectOnePassword={canConnectOnePassword}
              onOpenChange={(o) => {
                if (!o) setImporting(null);
              }}
              existingSecrets={secrets}
              canUpdateExisting={canManageVaultSecrets}
              onImported={(name) => {
                if (importing?.desktopHandoff) setDesktopHandoffDone(true);
                setPinnedSecretName(name);
                showToast(t('vaults.saved', { name }), 'success');
                void refresh({ cache: false });
              }}
              onOnePasswordConnected={() => {
                void refresh({ cache: false });
              }}
            />
          )}
        />
      ) : null}
      {canConnectOnePassword && opReplaceDialog ? (
        <LazyDialogSlot
          open={opReplaceDialog.open}
          render={() => (
            <VaultOnePasswordConnectDialog
              key={opReplaceDialog.seq}
              open={opReplaceDialog.open}
              replaceSourceId={opReplaceDialog.sourceId}
              onOpenChange={(o) => {
                if (!o) setOpReplaceDialog((prev) => (prev ? { ...prev, open: false } : null));
              }}
              onConnected={() => {
                void refresh({ cache: false });
              }}
              onCloseAutoFocus={onOpDialogCloseAutoFocus}
            />
          )}
        />
      ) : null}
      {canManageOnePassword && opDisconnectDialog ? (
        <LazyDialogSlot
          open={opDisconnectDialog.open}
          render={() => (
            <VaultOnePasswordDisconnectDialog
              open={opDisconnectDialog.open}
              sourceId={opDisconnectDialog.sourceId}
              vaults={opDisconnectDialog.vaults}
              onOpenChange={(o) => {
                if (!o) setOpDisconnectDialog((prev) => (prev ? { ...prev, open: false } : null));
              }}
              onDisconnected={() => {
                setOpDisconnectDialog((prev) => (prev ? { ...prev, open: false } : null));
                void refresh({ cache: false });
              }}
              onCloseAutoFocus={onOpDialogCloseAutoFocus}
            />
          )}
        />
      ) : null}
      {opEntryDialog ? (
        <VaultOnePasswordEntryDialog
          key={`${opEntryDialog.secret.name}:${opEntryDialog.seq}`}
          open={opEntryDialog.open}
          secret={secretsByName.get(opEntryDialog.secret.name) ?? opEntryDialog.secret}
          vaultTitle={opEntryDialog.vaultTitle}
          existingSecrets={secrets}
          canManage={canManageVaultSecrets}
          onOpenChange={(o) => {
            if (!o) setOpEntryDialog((prev) => (prev ? { ...prev, open: false } : null));
          }}
          onSecretLoaded={(updated) => {
            setSecrets((prev) => prev.map((item) => (item.name === updated.name ? updated : item)));
          }}
          onSaved={(name) => {
            setOpEntryDialog((prev) => (prev ? { ...prev, open: false } : null));
            setPinnedSecretName(name);
            showToast(t('vaults.saved', { name }), 'success');
            void refresh({ cache: false });
          }}
          onCloseAutoFocus={onOpDialogCloseAutoFocus}
        />
      ) : null}
      {canUseVaultSecrets ? (
        <LazyDialogSlot
          open={adding != null}
          render={() => (
            <VaultSecretDialog
              open={adding != null}
              name={adding?.name}
              startProtected={adding?.startProtected}
              onOpenChange={(o) => {
                if (!o) setAdding(null);
              }}
              onCreated={(name, reason) => {
                if (adding?.desktopHandoff) setDesktopHandoffDone(true);
                setAdding(null);
                setPinnedSecretName(name);
                // Only an Add for a name an agent asked for treats an existing secret as provided.
                if (reason !== 'already_exists') showToast(t('vaults.created', { name }), 'success');
                refresh();
              }}
            />
          )}
        />
      ) : null}
      {canManageVaultSecrets ? (
        <LazyDialogSlot
          open={editTarget != null}
          render={() => (
            <VaultSecretDialog
              open={editTarget != null}
              editSecret={activeEditSecret}
              onOpenChange={(o) => {
                if (!o) setEditTarget(null);
              }}
              onCancel={() => setEditTarget(null)}
              onCreated={() => setEditTarget(null)}
              onSaved={(name) => {
                if (desktopHandoff?.step.kind === 'edit' && desktopHandoff.step.secretName === name) setDesktopHandoffDone(true);
                setEditTarget(null);
                setPinnedSecretName(name);
                showToast(t('vaults.saved', { name }), 'success');
                refresh();
              }}
            />
          )}
        />
      ) : null}
      <LazyDialogSlot
        open={canManageVaultSecrets && activeDeleteTarget != null}
        render={() => (
          <ConfirmDialog
            open={canManageVaultSecrets && activeDeleteTarget != null}
            onOpenChange={(open) => {
              if (!open) setDeleteTarget(null);
            }}
            destructive
            title={t('vaults.deleteDialog.title', { name: activeDeleteTarget?.name ?? '' })}
            description={t('vaults.deleteDialog.description')}
            confirmLabel={t('common.delete')}
            holdSeconds={!isTemporaryVaultSecret(activeDeleteTarget) && (activeDeleteTarget?.kind === 'keypair' || activeDeleteTarget?.protection === 'protected') ? 5 : 0}
            onConfirm={confirmDelete}
          >
            {activeDeleteTarget?.kind === 'keypair' ? (
              <div className="flex flex-col gap-2 rounded-[10px] border border-destructive/30 bg-destructive/5 px-3 py-2.5 text-[12.5px] leading-snug text-foreground">
                <span className="flex items-start gap-2">
                  <AlertTriangle className="mt-0.5 size-4 shrink-0 text-destructive-ink" />
                  <span>{t('vaults.deleteDialog.keypairIrreversible')}</span>
                </span>
                <span className="flex items-start gap-2">
                  <Wallet className="mt-0.5 size-4 shrink-0 text-destructive-ink" />
                  <span>{t('vaults.deleteDialog.keypairFunds')}</span>
                </span>
              </div>
            ) : null}
            {!isTemporaryVaultSecret(activeDeleteTarget) && activeDeleteTarget?.protection === 'protected' ? (
              <div className="flex flex-col gap-2 rounded-[10px] border border-gold/30 bg-gold/5 px-3 py-2.5 text-[12.5px] leading-snug text-foreground">
                <span className="flex items-start gap-2">
                  <ShieldCheck className="mt-0.5 size-4 shrink-0 text-gold-ink" />
                  <span>{t('vaults.deleteDialog.protectedUnlockNote')}</span>
                </span>
              </div>
            ) : null}
          </ConfirmDialog>
        )}
      />
      {openWallet && isHdWallet(openWallet) && !isHdWalletBlocked(openWallet.name) ? (
        <VaultHdWalletDialog
          secret={openWallet}
          open
          onOpenChange={(open) => { if (!open) setWalletName(null); }}
          onChanged={(next) => setSecrets((prev) => prev.map((secret) => (secret.name === next.name ? next : secret)))}
        />
      ) : null}
    </div>
  );
};
