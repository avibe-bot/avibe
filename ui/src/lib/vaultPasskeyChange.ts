// Client-side orchestrator for 1-for-1 Protected Vault Passkey replacement.
// Plaintext VMK and PRF outputs NEVER enter the Avibe page:
//
// Step 1 (Sandbox Instance #1):
//   1. Preopen top-level sandbox window synchronously from the user's click.
//   2. POST /api/vault/passkey/change/begin -> signed authorize context + old wrap_meta.
//   3. Sandbox #1 authorizePasskeyRotate (Tap 1: verify old passkey + unwrap VMK in sandbox).
//   4. POST /api/vault/passkey/change/authorize -> server_nonce + new user handle + registration options.
//   5. Sandbox #1 createReplacementPasskey (Tap 2: create replacement passkey, re-wrap VMK, compute tag1).
//   6. POST /api/vault/passkey/change/stage -> verify_context + staged_new_wrap_meta + sample_record.
//   7. IMMEDIATELY destroy Sandbox Instance #1 via resetVaultSandboxClient().
//
// Step 2 (Brand-new Sandbox Instance #2):
//   1. Preopen fresh top-level sandbox window synchronously from the user's click.
//   2. Mount fresh Sandbox #2 and call verifyReplacementPasskey (Tap 3: fresh PRF unwrap,
//      open sample_record DEK without touching plaintext, compute tag2).
//   3. POST /api/vault/passkey/change/commit -> atomic cutover of all Protected rows + factor.
//   4. If the /commit response is lost (network/timeout), enter Confirming and reconcile against
//      uncached GET /api/vault/vmk + GET /api/vault/settings.
import type { TFunction } from 'i18next';

import type {
  ApiContextType,
  VaultPasskeyChangeBlockedReason,
  VaultPasskeyStatus,
} from '@/context/ApiContext';
import { isVaultPasskeyFallback } from './vaultBrowserHandoff';
import { vaultErrorMessage } from './vaultErrors';
import {
  samePasskeyRootWrapMeta,
  type PasskeyRotateAuthorizeContext,
  type PasskeyRotateAuthorizeResult,
  type PasskeyRotateCreateResult,
  type PasskeyRotateSampleRecord,
  type PasskeyRotateVerifyContext,
  type PasskeyRotateVerifyResult,
} from './vaultPasskeyChangeWire';
import {
  getVaultSandboxClient,
  openVaultAuthorizationWindow,
  resetVaultSandboxClient,
  type VaultAuthorizationWindow,
} from './vaultSandboxClient';
import type { VaultPasskeyDiagnosticFlow } from './vaultPasskeyDiagnostics';

export type StagedPasskeyChange = {
  rotationId: string;
  verifyContext: PasskeyRotateVerifyContext;
  stagedNewWrapMeta: string;
  sampleRecord: PasskeyRotateSampleRecord;
  oldWrapMeta: string;
};

export type PasskeyChangeFailureReason =
  | 'cancelled'
  | 'popup_blocked'
  | 'browser_fallback'
  | 'prf_unavailable'
  | 'sandbox_unavailable'
  | 'expired'
  | 'authz_invalid'
  | 'owner_only'
  | 'conversion_in_flight'
  | 'no_protected_items'
  | 'factor_unavailable'
  | 'legacy_registration_missing'
  | 'state_changed'
  | 'root_mismatch'
  | 'proof_mismatch'
  | 'passkey_change_in_flight'
  | 'invalid_request'
  | 'commit_uncertain_unchanged'
  | 'commit_uncertain'
  | 'failed';

export type PasskeyChangeReconcileOutcome =
  | {
      ok: true;
      outcome: 'changed';
      wrapMeta: string;
      passkey?: VaultPasskeyStatus;
    }
  | {
      ok: false;
      outcome: 'unchanged';
      passkey?: VaultPasskeyStatus;
    }
  | {
      ok: false;
      outcome: 'uncertain';
    };

export type PasskeyChangeStep1Outcome =
  | { ok: true; staged: StagedPasskeyChange }
  | {
      ok: false;
      stage: 'before-create' | 'after-create';
      reason: PasskeyChangeFailureReason;
      code?: string;
      message?: string;
    };

export type PasskeyChangeStep2Outcome =
  | {
      ok: true;
      changed: true;
      wrapMeta: string;
      passkey?: VaultPasskeyStatus;
    }
  | {
      ok: false;
      reason: PasskeyChangeFailureReason;
      code?: string;
      message?: string;
      passkey?: VaultPasskeyStatus;
    };

export type PasskeyChangeApi = Pick<
  ApiContextType,
  | 'beginVaultPasskeyChange'
  | 'authorizeVaultPasskeyChange'
  | 'stageVaultPasskeyChange'
  | 'commitVaultPasskeyChange'
  | 'cancelVaultPasskeyChange'
  | 'getVaultVmk'
  | 'getVaultSettings'
>;

export type PasskeyChangeSandbox = {
  authorizePasskeyRotate: (
    payload: { context: PasskeyRotateAuthorizeContext; wrapMeta: string },
    authorizationWindow?: string,
  ) => Promise<PasskeyRotateAuthorizeResult>;
  createReplacementPasskey: (
    payload: {
      rotationId: string;
      serverNonce: string;
      vaultUserHandle: string;
      authzRegistrationOptions: Record<string, unknown>;
    },
    authorizationWindow?: string,
  ) => Promise<PasskeyRotateCreateResult>;
  verifyReplacementPasskey: (
    payload: {
      context: PasskeyRotateVerifyContext;
      stagedNewWrapMeta: string;
      sampleRecord: PasskeyRotateSampleRecord;
    },
    authorizationWindow?: string,
  ) => Promise<PasskeyRotateVerifyResult>;
  cancelPasskeyRotate: () => Promise<void>;
};

export type PasskeyChangeDeps = {
  api: PasskeyChangeApi;
  getSandbox?: () => Promise<PasskeyChangeSandbox>;
  resetSandbox?: () => void;
  openAuthWindow?: (flow?: VaultPasskeyDiagnosticFlow) => VaultAuthorizationWindow | null;
};

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);

const errorCode = (error: unknown): string | undefined =>
  isRecord(error) && typeof error.code === 'string' && error.code ? error.code : undefined;

const errorText = (error: unknown): string | undefined => {
  if (error instanceof Error && error.message.trim()) return error.message.trim();
  if (isRecord(error) && typeof error.message === 'string' && error.message.trim()) {
    return error.message.trim();
  }
  return undefined;
};

const SERVER_REASONS: Record<string, PasskeyChangeFailureReason> = {
  invalid_request: 'invalid_request',
  authz_invalid: 'authz_invalid',
  not_owner: 'owner_only',
  vault_secret_access_denied: 'owner_only',
  no_protected_items: 'no_protected_items',
  conversion_in_flight: 'conversion_in_flight',
  sandbox_unsupported: 'sandbox_unavailable',
  factor_unavailable: 'factor_unavailable',
  legacy_registration_missing: 'legacy_registration_missing',
  state_changed: 'state_changed',
  root_mismatch: 'root_mismatch',
  proof_mismatch: 'proof_mismatch',
  passkey_change_in_flight: 'passkey_change_in_flight',
};

const SANDBOX_REASONS: Record<string, PasskeyChangeFailureReason> = {
  authorization_cancelled: 'cancelled',
  authorization_window_closed: 'cancelled',
  passkey_cancelled: 'cancelled',
  vault_operation_aborted: 'cancelled',
  sandbox_reset: 'cancelled',
  authorization_popup_blocked: 'popup_blocked',
  passkey_prf_unavailable: 'prf_unavailable',
  passkey_rotate_unavailable: 'sandbox_unavailable',
  context_expired: 'expired',
  authorization_window_timeout: 'expired',
  sandbox_request_timeout: 'expired',
  context_signature_invalid: 'root_mismatch',
  rotation_user_handle_reused: 'root_mismatch',
  rotation_fresh_sandbox_required: 'state_changed',
  rotation_session_invalid: 'state_changed',
};

function classifySandboxError(error: unknown): {
  reason: PasskeyChangeFailureReason;
  code?: string;
  message?: string;
} {
  if (isVaultPasskeyFallback(error)) {
    return { reason: 'browser_fallback', code: errorCode(error), message: errorText(error) };
  }
  const code = errorCode(error);
  return {
    reason: (code && SANDBOX_REASONS[code]) || 'failed',
    ...(code ? { code } : {}),
    ...(errorText(error) ? { message: errorText(error) } : {}),
  };
}

function classifyServerFailure(
  code: string | undefined,
  message: string | undefined,
): { reason: PasskeyChangeFailureReason; code?: string; message?: string } {
  return {
    reason: (code && SERVER_REASONS[code]) || 'failed',
    ...(code ? { code } : {}),
    ...(message && message.trim() ? { message: message.trim() } : {}),
  };
}

const REFRESH_CODES = new Set([
  'not_owner',
  'vault_secret_access_denied',
  'no_protected_items',
  'conversion_in_flight',
  'sandbox_unsupported',
  'factor_unavailable',
  'legacy_registration_missing',
  'state_changed',
  'passkey_change_in_flight',
]);

export function shouldRefreshPasskeyAfterChangeError(code: unknown): boolean {
  return typeof code === 'string' && REFRESH_CODES.has(code);
}

/**
 * Step 1 of 1-for-1 Passkey Change:
 * preopens the top-level sandbox window synchronously before any await, runs Tap 1
 * (`authorizePasskeyRotate`) and Tap 2 (`createReplacementPasskey`) inside Sandbox #1,
 * stages the candidate root on the server, and IMMEDIATELY destroys Sandbox #1.
 */
export async function runPasskeyChangeStep1(deps: PasskeyChangeDeps): Promise<PasskeyChangeStep1Outcome> {
  const getSandbox = deps.getSandbox ?? getVaultSandboxClient;
  const resetSandbox = deps.resetSandbox ?? resetVaultSandboxClient;
  const openAuthWindow = deps.openAuthWindow ?? openVaultAuthorizationWindow;

  // Synchronous preopen before ANY await so user activation is preserved for Tap 1.
  let authWindow: VaultAuthorizationWindow | null;
  try {
    authWindow = openAuthWindow('passkey_change');
  } catch (error) {
    const info = classifySandboxError(error);
    return { ok: false, stage: 'before-create', ...info };
  }
  if (!authWindow) {
    return { ok: false, stage: 'before-create', reason: 'popup_blocked', code: 'authorization_popup_blocked' };
  }

  let sandbox1: PasskeyChangeSandbox | null = null;
  let rotationId: string | undefined;
  let stagedOk = false;

  try {
    const begin = await deps.api.beginVaultPasskeyChange().catch((error) => ({
      ok: false as const,
      rotation_id: undefined,
      context: undefined,
      wrap_meta: undefined,
      code: errorCode(error),
      message: errorText(error),
    }));
    if (!begin?.ok || !begin.rotation_id || !begin.context || !begin.wrap_meta) {
      return { ok: false, stage: 'before-create', ...classifyServerFailure(begin?.code, begin?.message) };
    }
    rotationId = begin.rotation_id;
    const oldWrapMeta = begin.wrap_meta;

    let tap1: PasskeyRotateAuthorizeResult;
    try {
      sandbox1 = await getSandbox();
      tap1 = await sandbox1.authorizePasskeyRotate(
        { context: begin.context, wrapMeta: oldWrapMeta },
        authWindow.id,
      );
    } catch (error) {
      return { ok: false, stage: 'before-create', ...classifySandboxError(error) };
    }

    const authz = await deps.api
      .authorizeVaultPasskeyChange({
        rotation_id: rotationId,
        challenge_id: tap1.challengeId,
        assertion: tap1.assertion,
      })
      .catch((error) => ({
        ok: false as const,
        rotation_id: undefined,
        server_nonce: undefined,
        vault_user_handle: undefined,
        authz_registration_options: undefined,
        code: errorCode(error),
        message: errorText(error),
      }));
    if (
      !authz?.ok
      || !authz.server_nonce
      || !authz.vault_user_handle
      || !isRecord(authz.authz_registration_options)
    ) {
      return { ok: false, stage: 'before-create', ...classifyServerFailure(authz?.code, authz?.message) };
    }

    let tap2: PasskeyRotateCreateResult;
    try {
      // Option A: preserve authz_registration_options verbatim and NEVER pass rootMetadata.
      tap2 = await sandbox1.createReplacementPasskey({
        rotationId,
        serverNonce: authz.server_nonce,
        vaultUserHandle: authz.vault_user_handle,
        authzRegistrationOptions: authz.authz_registration_options as Record<string, unknown>,
      });
    } catch (error) {
      return { ok: false, stage: 'before-create', ...classifySandboxError(error) };
    }

    const staged = await deps.api
      .stageVaultPasskeyChange({
        rotation_id: rotationId,
        new_wrap_meta: tap2.newWrapMeta,
        registration: tap2.registration,
        tag1: tap2.tag1,
      })
      .catch((error) => ({
        ok: false as const,
        rotation_id: undefined,
        verify_context: undefined,
        staged_new_wrap_meta: undefined,
        sample_record: undefined,
        code: errorCode(error),
        message: errorText(error),
      }));
    if (
      !staged?.ok
      || !staged.verify_context
      || typeof staged.staged_new_wrap_meta !== 'string'
      || !staged.staged_new_wrap_meta
      || !staged.sample_record
    ) {
      return { ok: false, stage: 'after-create', ...classifyServerFailure(staged?.code, staged?.message) };
    }

    stagedOk = true;
    // Hard isolation: destroy Sandbox Instance #1 immediately once /stage succeeds.
    resetSandbox();

    return {
      ok: true,
      staged: {
        rotationId: staged.rotation_id || rotationId,
        verifyContext: staged.verify_context,
        stagedNewWrapMeta: staged.staged_new_wrap_meta,
        sampleRecord: staged.sample_record,
        oldWrapMeta,
      },
    };
  } finally {
    authWindow.close();
    if (!stagedOk) {
      if (sandbox1) {
        void sandbox1.cancelPasskeyRotate().catch(() => {});
      }
      if (rotationId) {
        void deps.api.cancelVaultPasskeyChange({ rotation_id: rotationId }).catch(() => {});
      }
    }
  }
}

/**
 * Fenced three-outcome reconciliation after an uncertain or `state_changed` `/commit`:
 *
 * 1. Call `POST /api/vault/passkey/change/cancel` with `{ rotation_id }` FIRST so the server
 *    acquires `_reserve_vault_setup(conn)` and strictly serializes against any in-flight `/commit`.
 * 2. Only if `/cancel` succeeds, read uncached `GET /api/vault/vmk` (`{ cache: false }`) and
 *    best-effort `GET /api/vault/settings`:
 *    - active root matches `stagedNewWrapMeta` -> `'changed'`
 *    - active root matches `oldWrapMeta`       -> `'unchanged'` (conclusively fenced)
 *    - anything else (or any read/cancel failure) -> `'uncertain'` (never advise deleting either key)
 */
export async function reconcilePasskeyChangeCommit(params: {
  api: Pick<PasskeyChangeApi, 'cancelVaultPasskeyChange' | 'getVaultVmk' | 'getVaultSettings'>;
  rotationId: string;
  oldWrapMeta: string;
  stagedNewWrapMeta: string;
}): Promise<PasskeyChangeReconcileOutcome> {
  let cancelledRes: Awaited<ReturnType<PasskeyChangeApi['cancelVaultPasskeyChange']>>;
  try {
    cancelledRes = await params.api.cancelVaultPasskeyChange({ rotation_id: params.rotationId });
  } catch {
    return { ok: false, outcome: 'uncertain' };
  }
  if (!cancelledRes?.ok) {
    return { ok: false, outcome: 'uncertain' };
  }

  const [vmk, settings] = await Promise.all([
    Promise.resolve()
      .then(() => params.api.getVaultVmk({ cache: false }))
      .catch(() => null),
    Promise.resolve()
      .then(() => params.api.getVaultSettings())
      .catch(() => null),
  ]);
  const livePasskey = settings?.ok ? settings.passkey : cancelledRes.passkey;

  if (!vmk?.ok || !vmk.exists || typeof vmk.wrap_meta !== 'string' || !vmk.wrap_meta) {
    return { ok: false, outcome: 'uncertain' };
  }
  if (samePasskeyRootWrapMeta(vmk.wrap_meta, params.stagedNewWrapMeta)) {
    return {
      ok: true,
      outcome: 'changed',
      wrapMeta: vmk.wrap_meta,
      passkey: livePasskey,
    };
  }
  if (samePasskeyRootWrapMeta(vmk.wrap_meta, params.oldWrapMeta)) {
    return {
      ok: false,
      outcome: 'unchanged',
      passkey: livePasskey,
    };
  }
  return { ok: false, outcome: 'uncertain' };
}

/**
 * Step 2 of 1-for-1 Passkey Change:
 * preopens a fresh top-level sandbox window synchronously before any await, mounts a brand-new
 * Sandbox #2 to verify the replacement passkey against the server-persisted staged root and
 * sample record (Tap 3), submits /commit, and reconciles uncertain/lost or `state_changed` commit
 * responses via fenced `/cancel` + uncached `GET /api/vault/vmk`.
 */
export async function runPasskeyChangeStep2(
  deps: PasskeyChangeDeps,
  staged: StagedPasskeyChange,
  callbacks: { onConfirming?: () => void } = {},
): Promise<PasskeyChangeStep2Outcome> {
  const getSandbox = deps.getSandbox ?? getVaultSandboxClient;
  const openAuthWindow = deps.openAuthWindow ?? openVaultAuthorizationWindow;

  // Synchronous preopen before ANY await so user activation is preserved for Tap 3.
  let authWindow: VaultAuthorizationWindow | null;
  try {
    authWindow = openAuthWindow('passkey_change');
  } catch (error) {
    return { ok: false, ...classifySandboxError(error) };
  }
  if (!authWindow) {
    return { ok: false, reason: 'popup_blocked', code: 'authorization_popup_blocked' };
  }

  let tap3: PasskeyRotateVerifyResult;
  try {
    const sandbox2 = await getSandbox();
    tap3 = await sandbox2.verifyReplacementPasskey(
      {
        context: staged.verifyContext,
        stagedNewWrapMeta: staged.stagedNewWrapMeta,
        sampleRecord: staged.sampleRecord,
      },
      authWindow.id,
    );
  } catch (error) {
    return { ok: false, ...classifySandboxError(error) };
  } finally {
    authWindow.close();
  }

  const isDefiniteCommitRefusal = (code: string | undefined): code is string =>
    Boolean(code && code !== 'state_changed' && SERVER_REASONS[code]);

  try {
    const committed = await deps.api.commitVaultPasskeyChange({
      rotation_id: staged.rotationId,
      challenge_id: tap3.challengeId,
      assertion: tap3.assertion,
      tag2: tap3.tag2,
    });
    if (committed?.ok) {
      return {
        ok: true,
        changed: true,
        wrapMeta: committed.wrap_meta || staged.stagedNewWrapMeta,
        passkey: committed.passkey,
      };
    }
    if (isDefiniteCommitRefusal(committed?.code)) {
      return { ok: false, ...classifyServerFailure(committed.code, committed.message) };
    }
    // `state_changed` (e.g. duplicate commit after cutover), an unrecognized intermediate error
    // code, or an ambiguous non-JSON response: fall through to fenced reconciliation below.
  } catch (error) {
    const code = errorCode(error);
    if (isDefiniteCommitRefusal(code)) {
      return { ok: false, ...classifyServerFailure(code, errorText(error)) };
    }
    // Network / transport / timeout error, `state_changed`, or unrecognized code thrown after
    // /commit was sent: fall through to fenced reconciliation below.
  }

  callbacks.onConfirming?.();
  const reconciled = await reconcilePasskeyChangeCommit({
    api: deps.api,
    rotationId: staged.rotationId,
    oldWrapMeta: staged.oldWrapMeta,
    stagedNewWrapMeta: staged.stagedNewWrapMeta,
  });
  if (reconciled.ok) {
    return {
      ok: true,
      changed: true,
      wrapMeta: reconciled.wrapMeta,
      passkey: reconciled.passkey,
    };
  }
  if (reconciled.outcome === 'unchanged') {
    return {
      ok: false,
      reason: 'commit_uncertain_unchanged',
      code: 'commit_uncertain_unchanged',
      passkey: reconciled.passkey,
    };
  }
  return {
    ok: false,
    reason: 'commit_uncertain',
    code: 'commit_uncertain',
  };
}

export function passkeyChangeBlockedMessage(
  t: TFunction,
  reason: VaultPasskeyChangeBlockedReason | null | undefined,
): string {
  switch (reason) {
    case 'conversion_in_flight':
      return t('vaults.settings.passkey.changeBlocked.conversionInFlight');
    case 'sandbox_unsupported':
      return t('vaults.settings.passkey.changeBlocked.sandboxUnsupported');
    case 'legacy_registration_missing':
      return t('vaults.settings.passkey.changeBlocked.legacyRegistrationMissing');
    case 'not_owner':
      return t('vaults.settings.passkey.noteMember');
    case 'no_protected_items':
    case 'factor_unavailable':
    default:
      return t('vaults.settings.passkey.changeBlocked.factorUnavailable');
  }
}

export function passkeyChangeFailureMessage(
  t: TFunction,
  outcome: { reason: PasskeyChangeFailureReason; code?: string; message?: string },
): string {
  switch (outcome.reason) {
    case 'popup_blocked':
      return t('vaults.settings.passkey.changeDialog.errors.popupBlocked');
    case 'prf_unavailable':
      return t('vaults.settings.passkey.changeDialog.errors.prfUnavailable');
    case 'sandbox_unavailable':
      return t('vaults.settings.passkey.changeBlocked.sandboxUnsupported');
    case 'conversion_in_flight':
      return t('vaults.settings.passkey.changeBlocked.conversionInFlight');
    case 'legacy_registration_missing':
      return t('vaults.settings.passkey.changeBlocked.legacyRegistrationMissing');
    case 'owner_only':
      return t('vaults.settings.passkey.noteMember');
    case 'expired':
      return t('vaults.settings.passkey.changeDialog.errors.expired');
    case 'authz_invalid':
      return t('vaults.settings.passkey.changeDialog.errors.authzInvalid');
    case 'state_changed':
    case 'passkey_change_in_flight':
      return t('vaults.settings.passkey.changeDialog.errors.stateChanged');
    case 'root_mismatch':
    case 'proof_mismatch':
      return t('vaults.settings.passkey.changeDialog.errors.proofMismatch');
    case 'factor_unavailable':
    case 'no_protected_items':
      return t('vaults.settings.passkey.changeBlocked.factorUnavailable');
    case 'invalid_request':
      return t('vaults.settings.passkey.changeDialog.errors.failed');
    case 'cancelled':
    case 'commit_uncertain_unchanged':
      return t('vaults.settings.passkey.noteInterrupted');
    case 'commit_uncertain':
      return t('vaults.settings.passkey.changeDialog.confirmingUncertain');
    default: {
      const fallback = t('vaults.settings.passkey.changeDialog.errors.failed');
      if (outcome.code) {
        return vaultErrorMessage(t, { code: outcome.code, message: fallback }, fallback);
      }
      return fallback;
    }
  }
}
