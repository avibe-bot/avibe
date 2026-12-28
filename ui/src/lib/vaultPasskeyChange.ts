// Client-side orchestrator for Protected Vault Passkey management:
// - 1-for-1 Passkey replacement (legacy `{}` wire and explicit `{ mode: "replace", target_factor_id? }`)
// - Adding a second independent passkey (`{ mode: "add" }`)
// - Halfway 2 -> 1 revocation (`POST /api/vault/passkey/change/revoke`, VMK-renewing, zero extra tap)
//
// Plaintext VMK and PRF outputs NEVER enter the Avibe page:
//
// Authorize + Create/Stage (Sandbox Instance #1):
//   1. Preopen top-level sandbox window synchronously from the user's click.
//   2. POST /api/vault/passkey/change/begin -> signed authorize context + old wrap_meta.
//   3. Sandbox #1 authorizePasskeyRotate (Tap 1: verify authorizing passkey + unwrap VMK in sandbox).
//   4. POST /api/vault/passkey/change/authorize -> server_nonce + new user handle + registration options (+ records for replace).
//   5a. Create path: Sandbox #1 createReplacementPasskey (Tap 2: create passkey, wrap VMK / rewrap DEKs, compute tag1).
//       POST /api/vault/passkey/change/stage -> verify_context + staged_new_wrap_meta + sample_record (nullable when 0 items).
//       IMMEDIATELY destroy Sandbox Instance #1 via resetVaultSandboxClient().
//   5b. Halfway revoke path (2 -> 1): Sandbox #1 revokePasskeyRotate (fresh VMK_new, survivor-only copy, rewrap DEKs,
//       rollback_clear_commitment + optional rollback_root_meta).
//       POST /api/vault/passkey/change/revoke -> atomic cutover + survivor-only rollback slot.
//       IMMEDIATELY destroy Sandbox Instance #1.
//
// Verify + Commit (Brand-new Sandbox Instance #2):
//   1. Preopen fresh top-level sandbox window synchronously from the user's click.
//   2. Mount fresh Sandbox #2 and call verifyReplacementPasskey (Tap 3: fresh PRF unwrap,
//      open sample_record DEK when present without touching plaintext, compute tag2).
//   3. POST /api/vault/passkey/change/commit -> atomic cutover of all Protected rows + factor.
//   4. If the /commit response is lost (network/timeout), enter Confirming and reconcile against
//      fenced /cancel + uncached GET /api/vault/vmk + GET /api/vault/settings.
import type { TFunction } from 'i18next';

import type {
  ApiContextType,
  VaultPasskeyAddBlockedReason,
  VaultPasskeyChangeBeginPayload,
  VaultPasskeyChangeBlockedReason,
  VaultPasskeyProviderId,
  VaultPasskeyStatus,
} from '@/context/ApiContext';
import { isVaultPasskeyFallback } from './vaultBrowserHandoff';
import { vaultErrorMessage } from './vaultErrors';
import {
  isPasskeyRotateRevokeChosenResult,
  isPasskeyRotateRevokeResult,
  samePasskeyRootWrapMeta,
  type PasskeyRotateAuthorizeContext,
  type PasskeyRotateAuthorizeResult,
  type PasskeyRotateCreateOrRevokeResult,
  type PasskeyRotateExpiredFlow,
  type PasskeyRotateExpiredOutcome,
  type PasskeyRotateMode,
  type PasskeyRotateRecordInput,
  type PasskeyRotateRevokeResult,
  type PasskeyRotateRevokeSampleRecord,
  type PasskeyRotateSampleRecord,
  type PasskeyRotateUiContext,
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
  mode?: PasskeyRotateMode;
  targetFactorId?: string;
  verifyContext: PasskeyRotateVerifyContext;
  stagedNewWrapMeta: string;
  sampleRecord: PasskeyRotateSampleRecord | null;
  oldWrapMeta: string;
  newProviderId?: string | null;
};

export type AuthorizedPasskeyChangeSession = {
  rotationId: string;
  mode: PasskeyRotateMode;
  targetFactorId?: string;
  authorizingFactorId?: string;
  existingProviderId?: VaultPasskeyProviderId | null;
  oldWrapMeta: string;
  serverNonce: string;
  vaultUserHandle: string;
  authzRegistrationOptions: Record<string, unknown>;
  records?: PasskeyRotateRecordInput[];
  sandbox: PasskeyChangeSandbox;
  authWindow: VaultAuthorizationWindow;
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
  | 'max_keys'
  | 'revoke_rollback_pending'
  | 'same_store_apple'
  | 'same_store'
  | 'same_store_blocked'
  | 'legacy_apple_unconfirmed'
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

export type PasskeyChangeAuthorizeOutcome =
  | { ok: true; session: AuthorizedPasskeyChangeSession }
  | {
      ok: false;
      stage: 'before-create';
      reason: PasskeyChangeFailureReason;
      code?: string;
      message?: string;
    };

export type PendingPasskeyReconcile = {
  kind: 'commit' | 'revoke';
  rotationId: string;
  oldWrapMeta: string;
  stagedNewWrapMeta: string;
  mode?: PasskeyRotateMode;
};

export type PasskeyChangeStep1Outcome =
  | { ok: true; staged: StagedPasskeyChange }
  | { ok: true; revoked: true; wrapMeta: string; passkey?: VaultPasskeyStatus }
  | {
      ok: false;
      stage: 'before-create' | 'after-create';
      reason: PasskeyChangeFailureReason;
      code?: string;
      message?: string;
      passkey?: VaultPasskeyStatus;
      reconcile?: PendingPasskeyReconcile;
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

export type PasskeyChangeRevokeOutcome =
  | {
      ok: true;
      revoked: true;
      wrapMeta: string;
      passkey?: VaultPasskeyStatus;
    }
  | {
      ok: false;
      reason: PasskeyChangeFailureReason;
      code?: string;
      message?: string;
      passkey?: VaultPasskeyStatus;
      reconcile?: PendingPasskeyReconcile;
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
> & Partial<Pick<ApiContextType, 'revokeVaultPasskeyChange'>>;

export type PasskeyChangeSandbox = {
  authorizePasskeyRotate: (
    payload: {
      context: PasskeyRotateAuthorizeContext;
      wrapMeta: string;
      existingProviderId?: string | null;
      uiContext?: PasskeyRotateUiContext;
    },
    authorizationWindow?: string,
  ) => Promise<PasskeyRotateAuthorizeResult>;
  createReplacementPasskey: (
    payload: {
      rotationId: string;
      serverNonce: string;
      vaultUserHandle: string;
      authzRegistrationOptions: Record<string, unknown>;
      records?: PasskeyRotateRecordInput[];
      existingProviderId?: string | null;
      uiContext?: PasskeyRotateUiContext;
    },
    authorizationWindow?: string,
  ) => Promise<PasskeyRotateCreateOrRevokeResult>;
  verifyReplacementPasskey: (
    payload: {
      context: PasskeyRotateVerifyContext;
      stagedNewWrapMeta: string;
      sampleRecord: PasskeyRotateSampleRecord | null;
      uiContext?: PasskeyRotateUiContext;
    },
    authorizationWindow?: string,
  ) => Promise<PasskeyRotateVerifyResult>;
  revokePasskeyRotate?: (payload: {
    rotationId: string;
    records: PasskeyRotateRecordInput[];
    sampleRecord?: PasskeyRotateRevokeSampleRecord | null;
    vaultUserHandle?: string;
  }) => Promise<PasskeyRotateRevokeResult>;
  resolvePasskeyRotateExpired?: (payload: {
    outcome: PasskeyRotateExpiredOutcome;
    flow: PasskeyRotateExpiredFlow;
  }) => Promise<void>;
  cancelPasskeyRotate: () => Promise<void>;
};

export type PasskeyChangeDeps = {
  api: PasskeyChangeApi;
  getSandbox?: () => Promise<PasskeyChangeSandbox>;
  resetSandbox?: () => void;
  openAuthWindow?: (flow?: VaultPasskeyDiagnosticFlow) => VaultAuthorizationWindow | null;
};

export type PasskeyChangeStep1Options = {
  mode?: PasskeyRotateMode;
  targetFactorId?: string;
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
  max_keys: 'max_keys',
  revoke_rollback_pending: 'revoke_rollback_pending',
  passkey_same_store_apple: 'same_store_apple',
  passkey_same_store: 'same_store',
  passkey_same_store_blocked: 'same_store_blocked',
  passkey_legacy_apple_unconfirmed: 'legacy_apple_unconfirmed',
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
  passkey_same_store_apple: 'same_store_apple',
  passkey_same_store: 'same_store',
  passkey_same_store_blocked: 'same_store_blocked',
  passkey_legacy_apple_unconfirmed: 'legacy_apple_unconfirmed',
  passkey_rotate_expired: 'expired',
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
  'max_keys',
  'revoke_rollback_pending',
  'state_changed',
  'passkey_change_in_flight',
]);

export function shouldRefreshPasskeyAfterChangeError(code: unknown): boolean {
  return typeof code === 'string' && REFRESH_CODES.has(code);
}

const EXPIRED_CANCEL_TIMEOUT_MS = 5_000;

function extractMadePasskeyFlag(error: unknown): boolean {
  if (!isRecord(error)) return false;
  if (typeof error.madePasskey === 'boolean') return error.madePasskey;
  if (isRecord(error.diagnostics) && typeof error.diagnostics.made_passkey === 'boolean') {
    return error.diagnostics.made_passkey;
  }
  return false;
}

/**
 * Host-side reconciliation when the sandbox reports `passkey_rotate_expired`:
 * sandbox defaults to `time-over-unknown` and NEVER claims unchanged on its own.
 * Avibe calls `/api/vault/passkey/change/cancel` (with a bounded timeout) and ONLY notifies the
 * sandbox with `unchanged` / `unchanged-made` when the backend confirms unchanged; on ANY failure,
 * timeout, or uncertain/committed result, Avibe sends `unknown` (never `unchanged`).
 */
export async function resolvePasskeyRotateExpiry(params: {
  api: Pick<PasskeyChangeApi, 'cancelVaultPasskeyChange' | 'getVaultVmk' | 'getVaultSettings'>;
  sandbox: Pick<PasskeyChangeSandbox, 'resolvePasskeyRotateExpired'> | null;
  rotationId: string;
  flow: PasskeyRotateExpiredFlow;
  madePasskey: boolean;
  staged?: Pick<StagedPasskeyChange, 'oldWrapMeta' | 'stagedNewWrapMeta'>;
  timeoutMs?: number;
}): Promise<PasskeyRotateExpiredOutcome> {
  const timeoutMs = params.timeoutMs ?? EXPIRED_CANCEL_TIMEOUT_MS;
  let timer: ReturnType<typeof setTimeout> | undefined;
  const raceWithTimeout = <T>(work: Promise<T>): Promise<T | null> =>
    Promise.race([
      work.catch(() => null),
      new Promise<null>((resolve) => {
        timer = setTimeout(() => resolve(null), timeoutMs);
      }),
    ]).finally(() => {
      if (timer !== undefined) clearTimeout(timer);
    });

  let outcome: PasskeyRotateExpiredOutcome = 'unknown';
  if (params.staged) {
    const reconciled = await raceWithTimeout(
      reconcilePasskeyChangeCommit({
        api: params.api,
        rotationId: params.rotationId,
        oldWrapMeta: params.staged.oldWrapMeta,
        stagedNewWrapMeta: params.staged.stagedNewWrapMeta,
      }),
    );
    if (reconciled && !reconciled.ok && reconciled.outcome === 'unchanged') {
      outcome = params.madePasskey ? 'unchanged-made' : 'unchanged';
    }
  } else {
    const cancelled = await raceWithTimeout(
      Promise.resolve().then(() => params.api.cancelVaultPasskeyChange({ rotation_id: params.rotationId })),
    );
    if (cancelled?.ok) {
      outcome = params.madePasskey ? 'unchanged-made' : 'unchanged';
    }
  }

  if (params.sandbox?.resolvePasskeyRotateExpired) {
    // Exact 2-key payload required by vault-sandbox#72 (`outcome` and `flow`).
    await params.sandbox
      .resolvePasskeyRotateExpired({
        outcome,
        flow: params.flow,
      })
      .catch(() => {});
  }
  return outcome;
}

function buildBeginPayload(options?: PasskeyChangeStep1Options): VaultPasskeyChangeBeginPayload | undefined {
  if (!options?.mode) return undefined;
  if (options.mode === 'add') return { mode: 'add' };
  return options.targetFactorId
    ? { mode: 'replace', target_factor_id: options.targetFactorId }
    : { mode: 'replace' };
}

/**
 * Authorize phase for explicit Two-Passkeys flows (`mode: "add" | "replace"`):
 * runs Tap 1 (`begin` -> `authorizePasskeyRotate` -> `/authorize`) and keeps Sandbox #1 + the
 * top-level authorization window alive so Step 2 can either create a new passkey OR invoke
 * halfway `revokePasskeyRotate` (2 -> 1, zero extra tap).
 */
export async function runPasskeyChangeAuthorize(
  deps: PasskeyChangeDeps,
  options: { mode: PasskeyRotateMode; targetFactorId?: string },
): Promise<PasskeyChangeAuthorizeOutcome> {
  const getSandbox = deps.getSandbox ?? getVaultSandboxClient;
  const openAuthWindow = deps.openAuthWindow ?? openVaultAuthorizationWindow;

  let authWindow: VaultAuthorizationWindow | null;
  try {
    authWindow = openAuthWindow('passkey_change');
  } catch (error) {
    return { ok: false, stage: 'before-create', ...classifySandboxError(error) };
  }
  if (!authWindow) {
    return { ok: false, stage: 'before-create', reason: 'popup_blocked', code: 'authorization_popup_blocked' };
  }

  let sandbox: PasskeyChangeSandbox | null = null;
  let rotationId: string | undefined;
  let authorizedOk = false;

  try {
    const beginPayload = buildBeginPayload(options);
    const begin = await deps.api.beginVaultPasskeyChange(beginPayload).catch((error) => ({
      ok: false as const,
      rotation_id: undefined,
      mode: undefined,
      target_factor_id: undefined,
      authorizing_factor_id: undefined,
      existing_provider_id: undefined,
      surviving_provider_id: undefined,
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
    const existingProviderId =
      options.mode === 'add'
        ? (begin.existing_provider_id ?? null)
        : (begin.surviving_provider_id ?? null);

    let tap1: PasskeyRotateAuthorizeResult;
    try {
      sandbox = await getSandbox();
      tap1 = await sandbox.authorizePasskeyRotate(
        {
          context: begin.context,
          wrapMeta: oldWrapMeta,
          ...(existingProviderId !== undefined ? { existingProviderId } : {}),
        },
        authWindow.id,
      );
    } catch (error) {
      if (errorCode(error) === 'passkey_rotate_expired') {
        await resolvePasskeyRotateExpiry({
          api: deps.api,
          sandbox,
          rotationId,
          flow: options.mode,
          madePasskey: extractMadePasskeyFlag(error),
        });
      }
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
        records: undefined,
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

    authorizedOk = true;
    return {
      ok: true,
      session: {
        rotationId,
        mode: options.mode,
        targetFactorId: begin.target_factor_id ?? options.targetFactorId,
        authorizingFactorId: begin.authorizing_factor_id,
        existingProviderId,
        oldWrapMeta,
        serverNonce: authz.server_nonce,
        vaultUserHandle: authz.vault_user_handle,
        authzRegistrationOptions: authz.authz_registration_options as Record<string, unknown>,
        records: authz.records,
        sandbox,
        authWindow,
      },
    };
  } finally {
    if (!authorizedOk) {
      authWindow.close();
      if (sandbox) {
        void sandbox.cancelPasskeyRotate().catch(() => {});
      }
      if (rotationId) {
        void deps.api.cancelVaultPasskeyChange({ rotation_id: rotationId }).catch(() => {});
      }
    }
  }
}

/** Abort an authorized session that the user cancelled before create/revoke. */
export async function abortAuthorizedPasskeySession(
  deps: Pick<PasskeyChangeDeps, 'api'>,
  session: AuthorizedPasskeyChangeSession,
): Promise<void> {
  session.authWindow.close();
  await Promise.allSettled([
    session.sandbox.cancelPasskeyRotate(),
    deps.api.cancelVaultPasskeyChange({ rotation_id: session.rotationId }),
  ]);
}

async function submitAndReconcileRevoke(params: {
  api: PasskeyChangeApi;
  resetSandbox: () => void;
  rotationId: string;
  oldWrapMeta: string;
  payload: PasskeyRotateRevokeResult;
}): Promise<PasskeyChangeRevokeOutcome> {
  if (!params.api.revokeVaultPasskeyChange) {
    return { ok: false, reason: 'sandbox_unavailable', code: 'passkey_rotate_unavailable' };
  }
  const isDefiniteRevokeRefusal = (code: string | undefined): code is string =>
    Boolean(code && code !== 'state_changed' && SERVER_REASONS[code]);

  try {
    const res = await params.api.revokeVaultPasskeyChange(params.payload);
    if (res?.ok) {
      params.resetSandbox();
      return {
        ok: true,
        revoked: true,
        wrapMeta: res.wrap_meta || params.payload.new_wrap_meta,
        passkey: res.passkey,
      };
    }
    if (isDefiniteRevokeRefusal(res?.code)) {
      return { ok: false, ...classifyServerFailure(res.code, res.message) };
    }
  } catch (error) {
    const code = errorCode(error);
    if (isDefiniteRevokeRefusal(code)) {
      return { ok: false, ...classifyServerFailure(code, errorText(error)) };
    }
  }

  // Ambiguous / lost / `state_changed` revoke response: reconcile with fenced `/cancel` +
  // uncached `GET /api/vault/vmk` so a committed revocation always adopts and broadcasts the new root.
  const reconciled = await reconcilePasskeyChangeCommit({
    api: params.api,
    rotationId: params.rotationId,
    oldWrapMeta: params.oldWrapMeta,
    stagedNewWrapMeta: params.payload.new_wrap_meta,
  });
  if (reconciled.ok) {
    params.resetSandbox();
    return {
      ok: true,
      revoked: true,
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
    reconcile: {
      kind: 'revoke',
      rotationId: params.rotationId,
      oldWrapMeta: params.oldWrapMeta,
      stagedNewWrapMeta: params.payload.new_wrap_meta,
    },
  };
}

/**
 * Create + Stage on an already-authorized session (Tap 2 -> `/stage` -> destroy Sandbox #1).
 * Step-2 retries, legacy-Apple confirmation (`confirmLegacyNotApple: true`), and sandbox-initiated
 * halfway revoke all happen inside the top-level sandbox window; this helper forwards the verified
 * sandbox result to `/stage` or `/revoke`.
 */
export async function runPasskeyChangeCreateAndStage(
  deps: PasskeyChangeDeps,
  session: AuthorizedPasskeyChangeSession,
): Promise<PasskeyChangeStep1Outcome> {
  const resetSandbox = deps.resetSandbox ?? resetVaultSandboxClient;
  let completedOk = false;
  let skipFinallyCancel = false;

  try {
    let tap2: PasskeyRotateCreateOrRevokeResult;
    try {
      tap2 = await session.sandbox.createReplacementPasskey({
        rotationId: session.rotationId,
        serverNonce: session.serverNonce,
        vaultUserHandle: session.vaultUserHandle,
        authzRegistrationOptions: session.authzRegistrationOptions,
        ...(session.records !== undefined ? { records: session.records } : {}),
        ...(session.existingProviderId !== undefined ? { existingProviderId: session.existingProviderId } : {}),
      });
    } catch (error) {
      if (errorCode(error) === 'passkey_rotate_expired') {
        await resolvePasskeyRotateExpiry({
          api: deps.api,
          sandbox: session.sandbox,
          rotationId: session.rotationId,
          flow: session.mode,
          madePasskey: extractMadePasskeyFlag(error),
        });
      }
      return { ok: false, stage: 'before-create', ...classifySandboxError(error) };
    }

    if (isPasskeyRotateRevokeChosenResult(tap2)) {
      if (!session.sandbox.revokePasskeyRotate) {
        return { ok: false, stage: 'before-create', reason: 'sandbox_unavailable', code: 'passkey_rotate_unavailable' };
      }
      let revokePayload: PasskeyRotateRevokeResult;
      try {
        revokePayload = await session.sandbox.revokePasskeyRotate({
          rotationId: session.rotationId,
          records: session.records ?? [],
          vaultUserHandle: session.vaultUserHandle,
        });
      } catch (error) {
        return { ok: false, stage: 'before-create', ...classifySandboxError(error) };
      }
      const outcome = await submitAndReconcileRevoke({
        api: deps.api,
        resetSandbox,
        rotationId: session.rotationId,
        oldWrapMeta: session.oldWrapMeta,
        payload: revokePayload,
      });
      if (outcome.ok) {
        completedOk = true;
        return outcome;
      }
      if (outcome.reason === 'commit_uncertain' || outcome.reason === 'commit_uncertain_unchanged') {
        skipFinallyCancel = true;
      }
      return { ...outcome, stage: 'before-create' };
    }

    if (isPasskeyRotateRevokeResult(tap2)) {
      const { kind: _kind, ...revokePayload } = tap2;
      const outcome = await submitAndReconcileRevoke({
        api: deps.api,
        resetSandbox,
        rotationId: session.rotationId,
        oldWrapMeta: session.oldWrapMeta,
        payload: revokePayload,
      });
      if (outcome.ok) {
        completedOk = true;
        return outcome;
      }
      if (outcome.reason === 'commit_uncertain' || outcome.reason === 'commit_uncertain_unchanged') {
        skipFinallyCancel = true;
      }
      return { ...outcome, stage: 'before-create' };
    }

    const staged = await deps.api
      .stageVaultPasskeyChange({
        rotation_id: session.rotationId,
        new_wrap_meta: tap2.newWrapMeta,
        registration: tap2.registration,
        tag1: tap2.tag1,
        ...(tap2.rewrappedRecords !== undefined ? { rewrapped_records: tap2.rewrappedRecords } : {}),
        ...(tap2.confirmLegacyNotApple === true ? { confirm_legacy_not_apple: true } : {}),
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
      || staged.sample_record === undefined
    ) {
      return { ok: false, stage: 'after-create', ...classifyServerFailure(staged?.code, staged?.message) };
    }

    completedOk = true;
    resetSandbox();

    return {
      ok: true,
      staged: {
        rotationId: staged.rotation_id || session.rotationId,
        mode: session.mode,
        targetFactorId: session.targetFactorId,
        verifyContext: staged.verify_context,
        stagedNewWrapMeta: staged.staged_new_wrap_meta,
        sampleRecord: staged.sample_record,
        oldWrapMeta: session.oldWrapMeta,
        newProviderId: tap2.providerId ?? null,
      },
    };
  } finally {
    session.authWindow.close();
    if (!completedOk) {
      void session.sandbox.cancelPasskeyRotate().catch(() => {});
      if (!skipFinallyCancel) {
        void deps.api.cancelVaultPasskeyChange({ rotation_id: session.rotationId }).catch(() => {});
      }
    }
  }
}

/**
 * Halfway 2 -> 1 revocation (`手边没有新的，先让旧的作废`, zero extra WebAuthn tap):
 * invokes sandbox `revokePasskeyRotate`, forwards exact snake_case payload (`rewrapped_records`,
 * `rewrapped_digest`, `rollback_clear_commitment`, optional `rollback_root_meta`) to
 * `POST /api/vault/passkey/change/revoke`, reconciles ambiguous/lost responses against active root,
 * and immediately destroys Sandbox #1 once committed.
 */
export async function runPasskeyChangeRevoke(
  deps: PasskeyChangeDeps,
  session: AuthorizedPasskeyChangeSession,
): Promise<PasskeyChangeRevokeOutcome> {
  const resetSandbox = deps.resetSandbox ?? resetVaultSandboxClient;
  let revokedOk = false;
  let skipFinallyCancel = false;

  try {
    if (!session.sandbox.revokePasskeyRotate || !deps.api.revokeVaultPasskeyChange) {
      return { ok: false, reason: 'sandbox_unavailable', code: 'passkey_rotate_unavailable' };
    }
    let payload: PasskeyRotateRevokeResult;
    try {
      payload = await session.sandbox.revokePasskeyRotate({
        rotationId: session.rotationId,
        records: session.records ?? [],
        vaultUserHandle: session.vaultUserHandle,
      });
    } catch (error) {
      return { ok: false, ...classifySandboxError(error) };
    }

    const outcome = await submitAndReconcileRevoke({
      api: deps.api,
      resetSandbox,
      rotationId: session.rotationId,
      oldWrapMeta: session.oldWrapMeta,
      payload,
    });
    if (outcome.ok) {
      revokedOk = true;
      return outcome;
    }
    if (outcome.reason === 'commit_uncertain' || outcome.reason === 'commit_uncertain_unchanged') {
      skipFinallyCancel = true;
    }
    return outcome;
  } finally {
    session.authWindow.close();
    if (!revokedOk) {
      void session.sandbox.cancelPasskeyRotate().catch(() => {});
      if (!skipFinallyCancel) {
        void deps.api.cancelVaultPasskeyChange({ rotation_id: session.rotationId }).catch(() => {});
      }
    }
  }
}

/**
 * Step 1 of Passkey Change (supports both legacy `{}` 1-for-1 wire and explicit `mode: "add" | "replace"`):
 * preopens the top-level sandbox window synchronously before any await, runs Tap 1
 * (`authorizePasskeyRotate`) and Tap 2 (`createReplacementPasskey`) inside Sandbox #1,
 * stages the candidate root on the server, and IMMEDIATELY destroys Sandbox #1.
 */
export async function runPasskeyChangeStep1(
  deps: PasskeyChangeDeps,
  options?: PasskeyChangeStep1Options,
): Promise<PasskeyChangeStep1Outcome> {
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
  let skipFinallyCancel = false;
  const explicitMode = options?.mode;

  try {
    const beginPayload = buildBeginPayload(options);
    const begin = await (beginPayload
      ? deps.api.beginVaultPasskeyChange(beginPayload)
      : deps.api.beginVaultPasskeyChange()
    ).catch((error) => ({
      ok: false as const,
      rotation_id: undefined,
      mode: undefined,
      target_factor_id: undefined,
      existing_provider_id: undefined,
      surviving_provider_id: undefined,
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
    const existingProviderId = explicitMode
      ? (explicitMode === 'add' ? (begin.existing_provider_id ?? null) : (begin.surviving_provider_id ?? null))
      : undefined;

    let tap1: PasskeyRotateAuthorizeResult;
    try {
      sandbox1 = await getSandbox();
      tap1 = await sandbox1.authorizePasskeyRotate(
        {
          context: begin.context,
          wrapMeta: oldWrapMeta,
          ...(existingProviderId !== undefined ? { existingProviderId } : {}),
        },
        authWindow.id,
      );
    } catch (error) {
      if (errorCode(error) === 'passkey_rotate_expired') {
        await resolvePasskeyRotateExpiry({
          api: deps.api,
          sandbox: sandbox1,
          rotationId,
          flow: explicitMode ?? 'replace',
          madePasskey: extractMadePasskeyFlag(error),
        });
      }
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
        records: undefined,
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

    let tap2: PasskeyRotateCreateOrRevokeResult;
    try {
      // Option A: preserve authz_registration_options verbatim and NEVER pass rootMetadata
      // or any legacy-Apple override flag from the Avibe page.
      tap2 = await sandbox1.createReplacementPasskey({
        rotationId,
        serverNonce: authz.server_nonce,
        vaultUserHandle: authz.vault_user_handle,
        authzRegistrationOptions: authz.authz_registration_options as Record<string, unknown>,
        ...(authz.records !== undefined ? { records: authz.records } : {}),
        ...(existingProviderId !== undefined ? { existingProviderId } : {}),
      });
    } catch (error) {
      if (errorCode(error) === 'passkey_rotate_expired') {
        await resolvePasskeyRotateExpiry({
          api: deps.api,
          sandbox: sandbox1,
          rotationId,
          flow: explicitMode ?? 'replace',
          madePasskey: extractMadePasskeyFlag(error),
        });
      }
      return { ok: false, stage: 'before-create', ...classifySandboxError(error) };
    }

    if (isPasskeyRotateRevokeChosenResult(tap2)) {
      if (!sandbox1.revokePasskeyRotate) {
        return { ok: false, stage: 'before-create', reason: 'sandbox_unavailable', code: 'passkey_rotate_unavailable' };
      }
      let revokePayload: PasskeyRotateRevokeResult;
      try {
        revokePayload = await sandbox1.revokePasskeyRotate({
          rotationId,
          records: authz.records ?? [],
          vaultUserHandle: authz.vault_user_handle,
        });
      } catch (error) {
        return { ok: false, stage: 'before-create', ...classifySandboxError(error) };
      }
      const outcome = await submitAndReconcileRevoke({
        api: deps.api,
        resetSandbox,
        rotationId,
        oldWrapMeta,
        payload: revokePayload,
      });
      if (outcome.ok) {
        stagedOk = true;
        return outcome;
      }
      if (outcome.reason === 'commit_uncertain' || outcome.reason === 'commit_uncertain_unchanged') {
        skipFinallyCancel = true;
      }
      return { ...outcome, stage: 'before-create' };
    }

    if (isPasskeyRotateRevokeResult(tap2)) {
      const { kind: _kind, ...revokePayload } = tap2;
      const outcome = await submitAndReconcileRevoke({
        api: deps.api,
        resetSandbox,
        rotationId,
        oldWrapMeta,
        payload: revokePayload,
      });
      if (outcome.ok) {
        stagedOk = true;
        return outcome;
      }
      if (outcome.reason === 'commit_uncertain' || outcome.reason === 'commit_uncertain_unchanged') {
        skipFinallyCancel = true;
      }
      return { ...outcome, stage: 'before-create' };
    }

    const staged = await deps.api
      .stageVaultPasskeyChange({
        rotation_id: rotationId,
        new_wrap_meta: tap2.newWrapMeta,
        registration: tap2.registration,
        tag1: tap2.tag1,
        ...(tap2.rewrappedRecords !== undefined ? { rewrapped_records: tap2.rewrappedRecords } : {}),
        ...(tap2.confirmLegacyNotApple === true ? { confirm_legacy_not_apple: true } : {}),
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
    const sampleOk = explicitMode ? staged?.sample_record !== undefined : Boolean(staged?.sample_record);
    if (
      !staged?.ok
      || !staged.verify_context
      || typeof staged.staged_new_wrap_meta !== 'string'
      || !staged.staged_new_wrap_meta
      || !sampleOk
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
        ...(explicitMode ? { mode: explicitMode } : {}),
        ...(options?.targetFactorId ? { targetFactorId: options.targetFactorId } : {}),
        verifyContext: staged.verify_context,
        stagedNewWrapMeta: staged.staged_new_wrap_meta,
        sampleRecord: staged.sample_record ?? null,
        oldWrapMeta,
        ...(tap2.providerId !== undefined ? { newProviderId: tap2.providerId } : {}),
      },
    };
  } finally {
    authWindow.close();
    if (!stagedOk) {
      if (sandbox1) {
        void sandbox1.cancelPasskeyRotate().catch(() => {});
      }
      if (rotationId && !skipFinallyCancel) {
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
 * Step 2 of Passkey Change / Add:
 * preopens a fresh top-level sandbox window synchronously before any await, mounts a brand-new
 * Sandbox #2 to verify the new passkey against the server-persisted staged root and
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
  let sandbox2: PasskeyChangeSandbox | null = null;
  try {
    sandbox2 = await getSandbox();
    tap3 = await sandbox2.verifyReplacementPasskey(
      {
        context: staged.verifyContext,
        stagedNewWrapMeta: staged.stagedNewWrapMeta,
        sampleRecord: staged.sampleRecord,
      },
      authWindow.id,
    );
  } catch (error) {
    if (errorCode(error) === 'passkey_rotate_expired') {
      const outcome = await resolvePasskeyRotateExpiry({
        api: deps.api,
        sandbox: sandbox2,
        rotationId: staged.rotationId,
        flow: staged.mode ?? 'replace',
        madePasskey: true,
        staged,
      });
      if (outcome === 'unknown') {
        return { ok: false, reason: 'commit_uncertain', code: 'passkey_rotate_expired' };
      }
    }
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

export type TwoPasskeysSingleWindowOutcome =
  | {
      ok: true;
      action: 'added' | 'replaced' | 'revoked';
      wrapMeta: string;
      passkey?: VaultPasskeyStatus;
    }
  | {
      ok: false;
      stage: 'before-create' | 'after-create';
      reason: PasskeyChangeFailureReason;
      code?: string;
      message?: string;
      passkey?: VaultPasskeyStatus;
      reconcile?: PendingPasskeyReconcile;
    };

/** Outcome handed from the VaultsPage top banner into `VaultSettingsDialog` so both entrances share one finish path. */
export interface VaultSettingsInitialFlowOutcome {
  id: number;
  mode: PasskeyRotateMode;
  beforeKeyIds: string[];
  outcome: TwoPasskeysSingleWindowOutcome;
}

/**
 * Approved single-window 4-click flow for Two Independent Passkeys (`mode: "add" | "replace"`):
 * clicking `[添加第二把]` or `[更换]` synchronously opens ONE top-level sandbox window that carries
 * Steps 1 -> 2 (including Step-2 retries, legacy-Apple confirmation, and halfway revoke) -> silent
 * cold Sandbox #2 reload in the SAME open window (`location.replace` with fresh query param) ->
 * Step 3 verification -> `/commit` (with fenced reconciliation on uncertain responses).
 *
 * Guard (`ses9sqtbm8544/23067`): if `/stage` fails or throws before reload runs, `finally` ALWAYS
 * closes the open `正在准备试开…` popup; the popup stays open ONLY on `passkey_rotate_expired`
 * (so the user sees the `time-over` screen and clicks `关闭` inside the window).
 */
export async function runTwoPasskeysSingleWindowFlow(
  deps: PasskeyChangeDeps,
  options: {
    mode: PasskeyRotateMode;
    targetFactorId?: string;
    uiContext?: PasskeyRotateUiContext;
    onConfirming?: () => void;
  },
): Promise<TwoPasskeysSingleWindowOutcome> {
  const getSandbox = deps.getSandbox ?? getVaultSandboxClient;
  const resetSandbox = deps.resetSandbox ?? resetVaultSandboxClient;
  const openAuthWindow = deps.openAuthWindow ?? openVaultAuthorizationWindow;

  let authWindow: VaultAuthorizationWindow | null;
  try {
    authWindow = openAuthWindow('passkey_change');
  } catch (error) {
    return { ok: false, stage: 'before-create', ...classifySandboxError(error) };
  }
  if (!authWindow) {
    return { ok: false, stage: 'before-create', reason: 'popup_blocked', code: 'authorization_popup_blocked' };
  }

  let sandbox1: PasskeyChangeSandbox | null = null;
  let verifyWindow: VaultAuthorizationWindow | null = null;
  let rotationId: string | undefined;
  let finishedOk = false;
  let skipFinallyCancel = false;
  let keepWindowOpenOnExpired = false;

  try {
    const beginPayload = buildBeginPayload(options);
    const begin = await deps.api.beginVaultPasskeyChange(beginPayload).catch((error) => ({
      ok: false as const,
      rotation_id: undefined,
      mode: undefined,
      target_factor_id: undefined,
      existing_provider_id: undefined,
      surviving_provider_id: undefined,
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
    const existingProviderId =
      options.mode === 'add' ? (begin.existing_provider_id ?? null) : (begin.surviving_provider_id ?? null);

    // Tap 1: authorize inside the top-level sandbox window (window stays open for Step 2).
    let tap1: PasskeyRotateAuthorizeResult;
    try {
      sandbox1 = await getSandbox();
      tap1 = await sandbox1.authorizePasskeyRotate(
        {
          context: begin.context,
          wrapMeta: oldWrapMeta,
          existingProviderId,
          ...(options.uiContext ? { uiContext: options.uiContext } : {}),
        },
        authWindow.id,
      );
    } catch (error) {
      if (errorCode(error) === 'passkey_rotate_expired') {
        keepWindowOpenOnExpired = true;
        skipFinallyCancel = true;
        await resolvePasskeyRotateExpiry({
          api: deps.api,
          sandbox: sandbox1,
          rotationId,
          flow: options.mode,
          madePasskey: extractMadePasskeyFlag(error),
        });
      }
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
        records: undefined,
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

    // Tap 2: create passkey, handle retries/legacy-Apple confirm, OR halfway revoke inside the same window.
    let tap2: PasskeyRotateCreateOrRevokeResult;
    try {
      tap2 = await sandbox1.createReplacementPasskey({
        rotationId,
        serverNonce: authz.server_nonce,
        vaultUserHandle: authz.vault_user_handle,
        authzRegistrationOptions: authz.authz_registration_options as Record<string, unknown>,
        ...(authz.records !== undefined ? { records: authz.records } : {}),
        existingProviderId,
        ...(options.uiContext ? { uiContext: options.uiContext } : {}),
      });
    } catch (error) {
      const madePasskey = extractMadePasskeyFlag(error);
      if (errorCode(error) === 'passkey_rotate_expired') {
        keepWindowOpenOnExpired = true;
        skipFinallyCancel = true;
        await resolvePasskeyRotateExpiry({
          api: deps.api,
          sandbox: sandbox1,
          rotationId,
          flow: options.mode,
          madePasskey,
        });
      }
      return {
        ok: false,
        stage: madePasskey ? 'after-create' : 'before-create',
        ...classifySandboxError(error),
      };
    }

    // Outcome A: Halfway revoke chosen inside the sandbox window (zero extra WebAuthn tap).
    if (isPasskeyRotateRevokeChosenResult(tap2) || isPasskeyRotateRevokeResult(tap2)) {
      let revokePayload: PasskeyRotateRevokeResult;
      if (isPasskeyRotateRevokeChosenResult(tap2)) {
        if (!sandbox1.revokePasskeyRotate) {
          return { ok: false, stage: 'before-create', reason: 'sandbox_unavailable', code: 'passkey_rotate_unavailable' };
        }
        try {
          revokePayload = await sandbox1.revokePasskeyRotate({
            rotationId,
            records: authz.records ?? [],
            vaultUserHandle: authz.vault_user_handle,
          });
        } catch (error) {
          return { ok: false, stage: 'before-create', ...classifySandboxError(error) };
        }
      } else {
        const { kind: _kind, ...rest } = tap2;
        revokePayload = rest;
      }

      const revokeOutcome = await submitAndReconcileRevoke({
        api: deps.api,
        resetSandbox,
        rotationId,
        oldWrapMeta,
        payload: revokePayload,
      });
      if (revokeOutcome.ok) {
        finishedOk = true;
        return {
          ok: true,
          action: 'revoked',
          wrapMeta: revokeOutcome.wrapMeta,
          passkey: revokeOutcome.passkey,
        };
      }
      if (revokeOutcome.reason === 'commit_uncertain' || revokeOutcome.reason === 'commit_uncertain_unchanged') {
        skipFinallyCancel = true;
      }
      return { ...revokeOutcome, stage: 'before-create' };
    }

    // Outcome B: New passkey created -> stage on server -> cold reload SAME window -> Tap 3 -> commit.
    const staged = await deps.api
      .stageVaultPasskeyChange({
        rotation_id: rotationId,
        new_wrap_meta: tap2.newWrapMeta,
        registration: tap2.registration,
        tag1: tap2.tag1,
        ...(tap2.rewrappedRecords !== undefined ? { rewrapped_records: tap2.rewrappedRecords } : {}),
        ...(tap2.confirmLegacyNotApple === true ? { confirm_legacy_not_apple: true } : {}),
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
      || staged.sample_record === undefined
    ) {
      // Guard: `finally` closes the open `正在准备试开…` popup so it never strands open.
      return { ok: false, stage: 'after-create', ...classifyServerFailure(staged?.code, staged?.message) };
    }

    const stagedRotationId = staged.rotation_id || rotationId;
    const stagedNewWrapMeta = staged.staged_new_wrap_meta;
    const stagedInfo: StagedPasskeyChange = {
      rotationId: stagedRotationId,
      mode: options.mode,
      targetFactorId: options.targetFactorId,
      verifyContext: staged.verify_context,
      stagedNewWrapMeta,
      sampleRecord: staged.sample_record,
      oldWrapMeta,
      newProviderId: tap2.providerId ?? null,
    };

    // Detach the still-open popup BEFORE destroying Sandbox #1, then force a full cold document
    // reload in that SAME window for brand-new Sandbox #2 (zero extra clicks, zero memory carryover).
    const reloadSameWindow = authWindow.detachForColdReload?.() ?? null;
    resetSandbox();
    sandbox1 = null;

    verifyWindow = reloadSameWindow ? reloadSameWindow() : null;
    if (!verifyWindow) {
      return {
        ok: false,
        stage: 'after-create',
        reason: 'cancelled',
        code: 'authorization_window_closed',
      };
    }

    let tap3: PasskeyRotateVerifyResult;
    let sandbox2: PasskeyChangeSandbox | null = null;
    try {
      sandbox2 = await getSandbox();
      tap3 = await sandbox2.verifyReplacementPasskey(
        {
          context: stagedInfo.verifyContext,
          stagedNewWrapMeta: stagedInfo.stagedNewWrapMeta,
          sampleRecord: stagedInfo.sampleRecord,
          uiContext: { newProviderId: tap2.providerId ?? null },
        },
        verifyWindow.id,
      );
    } catch (error) {
      if (errorCode(error) === 'passkey_rotate_expired') {
        keepWindowOpenOnExpired = true;
        skipFinallyCancel = true;
        const outcome = await resolvePasskeyRotateExpiry({
          api: deps.api,
          sandbox: sandbox2,
          rotationId: stagedRotationId,
          flow: options.mode,
          madePasskey: true,
          staged: stagedInfo,
        });
        if (outcome === 'unknown') {
          return {
            ok: false,
            stage: 'after-create',
            reason: 'commit_uncertain',
            code: 'passkey_rotate_expired',
            reconcile: {
              kind: 'commit',
              rotationId: stagedRotationId,
              oldWrapMeta,
              stagedNewWrapMeta,
              mode: options.mode,
            },
          };
        }
      }
      return { ok: false, stage: 'after-create', ...classifySandboxError(error) };
    } finally {
      if (!keepWindowOpenOnExpired) verifyWindow.close();
    }

    const isDefiniteCommitRefusal = (code: string | undefined): code is string =>
      Boolean(code && code !== 'state_changed' && SERVER_REASONS[code]);

    try {
      const committed = await deps.api.commitVaultPasskeyChange({
        rotation_id: stagedRotationId,
        challenge_id: tap3.challengeId,
        assertion: tap3.assertion,
        tag2: tap3.tag2,
      });
      if (committed?.ok) {
        finishedOk = true;
        return {
          ok: true,
          action: options.mode === 'add' ? 'added' : 'replaced',
          wrapMeta: committed.wrap_meta || stagedNewWrapMeta,
          passkey: committed.passkey,
        };
      }
      if (isDefiniteCommitRefusal(committed?.code)) {
        return { ok: false, stage: 'after-create', ...classifyServerFailure(committed.code, committed.message) };
      }
    } catch (error) {
      const code = errorCode(error);
      if (isDefiniteCommitRefusal(code)) {
        return { ok: false, stage: 'after-create', ...classifyServerFailure(code, errorText(error)) };
      }
    }

    options.onConfirming?.();
    skipFinallyCancel = true;
    const reconciled = await reconcilePasskeyChangeCommit({
      api: deps.api,
      rotationId: stagedRotationId,
      oldWrapMeta,
      stagedNewWrapMeta,
    });
    if (reconciled.ok) {
      finishedOk = true;
      return {
        ok: true,
        action: options.mode === 'add' ? 'added' : 'replaced',
        wrapMeta: reconciled.wrapMeta,
        passkey: reconciled.passkey,
      };
    }
    if (reconciled.outcome === 'unchanged') {
      return {
        ok: false,
        stage: 'after-create',
        reason: 'commit_uncertain_unchanged',
        code: 'commit_uncertain_unchanged',
        passkey: reconciled.passkey,
      };
    }
    return {
      ok: false,
      stage: 'after-create',
      reason: 'commit_uncertain',
      code: 'commit_uncertain',
      reconcile: {
        kind: 'commit',
        rotationId: stagedRotationId,
        oldWrapMeta,
        stagedNewWrapMeta,
        mode: options.mode,
      },
    };
  } finally {
    if (!keepWindowOpenOnExpired) {
      authWindow.close();
      verifyWindow?.close();
    }
    if (!finishedOk) {
      if (sandbox1) {
        void sandbox1.cancelPasskeyRotate().catch(() => {});
      }
      if (rotationId && !skipFinallyCancel) {
        void deps.api.cancelVaultPasskeyChange({ rotation_id: rotationId }).catch(() => {});
      }
    }
  }
}

export function passkeyChangeBlockedMessage(
  t: TFunction,
  reason: VaultPasskeyChangeBlockedReason | VaultPasskeyAddBlockedReason | null | undefined,
): string {
  switch (reason) {
    case 'conversion_in_flight':
      return t('vaults.settings.passkey.changeBlocked.conversionInFlight');
    case 'sandbox_unsupported':
      return t('vaults.settings.passkey.changeBlocked.sandboxUnsupported');
    case 'legacy_registration_missing':
      return t('vaults.settings.passkey.changeBlocked.legacyRegistrationMissing');
    case 'revoke_rollback_pending':
      return t('vaults.settings.passkey.changeBlocked.revokeRollbackPending');
    case 'max_keys':
      return t('vaults.settings.passkey.changeBlocked.maxKeys');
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
    case 'revoke_rollback_pending':
      return t('vaults.settings.passkey.changeBlocked.revokeRollbackPending');
    case 'max_keys':
      return t('vaults.settings.passkey.changeBlocked.maxKeys');
    case 'same_store_apple':
      return t('vaults.settings.passkey.changeDialog.errors.sameStoreApple');
    case 'same_store':
      return t('vaults.settings.passkey.changeDialog.errors.sameStore');
    case 'same_store_blocked':
      return t('vaults.settings.passkey.changeDialog.errors.sameStoreBlocked');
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
