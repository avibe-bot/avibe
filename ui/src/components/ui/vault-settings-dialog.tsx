import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { useApi, type VaultPasskeyStatus, type VaultSettings } from '@/context/ApiContext';
import { isDesktopShell } from '@/lib/desktopShell';
import { useLatestRef } from '@/lib/useLatestRef';
import { applyPasskeyChangedState, useProtectedVault } from '@/lib/useProtectedVault';
import {
  openVaultsInBrowser,
  useVaultPasskeyHandoff,
  vaultPasskeyNeedsBrowser,
} from '@/lib/vaultBrowserHandoff';
import { vaultEntryIssue } from '@/lib/vaultEntry';
import {
  passkeyChangeFailureMessage,
  reconcilePasskeyChangeCommit,
  runPasskeyChangeStep1,
  runPasskeyChangeStep2,
  shouldRefreshPasskeyAfterChangeError,
  type StagedPasskeyChange,
} from '@/lib/vaultPasskeyChange';
import { passkeyResetFailureMessage, shouldRefreshPasskeyAfterResetError } from '@/lib/vaultPasskeyReset';
import { isValidVaultSessionPolicyShape, setVaultSandboxPolicy } from '@/lib/vaultSandboxPolicy';
import { Dialog, DialogContent } from './dialog';
import {
  VaultPasskeyChangeConfirmingView,
  VaultPasskeyChangeIntroView,
  VaultPasskeyChangeVerifyView,
  VaultPasskeyLostView,
  VaultPasskeyResetConfirmView,
  VaultPasskeySettingsView,
  type VaultPasskeyRowNote,
  type VaultUnlockWindowChoice,
} from './vault-passkey-views';

type DialogView =
  | 'settings'
  | 'reset-confirm'
  | 'lost'
  | 'change-intro'
  | 'change-verify'
  | 'change-confirming';

function unlockWindowChoice(seconds: number | undefined): VaultUnlockWindowChoice {
  if (seconds === 300) return '300';
  if (seconds === 1800) return '1800';
  return '600';
}

// A response's `policy` must be a complete, well-formed policy before we confirm it into the
// sandbox mirror. An `ok:true` payload that omits/malforms `policy` (skewed deploy, partial
// failure) must be treated as a load/save failure — never confirmed — so it can't bypass the
// fail-closed handshake path (a policy object with missing fields would normalize to relaxed).
function hasValidPolicy(res: { policy?: unknown } | null | undefined): boolean {
  return isValidVaultSessionPolicyShape(res?.policy);
}

const RESET_DONE_FALLBACK: VaultPasskeyStatus = {
  configured: false,
  protected_count: 0,
  can_reset: false,
  reset_blocked_reason: null,
  can_change: false,
  change_blocked_reason: 'no_protected_items',
  staged_change_state: null,
  is_owner: true,
  legacy: false,
};

/**
 * Vault session settings (protocol v2 §8; ui/design: vault/passkey/settings-none,
 * vault/passkey/settings-protected, vault/passkey/settings-empty, vault/passkey/settings-legacy,
 * vault/passkey/settings-member, vault/passkey/reset-done, vault/passkey/change-*): the unlock-window
 * length, the Strict-approvals toggle, and the Vault's passkey status, 1-for-1 change, and reset
 * flows, persisted daemon-side via `GET/PATCH /api/vault/settings`, `POST /api/vault/passkey/reset`,
 * and `POST /api/vault/passkey/change/*`. Saving also refreshes the parent's policy mirror so the
 * next sandbox handshake/unlock runs under the new values (the sandbox is the enforcer; this mirror
 * is display + unlock-hint only).
 */
export const VaultSettingsDialog: React.FC<{ open: boolean; onOpenChange: (open: boolean) => void }> = ({
  open,
  onOpenChange,
}) => {
  const { t } = useTranslation();
  const api = useApi();
  const vault = useProtectedVault();
  useVaultPasskeyHandoff();
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [resetting, setResetting] = useState(false);
  const [changing, setChanging] = useState(false);
  const [reconciling, setReconciling] = useState(false);
  const [confirmUncertain, setConfirmUncertain] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [resetError, setResetError] = useState<string | null>(null);
  const [changeError, setChangeError] = useState<string | null>(null);
  const [unlockWindow, setUnlockWindow] = useState<VaultUnlockWindowChoice>('600');
  const [strict, setStrict] = useState(false);
  const [passkey, setPasskey] = useState<VaultPasskeyStatus | null>(null);
  const [view, setView] = useState<DialogView>('settings');
  const [rowNote, setRowNote] = useState<VaultPasskeyRowNote>(null);
  const [stagedChange, setStagedChange] = useState<StagedPasskeyChange | null>(null);
  // Serialize autosaves: only one PATCH in flight at a time. The controls are `disabled` while
  // saving, but this synchronous ref also blocks the sub-frame race (two changes fired before the
  // disable renders), so responses never interleave — a stale failure can't leave an optimistic
  // value displayed, and a slow response can't overwrite a newer one.
  const saveInFlightRef = useRef(false);
  // Tracks a staged rotation sitting idle in `change-verify` so dismissing/closing the dialog
  // fires a single scoped `/cancel` without waiting 5 minutes for TTL expiry.
  const verifyStagedIdRef = useRef<string | null>(null);
  const openRef = useLatestRef(open);
  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const cancelStagedRotation = useCallback(
    async (rotationId: string | null | undefined): Promise<boolean> => {
      if (!rotationId) return false;
      try {
        const res = await api.cancelVaultPasskeyChange({ rotation_id: rotationId });
        if (res?.ok) {
          if (openRef.current && res.passkey) setPasskey(res.passkey);
          return true;
        }
        return false;
      } catch {
        return false;
      }
    },
    [api, openRef],
  );

  const applyLoadedSettings = useCallback(
    (res: Awaited<ReturnType<typeof api.getVaultSettings>>, { silent }: { silent: boolean }) => {
      if (res?.ok && hasValidPolicy(res)) {
        // Derive the controls from the validated `policy`, not the unvalidated `settings` — a
        // skewed deploy could return a valid policy with a missing/malformed `settings` block,
        // and reading `settings` would default the controls to relaxed values.
        setUnlockWindow(unlockWindowChoice(res.policy.windowSeconds));
        setStrict(res.policy.strictApprovals);
        setVaultSandboxPolicy(res.policy);
        setPasskey(res.passkey ?? null);
      } else if (!silent) {
        setError(res?.message || t('vaults.settings.loadFailed'));
      }
    },
    [t],
  );

  const refreshSettingsSilently = useCallback(async () => {
    try {
      const res = await api.getVaultSettings();
      if (openRef.current) applyLoadedSettings(res, { silent: true });
    } catch {
      // Keep the inline error visible; silent refresh is best-effort.
    }
  }, [api, applyLoadedSettings, openRef]);

  useEffect(() => {
    if (!open) {
      const pendingVerifyId = verifyStagedIdRef.current;
      verifyStagedIdRef.current = null;
      if (pendingVerifyId) void cancelStagedRotation(pendingVerifyId);
      setView('settings');
      setRowNote(null);
      setResetError(null);
      setChangeError(null);
      setConfirmUncertain(false);
      setStagedChange(null);
      return;
    }
    let alive = true;
    setLoading(true);
    setError(null);
    setResetError(null);
    setChangeError(null);
    setConfirmUncertain(false);
    setView('settings');
    setRowNote(null);
    setStagedChange(null);
    api
      .getVaultSettings()
      .then((res) => {
        if (!alive) return;
        applyLoadedSettings(res, { silent: false });
      })
      .catch((err: unknown) => {
        if (alive) setError(err instanceof Error ? err.message : String(err));
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [open, api, applyLoadedSettings, cancelStagedRotation]);

  // Auto-save on change — a settings dialog with immediate controls reads best without a Save button.
  // The control is updated optimistically for instant feedback, so `revert` restores the prior value
  // if the daemon rejects the change (otherwise the control would show a value that wasn't saved).
  // The daemon returns the normalized settings + policy, so mirror both back on success.
  const save = useCallback(
    async (patch: Partial<VaultSettings>, revert: () => void): Promise<boolean> => {
      saveInFlightRef.current = true;
      setSaving(true);
      setError(null);
      try {
        const res = await api.saveVaultSettings(patch);
        if (!res?.ok || !hasValidPolicy(res)) {
          setError(res?.message || t('vaults.settings.saveFailed'));
          revert();
          return false;
        }
        setUnlockWindow(unlockWindowChoice(res.settings?.unlock_window_seconds));
        setStrict(Boolean(res.settings?.strict_approvals));
        setVaultSandboxPolicy(res.policy);
        if (res.passkey !== undefined) setPasskey(res.passkey);
        return true;
      } catch (err: unknown) {
        setError(err instanceof Error ? err.message : String(err));
        revert();
        return false;
      } finally {
        if (mountedRef.current) setSaving(false);
        saveInFlightRef.current = false;
      }
    },
    [api, t],
  );

  const onUnlockWindowChange = (next: VaultUnlockWindowChoice) => {
    // Ignore a change that races an in-flight save (controls are also `disabled` while saving); the
    // controlled value stays put, so nothing optimistic is left unsaved.
    if (saveInFlightRef.current) return;
    const prev = unlockWindow;
    setUnlockWindow(next);
    void save({ unlock_window_seconds: Number(next) }, () => setUnlockWindow(prev)).then((ok) => {
      // Shortening the window is a tightening (the vault locks sooner) — force the same cross-tab
      // re-handshake as enabling Strict so it applies on every unlock path immediately, not just on
      // the next explicit unlock. Lengthening is a relaxation and safely waits for the next unlock.
      if (ok && Number(next) < Number(prev)) vault.lockAndResetForPolicyChange();
    });
  };

  const onStrictChange = (next: boolean) => {
    if (saveInFlightRef.current) return;
    const prev = strict;
    setStrict(next);
    void save({ strict_approvals: next }, () => setStrict(prev)).then((ok) => {
      if (!(ok && next && !prev)) return;
      // Enabling Strict must bite immediately, in every tab — not only on the next explicit unlock.
      // The sandbox pins its enforced policy at handshake and its internal auto-unlock reuses that
      // pin, so `lockAndResetForPolicyChange` broadcasts a reset that makes every tab drop its
      // sandbox client and re-handshake under the new Strict policy (a plain lock would leave
      // siblings re-unlocking stale). Disabling is a relaxation and safely waits for the next unlock.
      vault.lockAndResetForPolicyChange();
    });
  };

  const onConfirmPasskeyReset = async () => {
    if (resetting) return;
    setResetting(true);
    setResetError(null);
    try {
      const res = await api.resetVaultPasskey();
      if (res?.ok) vault.clearAfterPasskeyReset();
      if (!openRef.current) return;
      if (!res?.ok) {
        setResetError(passkeyResetFailureMessage(t, res));
        if (shouldRefreshPasskeyAfterResetError(res?.code)) void refreshSettingsSilently();
        return;
      }
      setPasskey(res.passkey ?? RESET_DONE_FALLBACK);
      setRowNote('reset');
      setView('settings');
    } catch (err: unknown) {
      if (!openRef.current) return;
      setResetError(passkeyResetFailureMessage(t, err));
      const code = typeof err === 'object' && err !== null && 'code' in err ? err.code : null;
      if (shouldRefreshPasskeyAfterResetError(code)) void refreshSettingsSilently();
    } finally {
      if (mountedRef.current) setResetting(false);
    }
  };

  const needsBrowserForChange = isDesktopShell() || vaultPasskeyNeedsBrowser();
  const rawEntryIssue = vaultEntryIssue();
  const nonDesktopEntryIssue =
    rawEntryIssue === 'address' || rawEntryIssue === 'browser' ? rawEntryIssue : null;

  const onClickStartChange = () => {
    if (needsBrowserForChange) {
      openVaultsInBrowser({ kind: 'passkey-change' });
      return;
    }
    setError(null);
    setChangeError(null);
    setView('change-intro');
  };

  const onStartPasskeyChangeStep1 = async () => {
    if (changing) return;
    if (needsBrowserForChange) {
      openVaultsInBrowser({ kind: 'passkey-change' });
      return;
    }
    setChanging(true);
    setChangeError(null);
    setError(null);
    try {
      // Do NOT await anything before runPasskeyChangeStep1: it synchronously opens the
      // top-level sandbox authorization window inside this click's user activation.
      const outcome = await runPasskeyChangeStep1({ api });
      if (!openRef.current) {
        if (outcome.ok) void cancelStagedRotation(outcome.staged.rotationId);
        return;
      }
      if (outcome.ok) {
        verifyStagedIdRef.current = outcome.staged.rotationId;
        setStagedChange(outcome.staged);
        setConfirmUncertain(false);
        setChangeError(null);
        setView('change-verify');
        return;
      }
      if (outcome.reason === 'browser_fallback') {
        setChangeError(null);
        return;
      }
      if (outcome.reason === 'cancelled') {
        setRowNote(outcome.stage === 'after-create' ? 'interrupted-created' : 'interrupted');
        setView('settings');
        void refreshSettingsSilently();
        return;
      }
      if (outcome.stage === 'after-create') {
        setRowNote('interrupted-created');
        setError(passkeyChangeFailureMessage(t, outcome));
        setView('settings');
        void refreshSettingsSilently();
        return;
      }
      setChangeError(passkeyChangeFailureMessage(t, outcome));
      if (shouldRefreshPasskeyAfterChangeError(outcome.code)) void refreshSettingsSilently();
    } finally {
      if (mountedRef.current) setChanging(false);
    }
  };

  const onCancelPasskeyChangeVerify = async () => {
    if (changing) return;
    const current = stagedChange;
    verifyStagedIdRef.current = null;
    setChanging(true);
    try {
      const fenced = current ? await cancelStagedRotation(current.rotationId) : false;
      if (!openRef.current) return;
      setStagedChange(null);
      setConfirmUncertain(false);
      setChangeError(null);
      // Only advise removing the unused replacement passkey when `/cancel` confirmed the slot is gone.
      setRowNote(fenced ? 'interrupted-created' : 'interrupted');
      setView('settings');
    } finally {
      if (mountedRef.current) setChanging(false);
    }
  };

  const onVerifyPasskeyChangeStep2 = async () => {
    if (changing || !stagedChange) return;
    if (needsBrowserForChange) {
      openVaultsInBrowser({ kind: 'passkey-change' });
      return;
    }
    const active = stagedChange;
    verifyStagedIdRef.current = null;
    setChanging(true);
    setChangeError(null);
    setError(null);
    try {
      // Do NOT await anything before runPasskeyChangeStep2: it synchronously opens a fresh
      // top-level sandbox authorization window inside this click's user activation.
      const outcome = await runPasskeyChangeStep2(
        { api },
        active,
        {
          onConfirming: () => {
            if (openRef.current) {
              setConfirmUncertain(false);
              setView('change-confirming');
            }
          },
        },
      );
      if (outcome.ok) {
        // Always sync local + sibling tabs even if the dialog closed while /commit was in flight.
        applyPasskeyChangedState(outcome.wrapMeta);
        if (!openRef.current) return;
        setStagedChange(null);
        setConfirmUncertain(false);
        setChangeError(null);
        if (outcome.passkey) setPasskey(outcome.passkey);
        else void refreshSettingsSilently();
        setRowNote('changed');
        setView('settings');
        return;
      }
      if (outcome.reason === 'commit_uncertain') {
        // Indeterminate: keep `stagedChange` in state and stay in Confirming with neutral warning
        // (keep both passkeys) + Check again. NEVER navigate to Settings with delete advice.
        if (!openRef.current) return;
        setConfirmUncertain(true);
        setView('change-confirming');
        return;
      }
      if (outcome.reason === 'commit_uncertain_unchanged') {
        // Fenced reconciliation already called /cancel and confirmed oldWrapMeta is still active.
        if (!openRef.current) return;
        setStagedChange(null);
        setConfirmUncertain(false);
        setChangeError(null);
        if (outcome.passkey) setPasskey(outcome.passkey);
        else void refreshSettingsSilently();
        setRowNote('interrupted-created');
        setView('settings');
        return;
      }
      if (outcome.reason === 'popup_blocked') {
        if (!openRef.current) {
          void cancelStagedRotation(active.rotationId);
          return;
        }
        verifyStagedIdRef.current = active.rotationId;
        setView('change-verify');
        setChangeError(passkeyChangeFailureMessage(t, outcome));
        return;
      }
      // Terminal non-uncertain Step 2 failure (Tap 3 cancelled, proof mismatch, authz_invalid,
      // expired, etc.): clear the server staged slot immediately with scoped rotation_id so
      // Standard->Protected conversion and Passkey Reset are not blocked for 5 minutes.
      const fenced = await cancelStagedRotation(active.rotationId);
      if (!openRef.current) return;
      setStagedChange(null);
      setConfirmUncertain(false);
      setChangeError(null);
      if (outcome.reason !== 'cancelled') {
        setError(passkeyChangeFailureMessage(t, outcome));
      }
      setRowNote(fenced ? 'interrupted-created' : 'interrupted');
      setView('settings');
      void refreshSettingsSilently();
    } finally {
      if (mountedRef.current) setChanging(false);
    }
  };

  const onRetryConfirmPasskeyChange = async () => {
    if (reconciling || !stagedChange) return;
    const active = stagedChange;
    setReconciling(true);
    try {
      const reconciled = await reconcilePasskeyChangeCommit({
        api,
        rotationId: active.rotationId,
        oldWrapMeta: active.oldWrapMeta,
        stagedNewWrapMeta: active.stagedNewWrapMeta,
      });
      if (reconciled.ok) {
        applyPasskeyChangedState(reconciled.wrapMeta);
        if (!openRef.current) return;
        setStagedChange(null);
        setConfirmUncertain(false);
        setChangeError(null);
        if (reconciled.passkey) setPasskey(reconciled.passkey);
        else void refreshSettingsSilently();
        setRowNote('changed');
        setView('settings');
        return;
      }
      if (reconciled.outcome === 'unchanged') {
        if (!openRef.current) return;
        setStagedChange(null);
        setConfirmUncertain(false);
        setChangeError(null);
        if (reconciled.passkey) setPasskey(reconciled.passkey);
        else void refreshSettingsSilently();
        setRowNote('interrupted-created');
        setView('settings');
        return;
      }
      if (openRef.current) {
        setConfirmUncertain(true);
        setView('change-confirming');
      }
    } finally {
      if (mountedRef.current) setReconciling(false);
    }
  };

  const handleDialogOpenChange = (nextOpen: boolean) => {
    if (!nextOpen && verifyStagedIdRef.current) {
      const id = verifyStagedIdRef.current;
      verifyStagedIdRef.current = null;
      void cancelStagedRotation(id);
    }
    onOpenChange(nextOpen);
  };

  // Never derive unused-passkey deletion advice (`interrupted-created`) from an un-fenced server
  // `staged_change_state`: another tab may still be completing Step 2, or an uncertain commit may
  // still be resolving. Only local fenced exits set `interrupted-created`.
  const effectiveRowNote: VaultPasskeyRowNote =
    rowNote ?? (passkey?.staged_change_state ? 'interrupted' : null);

  return (
    <Dialog open={open} onOpenChange={handleDialogOpenChange}>
      <DialogContent className="max-w-md gap-0 p-0" closeLabel={t('common.close')}>
        {view === 'reset-confirm' ? (
          <VaultPasskeyResetConfirmView
            resetting={resetting}
            error={resetError}
            onCancel={() => {
              setResetError(null);
              setView('settings');
            }}
            onConfirm={() => void onConfirmPasskeyReset()}
          />
        ) : view === 'lost' && passkey ? (
          <VaultPasskeyLostView
            passkey={passkey}
            onClose={() => setView('settings')}
            onProceedReset={() => {
              setResetError(null);
              setView('reset-confirm');
            }}
          />
        ) : view === 'change-intro' && passkey ? (
          <VaultPasskeyChangeIntroView
            protectedCount={passkey.protected_count}
            busy={changing}
            error={changeError}
            entryIssue={nonDesktopEntryIssue}
            browserHandoff={needsBrowserForChange}
            onOpenInBrowser={() => openVaultsInBrowser({ kind: 'passkey-change' })}
            onCancel={() => {
              setChangeError(null);
              setView('settings');
            }}
            onStart={() => void onStartPasskeyChangeStep1()}
          />
        ) : view === 'change-verify' ? (
          <VaultPasskeyChangeVerifyView
            busy={changing}
            error={changeError}
            onCancel={() => void onCancelPasskeyChangeVerify()}
            onVerify={() => void onVerifyPasskeyChangeStep2()}
          />
        ) : view === 'change-confirming' ? (
          <VaultPasskeyChangeConfirmingView
            uncertain={confirmUncertain}
            checking={reconciling}
            onClose={() => handleDialogOpenChange(false)}
            onRetry={() => void onRetryConfirmPasskeyChange()}
          />
        ) : (
          <VaultPasskeySettingsView
            loading={loading}
            saving={saving}
            unlockWindow={unlockWindow}
            strict={strict}
            passkey={passkey}
            rowNote={effectiveRowNote}
            error={error}
            onUnlockWindowChange={onUnlockWindowChange}
            onStrictChange={onStrictChange}
            onStartChange={onClickStartChange}
            onStartReset={() => {
              setResetError(null);
              setView('reset-confirm');
            }}
            onOpenLost={() => setView('lost')}
          />
        )}
      </DialogContent>
    </Dialog>
  );
};
