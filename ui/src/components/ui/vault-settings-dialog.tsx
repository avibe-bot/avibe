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
  isVaultPasskeyFallback,
  openVaultsInBrowser,
  useVaultPasskeyHandoff,
  useVaultPasskeyPrfFallback,
  vaultPasskeyNeedsBrowser,
} from '@/lib/vaultBrowserHandoff';
import { vaultEntryIssue } from '@/lib/vaultEntry';
import { vaultErrorMessage } from '@/lib/vaultErrors';
import { friendlyProtectedUnlockError } from '@/lib/vaultProtectedUnlockError';
import {
  passkeyChangeFailureMessage,
  reconcilePasskeyChangeCommit,
  runPasskeyChangeStep1,
  runPasskeyChangeStep2,
  runTwoPasskeysSingleWindowFlow,
  shouldRefreshPasskeyAfterChangeError,
  type PendingPasskeyReconcile,
  type StagedPasskeyChange,
  type TwoPasskeysSingleWindowOutcome,
  type VaultSettingsInitialFlowOutcome,
} from '@/lib/vaultPasskeyChange';
import type { PasskeyRotateUiContext, PasskeyRotateUiKeyInfo } from '@/lib/vaultPasskeyChangeWire';
import {
  setCachedProtectedPasskeyKeys,
  subscribeVaultPasskeyStatusChanged,
} from '@/lib/vaultPasskeys';
import { passkeyResetFailureMessage, shouldRefreshPasskeyAfterResetError } from '@/lib/vaultPasskeyReset';
import { isValidVaultSessionPolicyShape, setVaultSandboxPolicy } from '@/lib/vaultSandboxPolicy';
import { isTwoPasskeysAddEnabled, isTwoPasskeysManagementEnabled } from '@/lib/vaultTwoPasskeysGate';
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

function findNewKeyIdByIds(
  beforeKeyIds: readonly string[],
  afterKeys: readonly VaultPasskeyKeySummary[] | undefined,
): string | null {
  if (!afterKeys || afterKeys.length === 0) return null;
  const priorIds = new Set(beforeKeyIds);
  const added = afterKeys.find((key) => !priorIds.has(key.id));
  return added?.id ?? afterKeys[afterKeys.length - 1]?.id ?? null;
}

function toUiKeyInfo(key: VaultPasskeyKeySummary): PasskeyRotateUiKeyInfo {
  return {
    providerId: key.is_legacy ? undefined : key.provider_id,
    createdAt: key.created_at,
  };
}

function isUnlockCancelledError(err: unknown): boolean {
  const code = typeof err === 'object' && err !== null && 'code' in err
    ? (err as { code?: unknown }).code
    : null;
  const rawMessage = err instanceof Error ? err.message : String(err ?? '');
  return (
    code === 'passkey_cancelled'
    || code === 'authorization_cancelled'
    || code === 'authorization_window_closed'
    || rawMessage.includes('passkey-cancelled')
    || rawMessage.includes('operation-cancelled')
    || rawMessage.includes('NotAllowed')
    || rawMessage.includes('AbortError')
  );
}

/**
 * Vault session settings (protocol v2 §8; ui/design: vault/passkey/*, vault/two-passkeys/settings-*):
 *
 * - Default add-only (`isTwoPasskeysAddEnabled() === true`, `isTwoPasskeysManagementEnabled() === false`):
 *   keeps 1-key legacy `[更换]` unchanged (browser-routed on Desktop App) and 2-key Settings read-only
 *   (no replace/revoke), while exposing `[添加第二把]` with the `3.2.14` rollback warning directly above it.
 * - Stage 1 kill switch (`VITE_VAULT_TWO_PASSKEYS_MANAGE=false`): hides `[添加第二把]` as well.
 * - Stage 2 (`isTwoPasskeysManagementEnabled() === true`): `[添加第二把]` and per-key `[更换]` open the
 *   single top-level `sandbox.avibe.bot` security window directly (carrying Steps 1 -> 2 -> reload
 *   -> 3 and halfway revoke in 4 clicks total, zero redundant Avibe dialogs; only `change-confirming`
 *   remains for uncertain network outcomes).
 */
export const VaultSettingsDialog: React.FC<{
  open: boolean;
  onOpenChange: (open: boolean) => void;
  initialFlowOutcome?: VaultSettingsInitialFlowOutcome | null;
  onPasskeyStatusChange?: (passkey: VaultPasskeyStatus | null) => void;
}> = ({
  open,
  onOpenChange,
  initialFlowOutcome,
  onPasskeyStatusChange,
}) => {
  const { t, i18n } = useTranslation();
  const api = useApi();
  const vault = useProtectedVault();
  const passkeyHandoff = useVaultPasskeyHandoff();
  const prfFallback = useVaultPasskeyPrfFallback();
  const addPasskeyEnabled = isTwoPasskeysAddEnabled();
  const twoPasskeysEnabled = isTwoPasskeysManagementEnabled();

  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [resetting, setResetting] = useState(false);
  const [changing, setChanging] = useState(false);
  const [unlocking, setUnlocking] = useState(false);
  const [reconciling, setReconciling] = useState(false);
  const [confirmUncertain, setConfirmUncertain] = useState(false);
  const [confirmMode, setConfirmMode] = useState<'add' | 'replace'>('replace');
  const [error, setError] = useState<string | null>(null);
  const [resetError, setResetError] = useState<string | null>(null);
  const [changeError, setChangeError] = useState<string | null>(null);
  const [unlockWindow, setUnlockWindow] = useState<VaultUnlockWindowChoice>('600');
  const [strict, setStrict] = useState(false);
  const [passkey, setPasskey] = useState<VaultPasskeyStatus | null>(null);
  const [view, setView] = useState<DialogView>('settings');
  const [rowNote, setRowNote] = useState<VaultPasskeyRowNote>(null);
  const [highlightedKeyId, setHighlightedKeyId] = useState<string | null>(null);
  const [stagedChange, setStagedChange] = useState<StagedPasskeyChange | null>(null);
  const [pendingReconcile, setPendingReconcile] = useState<PendingPasskeyReconcile | null>(null);

  // Serialize autosaves: only one PATCH in flight at a time. The controls are `disabled` while
  // saving, but this synchronous ref also blocks the sub-frame race (two changes fired before the
  // disable renders), so responses never interleave — a stale failure can't leave an optimistic
  // value displayed, and a slow response can't overwrite a newer one.
  const saveInFlightRef = useRef(false);
  // Monotonic generation bumped when any policy PATCH starts so an in-flight GET (initial load or
  // background refresh) can never overwrite a newer autosaved policy or revert `setVaultSandboxPolicy`.
  const policyGenerationRef = useRef(0);
  // Tracks a staged rotation sitting idle in `change-verify` so dismissing/closing the dialog
  // fires a single scoped `/cancel` without waiting 5 minutes for TTL expiry.
  const verifyStagedIdRef = useRef<string | null>(null);
  const pendingVerifyBeforeIdsRef = useRef<string[] | null>(null);
  const pendingHighlightBeforeIdsRef = useRef<string[] | null>(null);
  const pendingReconcileBeforeIdsRef = useRef<string[] | null>(null);
  const lastConsumedOutcomeIdRef = useRef<number | null>(null);
  const openRef = useLatestRef(open);
  const onPasskeyStatusChangeRef = useLatestRef(onPasskeyStatusChange);
  const mountedRef = useRef(true);

  const updatePasskeyState = useCallback(
    (next: VaultPasskeyStatus | null) => {
      setPasskey(next);
      setCachedProtectedPasskeyKeys(next?.keys);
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
          if (mountedRef.current && openRef.current && res.passkey) updatePasskeyState(res.passkey);
          return true;
        }
        return false;
      } catch {
        return false;
      }
    },
    [api, openRef, updatePasskeyState],
  );
  const cancelStagedRotationRef = useLatestRef(cancelStagedRotation);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      const pendingVerifyId = verifyStagedIdRef.current;
      verifyStagedIdRef.current = null;
      if (pendingVerifyId) void cancelStagedRotationRef.current(pendingVerifyId);
    };
  }, [cancelStagedRotationRef]);

  const applyLoadedSettings = useCallback(
    (
      res: Awaited<ReturnType<typeof api.getVaultSettings>>,
      { silent, policyGenAt, passkeyOnly = false }: { silent: boolean; policyGenAt: number; passkeyOnly?: boolean },
    ) => {
      if (res?.ok && hasValidPolicy(res)) {
        if (!passkeyOnly && policyGenAt === policyGenerationRef.current && !saveInFlightRef.current) {
          // Derive the controls from the validated `policy`, not the unvalidated `settings` — a
          // skewed deploy could return a valid policy with a missing/malformed `settings` block,
          // and reading `settings` would default the controls to relaxed values.
          setUnlockWindow(unlockWindowChoice(res.policy.windowSeconds));
          setStrict(res.policy.strictApprovals);
          setVaultSandboxPolicy(res.policy);
        }
        if (pendingHighlightBeforeIdsRef.current && res.passkey?.keys) {
          setHighlightedKeyId(findNewKeyIdByIds(pendingHighlightBeforeIdsRef.current, res.passkey.keys));
          pendingHighlightBeforeIdsRef.current = null;
        }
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

  const refreshSettingsSilently = useCallback(async (opts: { passkeyOnly?: boolean } = {}) => {
    const policyGenAt = policyGenerationRef.current;
    try {
      const res = await api.getVaultSettings();
      if (openRef.current) applyLoadedSettings(res, { silent: true, policyGenAt, passkeyOnly: opts.passkeyOnly });
    } catch {
      // Keep inline error visible; silent refresh is best-effort.
    }
  }, [api, applyLoadedSettings, openRef]);

  /**
   * Shared finish handler for Stage-2 single-window flows (add, replace, halfway revoke),
   * used identically whether the flow started inside Settings or from the VaultsPage top notice.
   */
  const applyTwoPasskeysOutcome = useCallback(
    (
      outcome: TwoPasskeysSingleWindowOutcome,
      opts: {
        mode: 'add' | 'replace';
        beforeKeyIds: readonly string[];
        skipOpenCheck?: boolean;
        skipRefresh?: boolean;
        skipApplyPasskeyChanged?: boolean;
      },
    ) => {
      if (outcome.ok) {
        // Always adopt & broadcast the committed root across all tabs even if Settings closed while in flight,
        // unless the caller (e.g. VaultsPage banner handoff) already applied it.
        if (!opts.skipApplyPasskeyChanged) applyPasskeyChangedState(outcome.wrapMeta);
        if (!mountedRef.current || (!opts.skipOpenCheck && !openRef.current)) return;
        setPendingReconcile(null);
        setConfirmUncertain(false);
        if (outcome.passkey) {
          pendingHighlightBeforeIdsRef.current = null;
          setHighlightedKeyId(
            outcome.action === 'revoked' ? null : findNewKeyIdByIds(opts.beforeKeyIds, outcome.passkey.keys),
          );
          updatePasskeyState(outcome.passkey);
        } else {
          pendingHighlightBeforeIdsRef.current = outcome.action === 'revoked' ? null : [...opts.beforeKeyIds];
          if (!opts.skipRefresh) void refreshSettingsSilently();
        }
        setRowNote(outcome.action === 'added' ? 'added' : outcome.action === 'revoked' ? 'revoked' : 'changed');
        setView('settings');
        return;
      }
      if (!mountedRef.current || (!opts.skipOpenCheck && !openRef.current)) {
        if (outcome.reason === 'verify_window_needed' && outcome.staged) {
          void cancelStagedRotation(outcome.staged.rotationId);
        }
        return;
      }
      if (outcome.reason === 'verify_window_needed' && outcome.staged) {
        verifyStagedIdRef.current = outcome.staged.rotationId;
        pendingVerifyBeforeIdsRef.current = [...opts.beforeKeyIds];
        setStagedChange(outcome.staged);
        setConfirmMode(opts.mode);
        setConfirmUncertain(false);
        setChangeError(null);
        setError(null);
        setView('change-verify');
        return;
      }
      if (outcome.reason === 'browser_fallback') {
        if (outcome.stage === 'after-create') {
          setRowNote(opts.mode === 'add' ? 'add-interrupted-created' : 'interrupted-created');
          if (!opts.skipRefresh) void refreshSettingsSilently();
        }
        setView('settings');
        return;
      }
      if (outcome.reason === 'commit_uncertain' && outcome.reconcile) {
        pendingReconcileBeforeIdsRef.current = [...opts.beforeKeyIds];
        setConfirmMode(opts.mode);
        setPendingReconcile(outcome.reconcile);
        setConfirmUncertain(true);
        setView('change-confirming');
        return;
      }
      if (outcome.reason === 'commit_uncertain_unchanged') {
        if (outcome.passkey) updatePasskeyState(outcome.passkey);
        else if (!opts.skipRefresh) void refreshSettingsSilently();
        setRowNote(
          opts.mode === 'add'
            ? (outcome.stage === 'after-create' ? 'add-interrupted-created' : 'add-interrupted')
            : (outcome.stage === 'after-create' ? 'interrupted-created' : 'interrupted'),
        );
        setView('settings');
        return;
      }
      // The sandbox window already showed the time-over card for `passkey_rotate_expired`, so
      // Settings treats it like a cancel: silent before a key was created, and shows the
      // "留着不碍事，先别去删" note when a passkey had already been created.
      if (outcome.reason === 'cancelled' || outcome.code === 'passkey_rotate_expired') {
        setRowNote(
          opts.mode === 'add'
            ? (outcome.stage === 'after-create' ? 'add-interrupted-created' : 'add-interrupted')
            : (outcome.stage === 'after-create' ? 'interrupted-created' : 'interrupted'),
        );
        setView('settings');
        if (!opts.skipRefresh) void refreshSettingsSilently();
        return;
      }
      if (outcome.stage === 'after-create') {
        setRowNote(opts.mode === 'add' ? 'add-interrupted-created' : 'interrupted-created');
      }
      setError(passkeyChangeFailureMessage(t, outcome));
      setView('settings');
      if (!opts.skipRefresh && (shouldRefreshPasskeyAfterChangeError(outcome.code) || outcome.stage === 'after-create')) {
        void refreshSettingsSilently();
      }
    },
    [cancelStagedRotation, openRef, refreshSettingsSilently, t, updatePasskeyState],
  );
  const applyTwoPasskeysOutcomeRef = useLatestRef(applyTwoPasskeysOutcome);

  useEffect(() => {
    if (!open) {
      const pendingVerifyId = verifyStagedIdRef.current;
      verifyStagedIdRef.current = null;
      if (pendingVerifyId) void cancelStagedRotation(pendingVerifyId);
      pendingVerifyBeforeIdsRef.current = null;
      pendingHighlightBeforeIdsRef.current = null;
      pendingReconcileBeforeIdsRef.current = null;
      setView('settings');
      setRowNote(null);
      setHighlightedKeyId(null);
      setResetError(null);
      setChangeError(null);
      setConfirmUncertain(false);
      setConfirmMode('replace');
      setStagedChange(null);
      setPendingReconcile(null);
      return;
    }
    let alive = true;
    pendingVerifyBeforeIdsRef.current = null;
    pendingHighlightBeforeIdsRef.current = null;
    pendingReconcileBeforeIdsRef.current = null;
    setLoading(true);
    setError(null);
    setResetError(null);
    setChangeError(null);
    setConfirmUncertain(false);
    setConfirmMode('replace');
    setView('settings');
    setRowNote(null);
    setHighlightedKeyId(null);
    setStagedChange(null);
    setPendingReconcile(null);

    const policyGenAt = policyGenerationRef.current;
    api
      .getVaultSettings()
      .then((res) => {
        if (!alive) return;
        applyLoadedSettings(res, { silent: false, policyGenAt });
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

  // Consume any handoff outcome from the VaultsPage top notice AFTER the open/reset effect above
  // AND whenever a new handoff arrives while Settings is already open (e.g. user opened Settings
  // manually while a Banner passkey flow was still in flight).
  useEffect(() => {
    if (!open || !initialFlowOutcome) return;
    if (lastConsumedOutcomeIdRef.current === initialFlowOutcome.id) return;
    lastConsumedOutcomeIdRef.current = initialFlowOutcome.id;
    applyTwoPasskeysOutcomeRef.current(initialFlowOutcome.outcome, {
      mode: initialFlowOutcome.mode,
      beforeKeyIds: initialFlowOutcome.beforeKeyIds,
      skipOpenCheck: true,
      skipRefresh: true,
      skipApplyPasskeyChanged: true,
    });
  }, [open, initialFlowOutcome]);

  useEffect(() => {
    if (!open) return;
    return subscribeVaultPasskeyStatusChanged(() => {
      void refreshSettingsSilently({ passkeyOnly: true });
    });
  }, [open, refreshSettingsSilently]);

  // Auto-save on change — a settings dialog with immediate controls reads best without a Save button.
  // The control is updated optimistically for instant feedback, so `revert` restores the prior value
  // if the daemon rejects the change (otherwise the control would show a value that wasn't saved).
  // The daemon returns the normalized settings + policy, so mirror both back on success.
  const save = useCallback(
    async (patch: Partial<VaultSettings>, revert: () => void): Promise<boolean> => {
      policyGenerationRef.current += 1;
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
    if (resetting || unlocking) return;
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

  const needsBrowserForChange = (!twoPasskeysEnabled && isDesktopShell()) || passkeyHandoff !== null || vaultPasskeyNeedsBrowser();
  const needsBrowserForAdd = passkeyHandoff !== null || vaultPasskeyNeedsBrowser();
  const rawEntryIssue = vaultEntryIssue();
  const nonDesktopEntryIssue =
    rawEntryIssue === 'address' || rawEntryIssue === 'browser' ? rawEntryIssue : null;

  const ownerKeys = passkey?.is_owner && Array.isArray(passkey.keys) ? passkey.keys : [];

  /**
   * Direct single-window launcher (ui/design: vault/two-passkeys/* & vault/two-passkeys-window/*):
   * clicking `[添加第二把]` (or `[更换]` in full Stage 2) opens the security window AT ONCE with
   * zero intermediate Avibe dialogs. Add never modifies or removes the first passkey; replace/revoke
   * stays gated behind `twoPasskeysEnabled`.
   */
  const runDirectTwoPasskeysFlow = async (mode: 'add' | 'replace', targetFactorId?: string) => {
    if (changing || unlocking) return;
    if (mode === 'add' ? !addPasskeyEnabled : !twoPasskeysEnabled) return;
    const needsBrowser = mode === 'add' ? needsBrowserForAdd : needsBrowserForChange;
    if (needsBrowser) {
      openVaultsInBrowser({ kind: mode === 'add' ? 'passkey-add' : 'passkey-change' });
      return;
    }
    const beforeKeyIds = (passkey?.keys ?? []).map((key) => key.id);
    let uiContext: PasskeyRotateUiContext | undefined;
    if (mode === 'add') {
      const firstKey = ownerKeys[0];
      if (firstKey) uiContext = { firstKey: toUiKeyInfo(firstKey) };
    } else {
      const targetKey = targetFactorId
        ? ownerKeys.find((key) => key.id === targetFactorId)
        : ownerKeys[0];
      const otherKey = targetKey ? ownerKeys.find((key) => key.id !== targetKey.id) ?? null : null;
      if (targetKey) {
        uiContext = {
          targetKey: toUiKeyInfo(targetKey),
          otherKey: otherKey ? toUiKeyInfo(otherKey) : null,
        };
      }
    }

    setChanging(true);
    setError(null);
    setChangeError(null);
    try {
      const outcome = await runTwoPasskeysSingleWindowFlow(
        { api },
        {
          mode,
          ...(targetFactorId ? { targetFactorId } : {}),
          ...(uiContext ? { uiContext } : {}),
          onConfirming: () => {
            if (openRef.current) {
              setConfirmMode(mode);
              setConfirmUncertain(false);
              setView('change-confirming');
            }
          },
        },
      );
      applyTwoPasskeysOutcome(outcome, { mode, beforeKeyIds });
    } finally {
      if (mountedRef.current) setChanging(false);
    }
  };

  const onClickStartChange = () => {
    if (twoPasskeysEnabled) {
      void runDirectTwoPasskeysFlow('replace', ownerKeys[0]?.id);
      return;
    }
    if (needsBrowserForChange) {
      openVaultsInBrowser({ kind: 'passkey-change' });
      return;
    }
    setError(null);
    setChangeError(null);
    setView('change-intro');
  };

  const onClickStartChangeKey = (factorId: string) => {
    if (twoPasskeysEnabled) {
      void runDirectTwoPasskeysFlow('replace', factorId);
      return;
    }
    onClickStartChange();
  };

  const onClickStartAdd = () => {
    void runDirectTwoPasskeysFlow('add');
  };

  const onUnlockNow = async () => {
    if (unlocking || changing || resetting || reconciling) return;
    if (needsBrowserForChange) {
      openVaultsInBrowser({ kind: 'passkey-change' });
      return;
    }
    setUnlocking(true);
    setError(null);
    try {
      // Always rediscover the uncached durable root first (even if this tab cached/unlocked an
      // older root before a passkey revoke/replace happened on another device).
      try {
        await vault.refresh({ force: true, throwOnError: true });
      } catch (refreshErr: unknown) {
        if (!openRef.current) return;
        const code = typeof refreshErr === 'object' && refreshErr !== null && 'code' in refreshErr
          ? (refreshErr as { code?: unknown }).code
          : null;
        if (typeof code === 'string' && code) {
          setError(
            friendlyProtectedUnlockError(
              t,
              vaultErrorMessage(t, refreshErr, t('vaults.protectedUnlock.errors.discoveryFailed'), i18n?.language),
              false,
            ),
          );
        } else {
          setError(t('vaults.protectedUnlock.errors.discoveryFailed'));
        }
        return;
      }
      if (!vault.hasPasskey()) {
        if (openRef.current) setError(t('vaults.protectedUnlock.errors.discoveryFailed'));
        return;
      }
      await vault.unlockPasskey();
      if (openRef.current) await refreshSettingsSilently({ passkeyOnly: true });
    } catch (err: unknown) {
      if (!openRef.current) return;
      if (isVaultPasskeyFallback(err) || isUnlockCancelledError(err)) return;
      const code = typeof err === 'object' && err !== null && 'code' in err
        ? (err as { code?: unknown }).code
        : null;
      const raw = code === 'passkey_prf_unavailable'
        ? 'passkey-prf-unavailable'
        : vaultErrorMessage(t, err, t('vaults.protectedUnlock.errors.wrongFactor'), i18n?.language);
      setError(friendlyProtectedUnlockError(t, raw, false));
    } finally {
      if (mountedRef.current) setUnlocking(false);
    }
  };

  // ---- Stage 1 legacy 1-for-1 passkey change handlers ----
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
      const outcome = await runPasskeyChangeStep1({ api });
      if (!mountedRef.current || !openRef.current) {
        if (outcome.ok && 'staged' in outcome) void cancelStagedRotation(outcome.staged.rotationId);
        return;
      }
      if (outcome.ok && 'staged' in outcome) {
        verifyStagedIdRef.current = outcome.staged.rotationId;
        setStagedChange(outcome.staged);
        setConfirmUncertain(false);
        setChangeError(null);
        setView('change-verify');
        return;
      }
      if (!outcome.ok) {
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
      }
    } finally {
      if (mountedRef.current) setChanging(false);
    }
  };

  const onCancelPasskeyChangeVerify = async () => {
    if (changing) return;
    const current = stagedChange;
    const currentMode = current?.mode ?? 'replace';
    verifyStagedIdRef.current = null;
    pendingVerifyBeforeIdsRef.current = null;
    setChanging(true);
    try {
      const fenced = current ? await cancelStagedRotation(current.rotationId) : false;
      if (!openRef.current) return;
      setStagedChange(null);
      setConfirmUncertain(false);
      setChangeError(null);
      // Only mention the unused passkey created in Step 1 (with the keep-it / don't-delete warning)
      // once `/cancel` confirms the server slot is gone; never mention it while the slot may still commit.
      setRowNote(
        currentMode === 'add'
          ? (fenced ? 'add-interrupted-created' : 'add-interrupted')
          : (fenced ? 'interrupted-created' : 'interrupted'),
      );
      setView('settings');
    } finally {
      if (mountedRef.current) setChanging(false);
    }
  };

  const onVerifyPasskeyChangeStep2 = async () => {
    if (changing || !stagedChange) return;
    const active = stagedChange;
    const activeMode = active.mode ?? 'replace';
    const needsBrowser = activeMode === 'add' ? needsBrowserForAdd : needsBrowserForChange;
    if (needsBrowser) {
      verifyStagedIdRef.current = null;
      pendingVerifyBeforeIdsRef.current = null;
      void cancelStagedRotation(active.rotationId);
      setStagedChange(null);
      setConfirmUncertain(false);
      setChangeError(null);
      setView('settings');
      openVaultsInBrowser({ kind: activeMode === 'add' ? 'passkey-add' : 'passkey-change' });
      return;
    }
    const beforeKeyIds = pendingVerifyBeforeIdsRef.current ?? (passkey?.keys ?? []).map((key) => key.id);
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
              setConfirmMode(activeMode);
              setConfirmUncertain(false);
              setView('change-confirming');
            }
          },
        },
      );
      if (outcome.ok) {
        applyPasskeyChangedState(outcome.wrapMeta);
        if (!openRef.current) return;
        pendingVerifyBeforeIdsRef.current = null;
        setStagedChange(null);
        setConfirmUncertain(false);
        setChangeError(null);
        if (outcome.passkey) {
          pendingHighlightBeforeIdsRef.current = null;
          setHighlightedKeyId(findNewKeyIdByIds(beforeKeyIds, outcome.passkey.keys));
          updatePasskeyState(outcome.passkey);
        } else {
          pendingHighlightBeforeIdsRef.current = [...beforeKeyIds];
          void refreshSettingsSilently();
        }
        setRowNote(activeMode === 'add' ? 'added' : 'changed');
        setView('settings');
        return;
      }
      if (outcome.reason === 'commit_uncertain') {
        if (!openRef.current) return;
        pendingReconcileBeforeIdsRef.current = [...beforeKeyIds];
        setConfirmMode(activeMode);
        setConfirmUncertain(true);
        setView('change-confirming');
        return;
      }
      if (outcome.reason === 'commit_uncertain_unchanged') {
        if (!openRef.current) return;
        pendingVerifyBeforeIdsRef.current = null;
        setStagedChange(null);
        setConfirmUncertain(false);
        setChangeError(null);
        if (outcome.passkey) updatePasskeyState(outcome.passkey);
        else void refreshSettingsSilently();
        setRowNote(activeMode === 'add' ? 'add-interrupted-created' : 'interrupted-created');
        setView('settings');
        return;
      }
      if (outcome.reason === 'browser_fallback') {
        const fenced = await cancelStagedRotation(active.rotationId);
        if (!openRef.current) return;
        pendingVerifyBeforeIdsRef.current = null;
        setStagedChange(null);
        setConfirmUncertain(false);
        setChangeError(null);
        setRowNote(
          activeMode === 'add'
            ? (fenced ? 'add-interrupted-created' : 'add-interrupted')
            : (fenced ? 'interrupted-created' : 'interrupted'),
        );
        setView('settings');
        void refreshSettingsSilently();
        return;
      }
      if (outcome.reason === 'verify_window_needed') {
        if (!mountedRef.current || !openRef.current) {
          void cancelStagedRotation(active.rotationId);
          return;
        }
        verifyStagedIdRef.current = active.rotationId;
        setView('change-verify');
        return;
      }
      if (outcome.reason === 'popup_blocked') {
        if (!mountedRef.current || !openRef.current) {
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
      pendingVerifyBeforeIdsRef.current = null;
      setStagedChange(null);
      setConfirmUncertain(false);
      setChangeError(null);
      if (outcome.reason !== 'cancelled') {
        setError(passkeyChangeFailureMessage(t, outcome));
      }
      setRowNote(
        activeMode === 'add'
          ? (fenced ? 'add-interrupted-created' : 'add-interrupted')
          : (fenced ? 'interrupted-created' : 'interrupted'),
      );
      setView('settings');
      void refreshSettingsSilently();
    } finally {
      if (mountedRef.current) setChanging(false);
    }
  };

  const onRetryConfirmPasskeyChange = async () => {
    const active: PendingPasskeyReconcile | null = pendingReconcile ?? (stagedChange
      ? {
          kind: 'commit',
          rotationId: stagedChange.rotationId,
          oldWrapMeta: stagedChange.oldWrapMeta,
          stagedNewWrapMeta: stagedChange.stagedNewWrapMeta,
          mode: stagedChange.mode,
        }
      : null);
    if (reconciling || !active) return;
    const beforeKeyIds = pendingReconcileBeforeIdsRef.current ?? (passkey?.keys ?? []).map((key) => key.id);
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
        pendingReconcileBeforeIdsRef.current = null;
        setStagedChange(null);
        setPendingReconcile(null);
        setConfirmUncertain(false);
        setChangeError(null);
        if (reconciled.passkey) {
          setHighlightedKeyId(
            active.kind === 'revoke' ? null : findNewKeyIdByIds(beforeKeyIds, reconciled.passkey.keys),
          );
          updatePasskeyState(reconciled.passkey);
        } else {
          pendingHighlightBeforeIdsRef.current = active.kind === 'revoke' ? null : [...beforeKeyIds];
          void refreshSettingsSilently();
        }
        setRowNote(active.kind === 'revoke' ? 'revoked' : active.mode === 'add' ? 'added' : 'changed');
        setView('settings');
        return;
      }
      if (reconciled.outcome === 'unchanged') {
        if (!openRef.current) return;
        pendingReconcileBeforeIdsRef.current = null;
        setStagedChange(null);
        setPendingReconcile(null);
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
    if (!nextOpen && verifyStagedIdRef.current) {
      const id = verifyStagedIdRef.current;
      verifyStagedIdRef.current = null;
      void cancelStagedRotation(id);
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
        ) : view === 'change-intro' && passkey ? (
          <VaultPasskeyChangeIntroView
            protectedCount={passkey.protected_count}
            busy={changing}
            error={changeError}
            entryIssue={nonDesktopEntryIssue}
            browserHandoff={needsBrowserForChange}
            passkeyHandoff={passkeyHandoff}
            prfFallback={prfFallback}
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
            step={stagedChange?.mode === 'add' || twoPasskeysEnabled ? null : undefined}
            busy={changing}
            error={changeError}
            onCancel={() => void onCancelPasskeyChangeVerify()}
            onVerify={() => void onVerifyPasskeyChangeStep2()}
          />
        ) : view === 'change-confirming' ? (
          <VaultPasskeyChangeConfirmingView
            mode={confirmMode}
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
            addPasskeyEnabled={addPasskeyEnabled}
            needsBrowserForAdd={needsBrowserForAdd}
            passkeyHandoff={passkeyHandoff}
            prfFallback={prfFallback}
            entryIssue={nonDesktopEntryIssue}
            actionBusy={changing}
            unlocking={unlocking}
            onUnlockWindowChange={onUnlockWindowChange}
            onStrictChange={onStrictChange}
            onStartChange={onClickStartChange}
            onStartChangeKey={onClickStartChangeKey}
            onStartAdd={onClickStartAdd}
            onUnlockNow={() => void onUnlockNow()}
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
