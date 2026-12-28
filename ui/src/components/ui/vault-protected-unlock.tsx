import { useCallback, useEffect, useId, useRef, useState } from 'react';
import { ExternalLink, Fingerprint, KeyRound, Loader2, Lock, RefreshCw, ScanFace, ShieldCheck, Sparkles } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';

import type { VaultPasskeyKeySummary, VaultPasskeyStatus } from '@/context/ApiContext';
import { useOptionalApi } from '@/context/apiContextInstance';
import { useLatestRef } from '@/lib/useLatestRef';
import { isVaultPasskeyFallback, useVaultPasskeyHandoff, useVaultPasskeyPrfFallback } from '@/lib/vaultBrowserHandoff';
import { vaultEntryIssue } from '@/lib/vaultEntry';
import { VaultEntryNotice } from './vault-entry-notice';
import { vaultErrorMessage } from '@/lib/vaultErrors';
import {
  formatVaultPasskeyName,
  formatVaultPasskeyShort,
  getProtectedVaultCopies,
  getProtectedVaultWrapMeta,
  reportProtectedPasskeyDrifted,
  type ParsedWrapMetaCopy,
} from '@/lib/vaultPasskeys';
import { passkeyResetFailureMessage, shouldRefreshPasskeyAfterResetError } from '@/lib/vaultPasskeyReset';
import type { useProtectedVault } from '@/lib/useProtectedVault';
import { isTwoPasskeysManagementEnabled } from '@/lib/vaultTwoPasskeysGate';
import { Badge } from './badge';
import { Button } from './button';
import { Dialog, DialogContent, DialogTitle } from './dialog';
import {
  VaultPasskeyDialogFoot,
  VaultPasskeyDialogHead,
  VaultPasskeyLostView,
  VaultPasskeyResetConfirmView,
  VaultPasskeySection,
} from './vault-passkey-views';

type Vault = ReturnType<typeof useProtectedVault>;

type UnlockFailoverState =
  | {
      kind: 'prf-mismatch-other';
      failedIndex: number;
      otherIndex: number;
      otherCredentialId: string;
    }
  | {
      /** Non-failure alternative (user cancel, wrong key, UV missing): keeps the normal Unlock button
       *  and offers the other passkey as a second choice without marking any key as broken. */
      kind: 'secondary-other';
      otherIndex: number;
      otherCredentialId: string;
    }
  | {
      kind: 'none-open';
      only: boolean;
    };

function extractErrorCode(err: unknown): string | null {
  if (typeof err === 'object' && err !== null && 'code' in err && typeof err.code === 'string' && err.code) {
    return err.code;
  }
  return null;
}

function extractMatchedCopyIndices(err: unknown): number[] {
  if (typeof err !== 'object' || err === null) return [];
  const seen = new Set<number>();
  if ('driftedCopyIndices' in err && Array.isArray((err as { driftedCopyIndices?: unknown }).driftedCopyIndices)) {
    for (const item of (err as { driftedCopyIndices: unknown[] }).driftedCopyIndices) {
      if (typeof item === 'number' && Number.isInteger(item) && item >= 0) seen.add(item);
    }
  }
  if ('diagnostics' in err) {
    const diag = (err as { diagnostics?: unknown }).diagnostics;
    if (typeof diag === 'object' && diag !== null) {
      const idx = (diag as { copy_index?: unknown }).copy_index;
      if (typeof idx === 'number' && Number.isInteger(idx) && idx >= 0) seen.add(idx);
    }
  }
  return Array.from(seen).sort((a, b) => a - b);
}

/** Map thrown codes / WebAuthn DOMExceptions to a friendly localized message. `setup`: the panel is
 *  setting up a first passkey (where a new one can be saved elsewhere), not unlocking with one. */
function friendlyError(t: TFunction, raw: string, setup: boolean): string {
  if (raw === 'passkey_wrong_credential' || raw === 'passkey_uv_missing' || raw === 'passkey_prf_mismatch') {
    return t(`errors.${raw}`);
  }
  if (raw.includes('passkey-prf-unavailable')) {
    return t(setup ? 'vaults.protectedUnlock.errors.prfUnavailable' : 'vaults.protectedUnlock.errors.prfUnavailableUnlock');
  }
  if (
    raw.includes('passkey-cancelled')
    || raw.includes('operation-cancelled')
    || raw.includes('NotAllowed')
    || raw.includes('AbortError')
  ) {
    return t('vaults.protectedUnlock.errors.cancelled');
  }
  if (raw.includes('passkey-not-configured')) return t('vaults.protectedUnlock.errors.noPasskey');
  if (raw.includes('vault-already-initialized')) return t('vaults.protectedUnlock.errors.alreadyInitialized');
  if (raw.includes('vmk-discovery-failed')) return t('vaults.protectedUnlock.errors.discoveryFailed');
  // unwrapVmk throws when no copy decrypts → wrong factor.
  if (raw.includes('decrypt') || raw.includes('No matching') || raw.includes('wrap')) {
    return t('vaults.protectedUnlock.errors.wrongFactor');
  }
  return raw;
}

const PANEL = 'flex flex-col gap-4 rounded-2xl border border-edge bg-surface px-6 pb-5 pt-6 shadow-elevation-0';

/**
 * Protected-tier setup / unlock panel (ui/design: vault/protected-unlock/setup and
 * vault/protected-unlock/unlock). The panel is form-free: it often lives inside the create dialog's own `<form>`,
 * so a nested `<form>` here would be invalid HTML and (in practice) trigger a full-page reload.
 * Every action is a button `onClick`. The unlocked VMK is cached for the session by
 * {@link useProtectedVault}.
 *
 * `secretName` is shown in the unlock subtitle ("<NAME> is protected …"); it is optional
 * because the create-dialog gating step has no single secret name yet. Where passkeys can't run,
 * including a desktop app whose in-app passkey step already failed on this page, setup and unlock
 * continue in the browser, where `onContinueInBrowser` reopens the caller's flow.
 */
export const VaultProtectedUnlock: React.FC<{
  vault: Vault;
  secretName?: string;
  onContinueInBrowser?: () => void;
  onOpenSettings?: () => void;
  onDismiss?: () => void;
  /** Settings suspends the dialog and clears its unsaved form inputs. */
  warnDraftDiscard?: boolean;
}> = ({ vault, secretName, onContinueInBrowser, onOpenSettings, onDismiss, warnDraftDiscard }) => {
  const { t, i18n } = useTranslation();
  const api = useOptionalApi();
  const [busy, setBusy] = useState(false);
  // Passkey-only setup has no recovery fallback yet, so a lost passkey is
  // unrecoverable — gate the recommended action behind an explicit ack.
  const [ackLoss, setAckLoss] = useState(false);
  const [lostOpen, setLostOpen] = useState(false);
  const [lostView, setLostView] = useState<'lost' | 'reset-confirm'>('lost');
  const [lostLoading, setLostLoading] = useState(false);
  const [lostLoadError, setLostLoadError] = useState<string | null>(null);
  const [lostPasskey, setLostPasskey] = useState<VaultPasskeyStatus | null>(null);
  const [resetting, setResetting] = useState(false);
  const [resetError, setResetError] = useState<string | null>(null);
  const [failover, setFailover] = useState<UnlockFailoverState | null>(null);
  const [knownKeys, setKnownKeys] = useState<VaultPasskeyKeySummary[] | null>(null);
  const failedCopyIndicesRef = useRef<Set<number>>(new Set());
  const lostOpenRef = useLatestRef(lostOpen);
  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);
  const handoff = useVaultPasskeyHandoff();
  const prfFallback = useVaultPasskeyPrfFallback();

  const loadKnownKeysBestEffort = useCallback(() => {
    if (knownKeys !== null || !api || typeof api.getVaultSettings !== 'function') return;
    void api
      .getVaultSettings()
      .then((res) => {
        if (!mountedRef.current) return;
        const keys = res?.ok && res.passkey?.is_owner && Array.isArray(res.passkey.keys) ? res.passkey.keys : [];
        setKnownKeys(keys);
      })
      .catch(() => {
        // Best-effort naming; falls back cleanly to generic label.
      });
  }, [api, knownKeys]);

  const loadLostPasskey = useCallback(
    async ({ silent }: { silent: boolean }) => {
      if (!api) {
        if (!silent) setLostLoadError(t('vaults.settings.loadFailed'));
        return;
      }
      if (!silent) {
        setLostLoading(true);
        setLostLoadError(null);
      }
      try {
        const res = await api.getVaultSettings();
        if (!lostOpenRef.current) return;
        if (res?.ok && res.passkey) {
          setLostPasskey(res.passkey);
        } else if (!silent) {
          setLostLoadError(res?.message || t('vaults.settings.loadFailed'));
        }
      } catch (err: unknown) {
        if (!lostOpenRef.current) return;
        if (!silent) setLostLoadError(err instanceof Error ? err.message : String(err));
      } finally {
        if (!silent && lostOpenRef.current) setLostLoading(false);
      }
    },
    [api, lostOpenRef, t],
  );

  const handleLostOpenChange = (nextOpen: boolean) => {
    lostOpenRef.current = nextOpen;
    setLostOpen(nextOpen);
    setLostView('lost');
    setLostLoadError(null);
    setResetError(null);
    if (nextOpen) {
      setLostPasskey(null);
      void loadLostPasskey({ silent: false });
    } else {
      setLostLoading(false);
    }
  };

  const confirmPasskeyReset = async () => {
    if (resetting || !api) return;
    setResetting(true);
    setResetError(null);
    try {
      const res = await api.resetVaultPasskey();
      if (res?.ok) vault.clearAfterPasskeyReset();
      if (!lostOpenRef.current) return;
      if (!res?.ok) {
        setResetError(passkeyResetFailureMessage(t, res));
        if (shouldRefreshPasskeyAfterResetError(res?.code)) void loadLostPasskey({ silent: true });
        return;
      }
      setLostOpen(false);
    } catch (err: unknown) {
      if (!lostOpenRef.current) return;
      setResetError(passkeyResetFailureMessage(t, err));
      const code = typeof err === 'object' && err !== null && 'code' in err ? err.code : null;
      if (shouldRefreshPasskeyAfterResetError(code)) void loadLostPasskey({ silent: true });
    } finally {
      if (mountedRef.current) setResetting(false);
    }
  };

  const run = async (fn: () => Promise<void>) => {
    setBusy(true);
    vault.setError(null);
    try {
      await fn();
      failedCopyIndicesRef.current.clear();
      setFailover(null);
    } catch (err) {
      // This attempt moved the app to the browser hand-off, whose note now says what happened.
      if (isVaultPasskeyFallback(err)) return;
      vault.setError(friendlyError(t, vaultErrorMessage(t, err, String(err)), vault.status === 'needs-setup'));
    } finally {
      setBusy(false);
    }
  };

  const runUnlock = async (options?: { preferredCredentialId?: string; resetAttempts?: boolean }) => {
    if (options?.resetAttempts) {
      failedCopyIndicesRef.current.clear();
      setFailover(null);
    }
    setBusy(true);
    vault.setError(null);
    const copies: ParsedWrapMetaCopy[] = getProtectedVaultCopies();
    const attemptedWrapMeta = getProtectedVaultWrapMeta();
    try {
      if (options?.preferredCredentialId) {
        await vault.unlockPasskey({ preferredCredentialId: options.preferredCredentialId });
      } else {
        await vault.unlockPasskey();
      }
      failedCopyIndicesRef.current.clear();
      setFailover(null);
    } catch (err) {
      if (isVaultPasskeyFallback(err)) return;
      const code = extractErrorCode(err);
      const matchedIndices = extractMatchedCopyIndices(err).filter((idx) => idx < copies.length);
      if (code === 'passkey_prf_mismatch' && matchedIndices.length > 0 && api) {
        for (const idx of matchedIndices) {
          void reportProtectedPasskeyDrifted(api, idx, attemptedWrapMeta);
        }
      }

      if (copies.length >= 2) {
        loadKnownKeysBestEffort();
        const triedIndex =
          matchedIndices.length > 0
            ? matchedIndices[0]
            : options?.preferredCredentialId
              ? copies.findIndex((copy) => copy.credentialId === options.preferredCredentialId)
              : failedCopyIndicesRef.current.has(0)
                ? 1
                : 0;
        const currentIdx = triedIndex >= 0 ? triedIndex : 0;

        // ONLY `passkey_prf_mismatch` may mark a passkey as failed, and "neither passkey can open"
        // requires `passkey_prf_mismatch` from BOTH keys. Cancelling Face ID / wrong key / UV missing
        // NEVER marks a key as failed — it keeps the normal Unlock button and offers the other key
        // as a secondary option.
        if (code === 'passkey_prf_mismatch') {
          // Steward guard: when `passkey_prf_mismatch` omits `copy_index` (e.g. `factor_match !== 'matched'`),
          // NEVER guess from `preferredCredentialId` or index `0` to blame a named key — show an
          // unnamed error and keep BOTH keys selectable!
          if (matchedIndices.length === 0) {
            if (failedCopyIndicesRef.current.size === 0) {
              setFailover(null);
            }
            vault.setError(friendlyError(t, vaultErrorMessage(t, err, String(err), i18n?.language), false));
            return;
          }
          for (const idx of matchedIndices) {
            failedCopyIndicesRef.current.add(idx);
          }
          const otherCopy = copies.find(
            (copy) => !failedCopyIndicesRef.current.has(copy.index) && copy.credentialId,
          );
          if (otherCopy?.credentialId) {
            setFailover({
              kind: 'prf-mismatch-other',
              failedIndex: matchedIndices[matchedIndices.length - 1],
              otherIndex: otherCopy.index,
              otherCredentialId: otherCopy.credentialId,
            });
            return;
          }
          setFailover({ kind: 'none-open', only: false });
          return;
        }

        // If an earlier attempt already proved one passkey drifted (`passkey_prf_mismatch`),
        // cancelling or failing a retry on the remaining key MUST keep the `prf-mismatch-other`
        // card (pointing to the remaining working key) instead of forgetting the failure and
        // offering the drifted passkey back. Stay silent ONLY on user cancel; display real errors
        // (timeout, popup load failure, etc.) on the card so the button doesn't silently stop.
        if (failedCopyIndicesRef.current.size > 0) {
          const failedIndex = Array.from(failedCopyIndicesRef.current)[0];
          const remainingCopy = copies.find(
            (copy) => !failedCopyIndicesRef.current.has(copy.index) && copy.credentialId,
          );
          if (remainingCopy?.credentialId) {
            setFailover({
              kind: 'prf-mismatch-other',
              failedIndex,
              otherIndex: remainingCopy.index,
              otherCredentialId: remainingCopy.credentialId,
            });
          } else {
            setFailover({ kind: 'none-open', only: false });
          }
          const rawMessage = err instanceof Error ? err.message : String(err ?? '');
          const isCancel =
            code === 'passkey_cancelled'
            || code === 'authorization_cancelled'
            || code === 'authorization_window_closed'
            || (code === 'unlock_failed' && rawMessage.includes('operation-cancelled'));
          if (!isCancel) {
            vault.setError(friendlyError(t, vaultErrorMessage(t, err, String(err), i18n?.language), false));
          }
          return;
        }

        const otherCopy = copies.find((copy) => copy.index !== currentIdx && copy.credentialId);
        if (otherCopy?.credentialId) {
          setFailover({
            kind: 'secondary-other',
            otherIndex: otherCopy.index,
            otherCredentialId: otherCopy.credentialId,
          });
        }
        vault.setError(friendlyError(t, vaultErrorMessage(t, err, String(err), i18n?.language), false));
        return;
      }

      if (code === 'passkey_prf_mismatch' && copies.length === 1) {
        setFailover({ kind: 'none-open', only: true });
        return;
      }

      vault.setError(friendlyError(t, vaultErrorMessage(t, err, String(err), i18n?.language), false));
    } finally {
      setBusy(false);
    }
  };

  const issue = vaultEntryIssue();
  const inBrowser = issue === 'desktop';
  // When a failed in-app step moves this panel to the browser hand-off, the control the user pressed
  // (Add a passkey, Unlock, a seed-phrase wallet's launch button) is gone and focus falls to the page.
  // Land it on the hand-off's action instead. Focus that is still somewhere is left where it is.
  const handoffButton = useRef<HTMLButtonElement>(null);
  const handoffNoteId = useId();
  const showsFallback = inBrowser && handoff === 'fallback';
  useEffect(() => {
    const button = handoffButton.current;
    if (!showsFallback || !button) return;
    const active = document.activeElement;
    if (active && active !== document.body) return;
    button.focus({ preventScroll: true });
    button.scrollIntoView?.({ block: 'nearest' });
  }, [showsFallback, vault.status]);
  if (issue && !inBrowser) {
    return <div className="flex flex-col gap-3">
      <VaultEntryNotice issue={issue} warnDraftDiscard={warnDraftDiscard} />
      {onDismiss && <Button type="button" variant="ghost" onClick={onDismiss}>{t('vaults.protectedUnlock.cancel')}</Button>}
    </div>;
  }

  // In the browser hand-off nothing runs here, so the only states are setting up or unlocking there;
  // an in-app attempt that failed may have left this page checking, unlocked or in error.
  const status = inBrowser && vault.status !== 'needs-setup' ? 'locked' : vault.status;

  if (status === 'checking') {
    return (
      <div className="flex items-center gap-2 rounded-2xl border border-edge bg-surface px-4 py-3 text-sm text-muted shadow-elevation-0">
        <Loader2 className="size-4 animate-spin" />
        {t('vaults.protectedUnlock.checking')}
      </div>
    );
  }

  if (status === 'error') {
    return (
      <div className="flex flex-col gap-2 rounded-2xl border border-destructive/40 bg-destructive/10 px-4 py-3 text-sm">
        <span className="font-medium text-destructive-ink">{t('vaults.protectedUnlock.errorTitle')}</span>
        {vault.error && <span className="text-xs text-destructive-ink">{friendlyError(t, vault.error, false)}</span>}
        <Button type="button" variant="secondary" size="sm" className="self-start" onClick={() => run(vault.refresh)} disabled={busy}>
          {busy ? <Loader2 className="size-3.5 animate-spin" /> : <RefreshCw className="size-3.5" />}
          {t('vaults.protectedUnlock.retry')}
        </Button>
      </div>
    );
  }

  if (status === 'unlocked') {
    return (
      <div className="flex items-center gap-2 rounded-2xl border border-mint/40 bg-mint-soft px-4 py-3 text-sm text-mint-ink">
        <ShieldCheck className="size-4 shrink-0" />
        <span className="font-medium">{t('vaults.protectedUnlock.unlocked')}</span>
        <Button type="button" variant="ghost" size="sm" className="ml-auto h-7 text-muted" onClick={vault.lock} disabled={busy}>
          <Lock className="size-3.5" />
          {t('vaults.protectedUnlock.lock')}
        </Button>
      </div>
    );
  }

  const browserHandoff = (
    <div className="flex flex-col items-center gap-2.5">
      <span id={handoffNoteId} className="text-center text-[12px] leading-snug text-muted-foreground">{t(prfFallback ? 'vaults.protectedUnlock.browserPrfFallbackNote'
                : handoff === 'fallback' ? 'vaults.protectedUnlock.browserFallbackNote' : 'vaults.protectedUnlock.browserNote')}</span>
      <Button ref={handoffButton} type="button" variant="brand" className="w-full" aria-describedby={handoffNoteId} onClick={onContinueInBrowser}>
        <ExternalLink className="size-5" />
        {t('vaults.protectedUnlock.openInBrowser')}
      </Button>
    </div>
  );

  // ---- Setup (needs-setup): ui/design: vault/protected-unlock/setup -------------------
  if (status === 'needs-setup') {
    return (
      <div className={PANEL}>
        <div className="flex flex-col items-center gap-4">
          <span className="flex size-13 items-center justify-center rounded-2xl bg-mint-soft">
            <ShieldCheck className="size-7 text-mint-ink" />
          </span>
          <div className="flex flex-col items-center gap-1.5">
            <span className="text-center text-[17px] font-bold text-foreground">{t('vaults.protectedUnlock.setupTitle')}</span>
            <span className="max-w-sm text-center text-[13px] leading-snug text-muted-foreground">
              {t('vaults.protectedUnlock.setupSubtitle')}
            </span>
          </div>
        </div>

        {/* Ack sits ABOVE the button: the natural order is read-the-risk → check → the
            (now-enabled) Add-Passkey button right below it. The button gates on `ackLoss`. */}
        {!inBrowser && (
          <div className="flex flex-col gap-2 rounded-xl border border-gold/40 bg-gold/10 p-3">
            <span className="text-[11.5px] leading-snug text-gold-ink">
              {t(
                isTwoPasskeysManagementEnabled()
                  ? 'vaults.protectedUnlock.passkeyUnrecoverableWarningTwoKeys'
                  : 'vaults.protectedUnlock.passkeyUnrecoverableWarning',
              )}
            </span>
            <label className="flex items-start gap-2 text-[11.5px] leading-snug text-muted-foreground">
              <input type="checkbox" checked={ackLoss} onChange={(e) => setAckLoss(e.target.checked)} className="mt-0.5 shrink-0" />
              <span>
                {t(
                  isTwoPasskeysManagementEnabled()
                    ? 'vaults.protectedUnlock.passkeyAckTwoKeys'
                    : 'vaults.protectedUnlock.passkeyAck',
                )}
              </span>
            </label>
          </div>
        )}

        {inBrowser ? (
          browserHandoff
        ) : (
          <div className="flex flex-col items-center gap-2.5 rounded-xl border-[1.5px] border-mint bg-mint-soft p-4">
            <Badge variant="success" className="border-transparent bg-mint uppercase tracking-wide text-primary-foreground">
              <Sparkles className="size-3" />
              {t('vaults.protectedUnlock.recommended')}
            </Badge>
            <Button type="button" variant="brand" className="w-full" onClick={() => run(vault.setupPasskey)} disabled={busy || !ackLoss}>
              {busy ? <Loader2 className="size-5 animate-spin" /> : <ScanFace className="size-5" />}
              {t('vaults.protectedUnlock.addPasskey')}
            </Button>
            <span className="text-center text-[11.5px] text-muted-foreground">{t('vaults.protectedUnlock.passkeyCaption')}</span>
          </div>
        )}

        {onDismiss && (
          <button
            type="button"
            onClick={onDismiss}
            className="text-center text-[12.5px] font-medium text-muted-foreground transition-colors hover:text-foreground"
          >
            {t('vaults.protectedUnlock.maybeLater')}
          </button>
        )}

        {vault.error && <div className="text-center text-xs text-destructive-ink">{friendlyError(t, vault.error, true)}</div>}
      </div>
    );
  }

  // ---- Unlock (locked): ui/design: vault/protected-unlock/unlock, vault/two-passkeys-window/other-key & none-open ----
  const showUnlockPasskey = !inBrowser && vault.hasPasskey() && vault.passkeyUsableHere();
  const language = i18n?.language ?? 'en';
  // Length guard: only map `failover.failedIndex` / `otherIndex` onto `knownKeys[]` when the
  // server's ordered key list matches the current root's passkey copy count; otherwise fall back
  // to unnamed labels so a disabled/missing factor can never shift indices onto the wrong key!
  const rootCopyCount = getProtectedVaultCopies().length;
  const alignedKnownKeys =
    knownKeys && rootCopyCount > 0 && knownKeys.length === rootCopyCount ? knownKeys : null;
  const failedKey =
    failover?.kind === 'prf-mismatch-other' && alignedKnownKeys && alignedKnownKeys[failover.failedIndex]
      ? alignedKnownKeys[failover.failedIndex]
      : null;
  const otherKey =
    (failover?.kind === 'prf-mismatch-other' || failover?.kind === 'secondary-other')
      && alignedKnownKeys
      && alignedKnownKeys[failover.otherIndex]
      ? alignedKnownKeys[failover.otherIndex]
      : null;
  const failedKeyName = failedKey ? formatVaultPasskeyName(failedKey, t, language, otherKey) : null;
  const otherKeyShort = otherKey
    ? formatVaultPasskeyShort(otherKey, t, language, failedKey)
    : t('vaults.protectedUnlock.failoverOtherGeneric');

  return (
    <div className="flex flex-col items-center">
      <div className={`w-full ${PANEL}`}>
        {showUnlockPasskey && failover?.kind === 'none-open' ? (
          <>
            <div className="flex flex-col gap-2">
              <span className="text-[17px] font-bold leading-snug text-foreground">
                {failover.only
                  ? t('vaults.protectedUnlock.noneOpenOnlyTitle')
                  : t('vaults.protectedUnlock.noneOpenBothTitle')}
              </span>
              {secretName ? <span className="text-xs text-muted">{secretName}</span> : null}
            </div>
            <div className="flex flex-col gap-2 border-t border-border pt-3 text-sm leading-relaxed text-foreground">
              <p>{t('vaults.protectedUnlock.noneOpenBody')}</p>
              <p className="font-medium">{t('vaults.protectedUnlock.noneOpenKeepWarning')}</p>
            </div>
            <Button
              type="button"
              variant="brand"
              className="w-full"
              onClick={() => void runUnlock({ resetAttempts: true })}
              disabled={busy}
            >
              {busy ? <Loader2 className="size-5 animate-spin" /> : <Fingerprint className="size-5" />}
              {t('vaults.protectedUnlock.noneOpenRetry')}
            </Button>
            {onDismiss && (
              <button
                type="button"
                onClick={onDismiss}
                className="text-center text-[12.5px] font-medium text-muted-foreground transition-colors hover:text-foreground"
              >
                {t('vaults.protectedUnlock.cancel')}
              </button>
            )}
          </>
        ) : showUnlockPasskey && failover?.kind === 'prf-mismatch-other' ? (
          <>
            <div className="flex flex-col gap-1.5">
              <span className="text-balance text-[17px] font-bold leading-snug text-foreground">
                {failedKeyName
                  ? t('vaults.protectedUnlock.failoverTitle', { failed: failedKeyName })
                  : t('vaults.protectedUnlock.noneOpenOnlyTitle')}
              </span>
              {secretName ? <span className="text-xs text-muted">{secretName}</span> : null}
            </div>
            <p className="border-t border-border pt-3 text-sm leading-relaxed text-foreground">
              {t('vaults.protectedUnlock.failoverBody')}
            </p>
            <Button
              type="button"
              variant="brand"
              className="w-full"
              onClick={() => void runUnlock({ preferredCredentialId: failover.otherCredentialId })}
              disabled={busy}
            >
              {busy ? <Loader2 className="size-5 animate-spin" /> : <Fingerprint className="size-5" />}
              {t('vaults.protectedUnlock.failoverAction', { other: otherKeyShort })}
            </Button>
            {vault.error && (
              <div
                role="alert"
                className="rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-[12px] text-destructive-ink"
              >
                {vault.error}
              </div>
            )}
            {onDismiss && (
              <button
                type="button"
                onClick={onDismiss}
                className="text-center text-[12.5px] font-medium text-muted-foreground transition-colors hover:text-foreground"
              >
                {t('vaults.protectedUnlock.cancel')}
              </button>
            )}
          </>
        ) : (
          <>
            <div className="flex flex-col items-center gap-4">
              <span className="flex size-13 items-center justify-center rounded-2xl bg-gold/15">
                <ScanFace className="size-7 text-gold-ink" />
              </span>
              <div className="flex flex-col items-center gap-1.5">
                <span className="text-center text-[17px] font-bold text-foreground">{t('vaults.protectedUnlock.unlockTitle')}</span>
                {secretName && (
                  <span className="max-w-sm text-center text-[13px] leading-snug text-muted-foreground">
                    {t('vaults.protectedUnlock.unlockSubtitle', { name: secretName })}
                  </span>
                )}
              </div>
            </div>

            {showUnlockPasskey && (
              <div className="flex flex-col items-center gap-2">
                <Button type="button" variant="brand" className="w-full" onClick={() => void runUnlock()} disabled={busy}>
                  {busy ? <Loader2 className="size-5 animate-spin" /> : <ScanFace className="size-5" />}
                  {t('vaults.protectedUnlock.unlockWithPasskey')}
                </Button>
                {failover?.kind === 'secondary-other' ? (
                  <Button
                    type="button"
                    variant="outline"
                    className="w-full"
                    onClick={() => void runUnlock({ preferredCredentialId: failover.otherCredentialId })}
                    disabled={busy}
                  >
                    {busy ? <Loader2 className="size-4 animate-spin" /> : <Fingerprint className="size-4" />}
                    {t('vaults.protectedUnlock.failoverAction', { other: otherKeyShort })}
                  </Button>
                ) : null}
                <span className="text-center text-[11px] text-muted-foreground">{t('vaults.protectedUnlock.unlockPasskeyCaption')}</span>
              </div>
            )}

            {inBrowser
              ? browserHandoff
              : !showUnlockPasskey && (
                <div className="rounded-md border border-gold/40 bg-gold/10 px-2.5 py-1.5 text-xs text-gold-ink">
                  {t('vaults.protectedUnlock.unlockUnavailableHere')}
                </div>
              )}

            {/* Mint factor-safety note. */}
            <div className="flex items-start gap-2 rounded-lg bg-mint-soft px-3 py-2.5">
              <ShieldCheck className="mt-0.5 size-[15px] shrink-0 text-mint-ink" />
              <span className="text-[11px] leading-snug text-foreground">{t('vaults.protectedUnlock.factorNote')}</span>
            </div>

            {onDismiss && (
              <button
                type="button"
                onClick={onDismiss}
                className="text-center text-[12.5px] font-medium text-muted-foreground transition-colors hover:text-foreground"
              >
                {t('vaults.protectedUnlock.cancel')}
              </button>
            )}

            {vault.error && <div className="text-center text-xs text-destructive-ink">{friendlyError(t, vault.error, false)}</div>}
          </>
        )}
      </div>

      <button
        type="button"
        onClick={() => handleLostOpenChange(true)}
        className="mt-4 inline-flex w-fit cursor-pointer items-center text-passkey-body font-medium text-cyan-ink hover:underline max-md:min-h-10 max-md:py-1.5"
      >
        {t('vaults.settings.passkey.lostLink')}
      </button>

      <Dialog open={lostOpen} onOpenChange={handleLostOpenChange}>
        <DialogContent className="max-w-md gap-0 p-0" closeLabel={t('common.close')}>
          {lostView === 'reset-confirm' ? (
            <VaultPasskeyResetConfirmView
              resetting={resetting}
              error={resetError}
              onCancel={() => setLostOpen(false)}
              onConfirm={() => void confirmPasskeyReset()}
            />
          ) : lostPasskey && !lostLoading ? (
            <VaultPasskeyLostView
              passkey={lostPasskey}
              onClose={() => setLostOpen(false)}
              onProceedReset={() => {
                setResetError(null);
                setLostView('reset-confirm');
              }}
              onOpenSettings={
                onOpenSettings
                  ? () => {
                      setLostOpen(false);
                      onOpenSettings();
                    }
                  : undefined
              }
            />
          ) : (
            <>
              <DialogTitle className="sr-only">{t('vaults.settings.passkey.lostDialog.title')}</DialogTitle>
              <VaultPasskeyDialogHead
                icon={KeyRound}
                title={t('vaults.settings.passkey.lostDialog.title')}
              />
              <VaultPasskeySection>
                {lostLoading ? (
                  <div className="flex items-center gap-2 text-sm text-muted">
                    <Loader2 className="size-4 animate-spin" />
                    {t('vaults.settings.loading')}
                  </div>
                ) : (
                  <div
                    role="alert"
                    className="rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive-ink"
                  >
                    {lostLoadError || t('vaults.settings.loadFailed')}
                  </div>
                )}
              </VaultPasskeySection>
              {!lostLoading && (
                <VaultPasskeyDialogFoot>
                  <Button type="button" variant="outline" onClick={() => setLostOpen(false)}>
                    {t('vaults.settings.passkey.lostDialog.gotIt')}
                  </Button>
                </VaultPasskeyDialogFoot>
              )}
            </>
          )}
        </DialogContent>
      </Dialog>
    </div>
  );
};
