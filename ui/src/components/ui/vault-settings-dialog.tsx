import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

import {
  useApi,
  type VaultPasskeyKeySummary,
  type VaultPasskeyStatus,
  type VaultSettings,
} from '@/context/ApiContext';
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
  abortAuthorizedPasskeySession,
  passkeyChangeFailureMessage,
  reconcilePasskeyChangeCommit,
  runPasskeyChangeAuthorize,
  runPasskeyChangeCreateAndStage,
  runPasskeyChangeRevoke,
  runPasskeyChangeStep1,
  runPasskeyChangeStep2,
  shouldRefreshPasskeyAfterChangeError,
  type AuthorizedPasskeyChangeSession,
  type PendingPasskeyReconcile,
  type StagedPasskeyChange,
} from '@/lib/vaultPasskeyChange';
import { passkeyResetFailureMessage, shouldRefreshPasskeyAfterResetError } from '@/lib/vaultPasskeyReset';
import { isValidVaultSessionPolicyShape, setVaultSandboxPolicy } from '@/lib/vaultSandboxPolicy';
import { isTwoPasskeysManagementEnabled } from '@/lib/vaultTwoPasskeysGate';
import { Dialog, DialogContent } from './dialog';
import {
  VaultPasskeyAddIntroView,
  VaultPasskeyChangeConfirmingView,
  VaultPasskeyChangeIntroView,
  VaultPasskeyChangeVerifyView,
  VaultPasskeyLostView,
  VaultPasskeyReplaceStep2View,
  VaultPasskeyResetConfirmView,
  VaultPasskeyRevokeConfirmView,
  VaultPasskeySettingsView,
  type VaultPasskeyRowNote,
  type VaultUnlockWindowChoice,
} from './vault-passkey-views';

export type VaultSettingsInitialIntent =
  | { kind: 'add' }
  | { kind: 'replace'; targetFactorId?: string };

type DialogView =
  | 'settings'
  | 'reset-confirm'
  | 'lost'
  | 'add-intro'
  | 'change-intro'
  | 'replace-step2'
  | 'revoke-confirm'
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
  key_count: 0,
  keys: [],
  can_reset: false,
  reset_blocked_reason: null,
  can_change: false,
  change_blocked_reason: 'no_protected_items',
  can_add: false,
  add_blocked_reason: 'no_protected_items',
  staged_change_state: null,
  is_owner: true,
  legacy: false,
};

function findNewKeyId(
  beforeKeys: readonly VaultPasskeyKeySummary[] | undefined,
  afterKeys: readonly VaultPasskeyKeySummary[] | undefined,
): string | null {
  if (!afterKeys || afterKeys.length === 0) return null;
  const priorIds = new Set((beforeKeys ?? []).map((key) => key.id));
  const added = afterKeys.find((key) => !priorIds.has(key.id));
  return added?.id ?? afterKeys[afterKeys.length - 1]?.id ?? null;
}

/**
 * Vault session settings (protocol v2 §8; ui/design: vault/passkey/*, vault/two-passkeys/settings-*):
 * the unlock-window length, the Strict-approvals toggle, and the Vault's passkey status, add-second,
 * per-key replace, halfway revoke, and reset flows.
 */
export const VaultSettingsDialog: React.FC<{
  open: boolean;
  onOpenChange: (open: boolean) => void;
  initialIntent?: VaultSettingsInitialIntent | null;
  onPasskeyStatusChange?: (passkey: VaultPasskeyStatus | null) => void;
}> = ({
  open,
  onOpenChange,
  initialIntent = null,
  onPasskeyStatusChange,
}) => {
  const { t } = useTranslation();
  const api = useApi();
  const vault = useProtectedVault();
  useVaultPasskeyHandoff();
  const twoPasskeysEnabled = isTwoPasskeysManagementEnabled();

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
  const [highlightedKeyId, setHighlightedKeyId] = useState<string | null>(null);
  const [activeTargetFactorId, setActiveTargetFactorId] = useState<string | null>(null);
  const [authorizedSession, setAuthorizedSession] = useState<AuthorizedPasskeyChangeSession | null>(null);
  const [stagedChange, setStagedChange] = useState<StagedPasskeyChange | null>(null);
  const [pendingRevokeReconcile, setPendingRevokeReconcile] = useState<PendingPasskeyReconcile | null>(null);

  // Serialize autosaves: only one PATCH in flight at a time.
  const saveInFlightRef = useRef(false);
  // Tracks a staged rotation sitting idle in `change-verify` so dismissing/closing the dialog
  // fires a single scoped `/cancel` without waiting 5 minutes for TTL expiry.
  const verifyStagedIdRef = useRef<string | null>(null);
  // Tracks an authorized 2-key replace session sitting idle in `replace-step2` / `revoke-confirm`.
  const authorizedSessionRef = useRef<AuthorizedPasskeyChangeSession | null>(null);
  const openRef = useLatestRef(open);
  const onPasskeyStatusChangeRef = useLatestRef(onPasskeyStatusChange);
  const initialIntentRef = useLatestRef(initialIntent);
  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const updatePasskeyState = useCallback(
    (next: VaultPasskeyStatus | null) => {
      setPasskey(next);
      onPasskeyStatusChangeRef.current?.(next);
    },
    [onPasskeyStatusChangeRef],
  );

  const cancelStagedRotation = useCallback(
    async (rotationId: string | null | undefined): Promise<boolean> => {
      if (!rotationId) return false;
      try {
        const res = await api.cancelVaultPasskeyChange({ rotation_id: rotationId });
        if (res?.ok) {
          if (openRef.current && res.passkey) updatePasskeyState(res.passkey);
          return true;
        }
        return false;
      } catch {
        return false;
      }
    },
    [api, openRef, updatePasskeyState],
  );

  const clearAuthorizedSession = useCallback(async () => {
    const active = authorizedSessionRef.current;
    authorizedSessionRef.current = null;
    setAuthorizedSession(null);
    if (active) await abortAuthorizedPasskeySession({ api }, active);
  }, [api]);

  const applyLoadedSettings = useCallback(
    (res: Awaited<ReturnType<typeof api.getVaultSettings>>, { silent }: { silent: boolean }) => {
      if (res?.ok && hasValidPolicy(res)) {
        setUnlockWindow(unlockWindowChoice(res.policy.windowSeconds));
        setStrict(res.policy.strictApprovals);
        setVaultSandboxPolicy(res.policy);
        updatePasskeyState(res.passkey ?? null);
        return res.passkey ?? null;
      }
      if (!silent) {
        setError(res?.message || t('vaults.settings.loadFailed'));
      }
      return null;
    },
    [t, updatePasskeyState],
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
      void clearAuthorizedSession();
      setView('settings');
      setRowNote(null);
      setHighlightedKeyId(null);
      setActiveTargetFactorId(null);
      setResetError(null);
      setChangeError(null);
      setConfirmUncertain(false);
      setStagedChange(null);
      setPendingRevokeReconcile(null);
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
    setHighlightedKeyId(null);
    setActiveTargetFactorId(null);
    setStagedChange(null);
    setPendingRevokeReconcile(null);
    api
      .getVaultSettings()
      .then((res) => {
        if (!alive) return;
        const loadedPasskey = applyLoadedSettings(res, { silent: false });
        const intent = initialIntentRef.current;
        if (!intent || !loadedPasskey?.configured || !loadedPasskey.is_owner || !twoPasskeysEnabled) return;
        if (intent.kind === 'add' && loadedPasskey.can_add !== false && (loadedPasskey.keys?.length ?? 0) < (loadedPasskey.max_keys ?? 2)) {
          setView('add-intro');
        } else if (intent.kind === 'replace' && loadedPasskey.can_change !== false) {
          const targetId = intent.targetFactorId ?? loadedPasskey.keys?.[0]?.id ?? null;
          setActiveTargetFactorId(targetId);
          setView('change-intro');
        }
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
  }, [open, api, applyLoadedSettings, cancelStagedRotation, clearAuthorizedSession, initialIntentRef, twoPasskeysEnabled]);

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
        if (res.passkey !== undefined) updatePasskeyState(res.passkey);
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
    [api, t, updatePasskeyState],
  );

  const onUnlockWindowChange = (next: VaultUnlockWindowChoice) => {
    if (saveInFlightRef.current) return;
    const prev = unlockWindow;
    setUnlockWindow(next);
    void save({ unlock_window_seconds: Number(next) }, () => setUnlockWindow(prev)).then((ok) => {
      if (ok && Number(next) < Number(prev)) vault.lockAndResetForPolicyChange();
    });
  };

  const onStrictChange = (next: boolean) => {
    if (saveInFlightRef.current) return;
    const prev = strict;
    setStrict(next);
    void save({ strict_approvals: next }, () => setStrict(prev)).then((ok) => {
      if (!(ok && next && !prev)) return;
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
      updatePasskeyState(res.passkey ?? RESET_DONE_FALLBACK);
      setRowNote('reset');
      setHighlightedKeyId(null);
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

  const ownerKeys = passkey?.is_owner && Array.isArray(passkey.keys) ? passkey.keys : [];
  const activeTargetKey = activeTargetFactorId
    ? (ownerKeys.find((key) => key.id === activeTargetFactorId) ?? null)
    : (ownerKeys.length === 1 ? ownerKeys[0] : null);
  const survivingOtherKey =
    ownerKeys.length >= 2 && activeTargetKey
      ? (ownerKeys.find((key) => key.id !== activeTargetKey.id) ?? null)
      : null;

  const onClickStartChange = () => {
    if (needsBrowserForChange) {
      openVaultsInBrowser({ kind: 'passkey-change' });
      return;
    }
    setActiveTargetFactorId(ownerKeys[0]?.id ?? null);
    setError(null);
    setChangeError(null);
    setView('change-intro');
  };

  const onClickStartChangeKey = (factorId: string) => {
    if (needsBrowserForChange) {
      openVaultsInBrowser({ kind: 'passkey-change' });
      return;
    }
    setActiveTargetFactorId(factorId);
    setError(null);
    setChangeError(null);
    setView('change-intro');
  };

  const onClickStartAdd = () => {
    if (needsBrowserForChange) {
      openVaultsInBrowser({ kind: 'passkey-add' });
      return;
    }
    setError(null);
    setChangeError(null);
    setView('add-intro');
  };

  const onStartAddPasskeyStep1 = async () => {
    if (changing) return;
    if (needsBrowserForChange) {
      openVaultsInBrowser({ kind: 'passkey-add' });
      return;
    }
    setChanging(true);
    setChangeError(null);
    setError(null);
    try {
      const outcome = await runPasskeyChangeStep1({ api }, { mode: 'add' });
      if (!openRef.current) {
        if (outcome.ok && 'staged' in outcome) void cancelStagedRotation(outcome.staged.rotationId);
        return;
      }
      if (outcome.ok) {
        if ('revoked' in outcome) {
          applyPasskeyChangedState(outcome.wrapMeta);
          if (outcome.passkey) updatePasskeyState(outcome.passkey);
          else void refreshSettingsSilently();
          setRowNote('revoked');
          setHighlightedKeyId(null);
          setView('settings');
          return;
        }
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
      if (
        outcome.reason === 'same_store_apple'
        || outcome.reason === 'same_store'
        || outcome.reason === 'same_store_blocked'
        || outcome.reason === 'legacy_apple_unconfirmed'
      ) {
        setChangeError(passkeyChangeFailureMessage(t, outcome));
        setView('add-intro');
        return;
      }
      if (outcome.reason === 'cancelled') {
        setRowNote(outcome.stage === 'after-create' ? 'add-interrupted-created' : 'add-interrupted');
        setView('settings');
        void refreshSettingsSilently();
        return;
      }
      if (outcome.stage === 'after-create') {
        setRowNote('add-interrupted-created');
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
      // For a 2-key replace under Stage 2 management, split Authorize (Tap 1) from Step 2
      // so the user can choose either "Create a new passkey" or halfway "Revoke old passkey now"
      // without an extra WebAuthn tap (and sandbox-initiated revoke inside Step 2 is also handled).
      const isTwoKeyTargetedReplace =
        twoPasskeysEnabled && ownerKeys.length >= 2 && Boolean(activeTargetFactorId);
      if (isTwoKeyTargetedReplace) {
        const authOutcome = await runPasskeyChangeAuthorize(
          { api },
          { mode: 'replace', targetFactorId: activeTargetFactorId ?? undefined },
        );
        if (!openRef.current) {
          if (authOutcome.ok) await abortAuthorizedPasskeySession({ api }, authOutcome.session);
          return;
        }
        if (authOutcome.ok) {
          authorizedSessionRef.current = authOutcome.session;
          setAuthorizedSession(authOutcome.session);
          setChangeError(null);
          setView('replace-step2');
          return;
        }
        if (authOutcome.reason === 'browser_fallback') {
          setChangeError(null);
          return;
        }
        if (authOutcome.reason === 'cancelled') {
          setRowNote('interrupted');
          setView('settings');
          void refreshSettingsSilently();
          return;
        }
        setChangeError(passkeyChangeFailureMessage(t, authOutcome));
        if (shouldRefreshPasskeyAfterChangeError(authOutcome.code)) void refreshSettingsSilently();
        return;
      }

      // Legacy 1-key replace (Stage 1: empty payload) or explicit 1-key replace.
      const explicitOpts = twoPasskeysEnabled
        ? {
            mode: 'replace' as const,
            ...(activeTargetFactorId ? { targetFactorId: activeTargetFactorId } : {}),
          }
        : undefined;
      const outcome = await runPasskeyChangeStep1({ api }, explicitOpts);
      if (!openRef.current) {
        if (outcome.ok && 'staged' in outcome) void cancelStagedRotation(outcome.staged.rotationId);
        return;
      }
      if (outcome.ok) {
        if ('revoked' in outcome) {
          applyPasskeyChangedState(outcome.wrapMeta);
          if (outcome.passkey) updatePasskeyState(outcome.passkey);
          else void refreshSettingsSilently();
          setRowNote('revoked');
          setHighlightedKeyId(null);
          setView('settings');
          return;
        }
        verifyStagedIdRef.current = outcome.staged.rotationId;
        setStagedChange(outcome.staged);
        setConfirmUncertain(false);
        setChangeError(null);
        setView('change-verify');
        return;
      }
      if (outcome.reason === 'commit_uncertain' && outcome.reconcile) {
        setPendingRevokeReconcile(outcome.reconcile);
        setConfirmUncertain(true);
        setView('change-confirming');
        return;
      }
      if (outcome.reason === 'commit_uncertain_unchanged') {
        if (outcome.passkey) updatePasskeyState(outcome.passkey);
        else void refreshSettingsSilently();
        setRowNote('interrupted');
        setView('settings');
        return;
      }
      if (outcome.reason === 'browser_fallback') {
        setChangeError(null);
        return;
      }
      if (
        outcome.reason === 'same_store_apple'
        || outcome.reason === 'same_store'
        || outcome.reason === 'same_store_blocked'
        || outcome.reason === 'legacy_apple_unconfirmed'
      ) {
        setChangeError(passkeyChangeFailureMessage(t, outcome));
        setView('change-intro');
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

  const onCreateReplacementOnAuthorized = async () => {
    const active = authorizedSessionRef.current;
    if (changing || !active) return;
    authorizedSessionRef.current = null;
    setAuthorizedSession(null);
    setChanging(true);
    setChangeError(null);
    setError(null);
    try {
      const outcome = await runPasskeyChangeCreateAndStage({ api }, active);
      if (!openRef.current) {
        if (outcome.ok && 'staged' in outcome) void cancelStagedRotation(outcome.staged.rotationId);
        return;
      }
      if (outcome.ok) {
        if ('revoked' in outcome) {
          applyPasskeyChangedState(outcome.wrapMeta);
          if (outcome.passkey) updatePasskeyState(outcome.passkey);
          else void refreshSettingsSilently();
          setRowNote('revoked');
          setHighlightedKeyId(null);
          setView('settings');
          return;
        }
        verifyStagedIdRef.current = outcome.staged.rotationId;
        setStagedChange(outcome.staged);
        setConfirmUncertain(false);
        setChangeError(null);
        setView('change-verify');
        return;
      }
      if (outcome.reason === 'commit_uncertain' && outcome.reconcile) {
        setPendingRevokeReconcile(outcome.reconcile);
        setConfirmUncertain(true);
        setView('change-confirming');
        return;
      }
      if (outcome.reason === 'commit_uncertain_unchanged') {
        if (outcome.passkey) updatePasskeyState(outcome.passkey);
        else void refreshSettingsSilently();
        setRowNote('interrupted');
        setView('settings');
        return;
      }
      if (
        outcome.reason === 'same_store_apple'
        || outcome.reason === 'same_store'
        || outcome.reason === 'same_store_blocked'
        || outcome.reason === 'legacy_apple_unconfirmed'
      ) {
        setChangeError(passkeyChangeFailureMessage(t, outcome));
        setView('change-intro');
        return;
      }
      if (outcome.reason === 'cancelled') {
        setRowNote(outcome.stage === 'after-create' ? 'interrupted-created' : 'interrupted');
        setView('settings');
        void refreshSettingsSilently();
        return;
      }
      setRowNote(outcome.stage === 'after-create' ? 'interrupted-created' : 'interrupted');
      setError(passkeyChangeFailureMessage(t, outcome));
      setView('settings');
      void refreshSettingsSilently();
    } finally {
      if (mountedRef.current) setChanging(false);
    }
  };

  const onConfirmHalfwayRevoke = async () => {
    const active = authorizedSessionRef.current;
    if (changing || !active) return;
    authorizedSessionRef.current = null;
    setAuthorizedSession(null);
    setChanging(true);
    setChangeError(null);
    setError(null);
    try {
      const outcome = await runPasskeyChangeRevoke({ api }, active);
      if (outcome.ok) {
        applyPasskeyChangedState(outcome.wrapMeta);
        if (!openRef.current) return;
        if (outcome.passkey) updatePasskeyState(outcome.passkey);
        else void refreshSettingsSilently();
        setRowNote('revoked');
        setHighlightedKeyId(null);
        setView('settings');
        return;
      }
      if (!openRef.current) return;
      if (outcome.reason === 'commit_uncertain' && outcome.reconcile) {
        setPendingRevokeReconcile(outcome.reconcile);
        setConfirmUncertain(true);
        setView('change-confirming');
        return;
      }
      if (outcome.reason === 'commit_uncertain_unchanged') {
        if (outcome.passkey) updatePasskeyState(outcome.passkey);
        else void refreshSettingsSilently();
        setRowNote('interrupted');
        setView('settings');
        return;
      }
      setError(passkeyChangeFailureMessage(t, outcome));
      setView('settings');
      void refreshSettingsSilently();
    } finally {
      if (mountedRef.current) setChanging(false);
    }
  };

  const onCancelAuthorizedReplace = async () => {
    if (changing) return;
    setChanging(true);
    try {
      await clearAuthorizedSession();
      if (!openRef.current) return;
      setChangeError(null);
      setRowNote('interrupted');
      setView('settings');
      void refreshSettingsSilently();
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
      const isAdd = current?.mode === 'add';
      setStagedChange(null);
      setConfirmUncertain(false);
      setChangeError(null);
      // Only mention the unused passkey created in Step 1 (with the keep-it / don't-delete warning)
      // once `/cancel` confirms the server slot is gone; never mention it while the slot may still commit.
      if (isAdd) {
        setRowNote(fenced ? 'add-interrupted-created' : 'add-interrupted');
      } else {
        setRowNote(fenced ? 'interrupted-created' : 'interrupted');
      }
      setView('settings');
    } finally {
      if (mountedRef.current) setChanging(false);
    }
  };

  const onVerifyPasskeyChangeStep2 = async () => {
    if (changing || !stagedChange) return;
    if (needsBrowserForChange) {
      openVaultsInBrowser({ kind: stagedChange.mode === 'add' ? 'passkey-add' : 'passkey-change' });
      return;
    }
    const active = stagedChange;
    const beforeKeys = passkey?.keys;
    verifyStagedIdRef.current = null;
    setChanging(true);
    setChangeError(null);
    setError(null);
    try {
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
        applyPasskeyChangedState(outcome.wrapMeta);
        if (!openRef.current) return;
        setStagedChange(null);
        setConfirmUncertain(false);
        setChangeError(null);
        if (outcome.passkey) {
          setHighlightedKeyId(findNewKeyId(beforeKeys, outcome.passkey.keys));
          updatePasskeyState(outcome.passkey);
        } else {
          void refreshSettingsSilently();
        }
        setRowNote(active.mode === 'add' ? 'added' : 'changed');
        setView('settings');
        return;
      }
      if (outcome.reason === 'commit_uncertain') {
        if (!openRef.current) return;
        setConfirmUncertain(true);
        setView('change-confirming');
        return;
      }
      if (outcome.reason === 'commit_uncertain_unchanged') {
        if (!openRef.current) return;
        setStagedChange(null);
        setConfirmUncertain(false);
        setChangeError(null);
        if (outcome.passkey) updatePasskeyState(outcome.passkey);
        else void refreshSettingsSilently();
        setRowNote(active.mode === 'add' ? 'add-interrupted-created' : 'interrupted-created');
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
      const fenced = await cancelStagedRotation(active.rotationId);
      if (!openRef.current) return;
      setStagedChange(null);
      setConfirmUncertain(false);
      setChangeError(null);
      if (outcome.reason !== 'cancelled') {
        setError(passkeyChangeFailureMessage(t, outcome));
      }
      if (active.mode === 'add') {
        setRowNote(fenced ? 'add-interrupted-created' : 'add-interrupted');
      } else {
        setRowNote(fenced ? 'interrupted-created' : 'interrupted');
      }
      setView('settings');
      void refreshSettingsSilently();
    } finally {
      if (mountedRef.current) setChanging(false);
    }
  };

  const onRetryConfirmPasskeyChange = async () => {
    const active: PendingPasskeyReconcile | null = pendingRevokeReconcile ?? (stagedChange
      ? {
          kind: 'commit',
          rotationId: stagedChange.rotationId,
          oldWrapMeta: stagedChange.oldWrapMeta,
          stagedNewWrapMeta: stagedChange.stagedNewWrapMeta,
          mode: stagedChange.mode,
        }
      : null);
    if (reconciling || !active) return;
    const beforeKeys = passkey?.keys;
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
        setPendingRevokeReconcile(null);
        setConfirmUncertain(false);
        setChangeError(null);
        if (reconciled.passkey) {
          setHighlightedKeyId(
            active.kind === 'revoke' ? null : findNewKeyId(beforeKeys, reconciled.passkey.keys),
          );
          updatePasskeyState(reconciled.passkey);
        } else {
          void refreshSettingsSilently();
        }
        setRowNote(active.kind === 'revoke' ? 'revoked' : active.mode === 'add' ? 'added' : 'changed');
        setView('settings');
        return;
      }
      if (reconciled.outcome === 'unchanged') {
        if (!openRef.current) return;
        setStagedChange(null);
        setPendingRevokeReconcile(null);
        setConfirmUncertain(false);
        setChangeError(null);
        if (reconciled.passkey) updatePasskeyState(reconciled.passkey);
        else void refreshSettingsSilently();
        setRowNote(
          active.kind === 'revoke'
            ? 'interrupted'
            : active.mode === 'add'
              ? 'add-interrupted-created'
              : 'interrupted-created',
        );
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
    if (!nextOpen) {
      if (verifyStagedIdRef.current) {
        const id = verifyStagedIdRef.current;
        verifyStagedIdRef.current = null;
        void cancelStagedRotation(id);
      }
      if (authorizedSessionRef.current) {
        void clearAuthorizedSession();
      }
    }
    onOpenChange(nextOpen);
  };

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
        ) : view === 'add-intro' ? (
          <VaultPasskeyAddIntroView
            busy={changing}
            error={changeError}
            entryIssue={nonDesktopEntryIssue}
            browserHandoff={needsBrowserForChange}
            onOpenInBrowser={() => openVaultsInBrowser({ kind: 'passkey-add' })}
            onCancel={() => {
              setChangeError(null);
              setView('settings');
            }}
            onStart={() => void onStartAddPasskeyStep1()}
          />
        ) : view === 'replace-step2' && authorizedSession ? (
          <VaultPasskeyReplaceStep2View
            otherKey={survivingOtherKey}
            targetKey={activeTargetKey}
            busy={changing}
            error={changeError}
            onCancel={() => void onCancelAuthorizedReplace()}
            onCreateNew={() => void onCreateReplacementOnAuthorized()}
            onChooseRevoke={
              activeTargetKey && survivingOtherKey
                ? () => {
                    setChangeError(null);
                    setView('revoke-confirm');
                  }
                : undefined
            }
          />
        ) : view === 'revoke-confirm' && authorizedSession && activeTargetKey && survivingOtherKey ? (
          <VaultPasskeyRevokeConfirmView
            targetKey={activeTargetKey}
            otherKey={survivingOtherKey}
            busy={changing}
            error={changeError}
            onBack={() => {
              setChangeError(null);
              setView('replace-step2');
            }}
            onConfirmRevoke={() => void onConfirmHalfwayRevoke()}
          />
        ) : view === 'change-intro' && passkey ? (
          <VaultPasskeyChangeIntroView
            protectedCount={passkey.protected_count}
            otherKey={twoPasskeysEnabled ? survivingOtherKey : null}
            targetKey={twoPasskeysEnabled ? activeTargetKey : null}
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
            mode={stagedChange?.mode}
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
            highlightedKeyId={highlightedKeyId}
            error={error}
            twoPasskeysEnabled={twoPasskeysEnabled}
            needsBrowserForAdd={needsBrowserForChange}
            onUnlockWindowChange={onUnlockWindowChange}
            onStrictChange={onStrictChange}
            onStartChange={onClickStartChange}
            onStartChangeKey={onClickStartChangeKey}
            onStartAdd={onClickStartAdd}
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
