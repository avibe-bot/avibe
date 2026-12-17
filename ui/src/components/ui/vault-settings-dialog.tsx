import { useCallback, useEffect, useRef, useState } from 'react';
import { Check, KeyRound, Loader2 } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { useApi, type VaultPasskeyStatus, type VaultSettings } from '@/context/ApiContext';
import { useLatestRef } from '@/lib/useLatestRef';
import { passkeyResetFailureMessage, shouldRefreshPasskeyAfterResetError } from '@/lib/vaultPasskeyReset';
import { isValidVaultSessionPolicyShape, setVaultSandboxPolicy } from '@/lib/vaultSandboxPolicy';
import { useProtectedVault } from '@/lib/useProtectedVault';
import { Badge } from './badge';
import { Button } from './button';
import { Dialog, DialogContent, DialogTitle } from './dialog';
import { SegmentedRadio } from './segmented';
import { Switch } from './switch';
import {
  VaultPasskeyDialogHead,
  VaultPasskeyLostView,
  VaultPasskeyResetConfirmView,
  VaultPasskeySection,
} from './vault-passkey-views';

type UnlockWindowChoice = '300' | '600' | '1800';
type DialogView = 'settings' | 'reset-confirm' | 'lost';

function unlockWindowChoice(seconds: number | undefined): UnlockWindowChoice {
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
  is_owner: true,
  legacy: false,
};

/**
 * Vault session settings (protocol v2 §8; ui/design: vault/passkey/settings-none,
 * vault/passkey/settings-protected, vault/passkey/settings-empty, vault/passkey/settings-legacy,
 * vault/passkey/settings-member, vault/passkey/reset-done): the unlock-window length, the
 * Strict-approvals toggle, and the Vault's passkey status/reset flow, persisted daemon-side via
 * `GET/PATCH /api/vault/settings` and `POST /api/vault/passkey/reset`. Saving also refreshes the
 * parent's policy mirror so the next sandbox handshake/unlock runs under the new values (the
 * sandbox is the enforcer; this mirror is display + unlock-hint only).
 */
export const VaultSettingsDialog: React.FC<{ open: boolean; onOpenChange: (open: boolean) => void }> = ({
  open,
  onOpenChange,
}) => {
  const { t } = useTranslation();
  const api = useApi();
  const vault = useProtectedVault();
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [resetting, setResetting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [resetError, setResetError] = useState<string | null>(null);
  const [unlockWindow, setUnlockWindow] = useState<UnlockWindowChoice>('600');
  const [strict, setStrict] = useState(false);
  const [passkey, setPasskey] = useState<VaultPasskeyStatus | null>(null);
  const [view, setView] = useState<DialogView>('settings');
  const [resetDone, setResetDone] = useState(false);
  // Serialize autosaves: only one PATCH in flight at a time. The controls are `disabled` while
  // saving, but this synchronous ref also blocks the sub-frame race (two changes fired before the
  // disable renders), so responses never interleave — a stale failure can't leave an optimistic
  // value displayed, and a slow response can't overwrite a newer one.
  const saveInFlightRef = useRef(false);
  const openRef = useLatestRef(open);
  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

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
      // Keep the inline reset error visible; silent refresh is best-effort.
    }
  }, [api, applyLoadedSettings]);

  useEffect(() => {
    if (!open) {
      setView('settings');
      setResetDone(false);
      setResetError(null);
      return;
    }
    let alive = true;
    setLoading(true);
    setError(null);
    setResetError(null);
    setView('settings');
    setResetDone(false);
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
  }, [open, api, applyLoadedSettings]);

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
        setSaving(false);
        saveInFlightRef.current = false;
      }
    },
    [api, t],
  );

  const onUnlockWindowChange = (next: UnlockWindowChoice) => {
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
      setResetDone(true);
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

  const passkeyStatusLine = passkey
    ? !passkey.configured
      ? t('vaults.settings.passkey.statusNone')
      : passkey.protected_count > 0
        ? t('vaults.settings.passkey.statusProtected', { count: passkey.protected_count })
        : t('vaults.settings.passkey.statusEmpty')
    : null;

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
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
        ) : (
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
                    <SegmentedRadio<UnlockWindowChoice>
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

                {/* Passkey status & reset (owner-only when no Protected items exist). */}
                {passkey ? (
                  <VaultPasskeySection>
                    <div className="flex items-center gap-3">
                      <span className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-field text-mint-ink">
                        <KeyRound className="size-4" />
                      </span>
                      <div className="flex min-w-0 flex-1 flex-col gap-0.5">
                        <span className="flex items-center gap-2 text-passkey-body font-semibold text-foreground">
                          {t('vaults.settings.passkey.title')}
                          {resetDone && (
                            <Badge variant="success" className="px-1.5 py-0 text-2xs">
                              <Check className="size-2.5" />
                              {t('vaults.settings.passkey.resetBadge')}
                            </Badge>
                          )}
                        </span>
                        <span className="text-xs text-muted">{passkeyStatusLine}</span>
                      </div>
                      {passkey.can_reset && (
                        <Button
                          type="button"
                          variant="outline"
                          size="sm"
                          className="shrink-0 max-md:h-10"
                          onClick={() => {
                            setResetError(null);
                            setView('reset-confirm');
                          }}
                        >
                          {t('vaults.settings.passkey.reset')}
                        </Button>
                      )}
                    </div>
                    <div className="mt-2 flex flex-col gap-1 pl-12 text-xs leading-relaxed">
                      {!passkey.configured && (
                        <span className="text-muted">{t('vaults.settings.passkey.noteNone')}</span>
                      )}
                      {passkey.configured && !passkey.is_owner && (
                        <span className="text-muted">{t('vaults.settings.passkey.noteMember')}</span>
                      )}
                      {passkey.configured
                        && passkey.is_owner
                        && passkey.reset_blocked_reason === 'conversion_in_flight' && (
                        <span className="text-muted">
                          {t('vaults.settings.passkey.noteConversionInFlight')}
                        </span>
                      )}
                      {passkey.configured && passkey.is_owner && (
                        <button
                          type="button"
                          onClick={() => setView('lost')}
                          className="w-fit cursor-pointer text-left font-medium text-cyan-ink hover:underline"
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
        )}
      </DialogContent>
    </Dialog>
  );
};
