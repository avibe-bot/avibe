// Client-side orchestrator for one-way Standard -> Protected Vault conversion.
// Plaintext NEVER enters the Avibe page:
// 1. Sandbox generates the ephemeral X25519 keypair (beginStandardUpgrade).
// 2. Avibe issues a challenge bound to the sandbox recipient key digest.
// 3. Sandbox verifies recipientPublicKeySha256 BEFORE prompting the Passkey
//    (single-tap UV+PRF when locked, UV-only when unlocked for this root).
// 4. Avibe verifies the WebAuthn assertion, runs avault rebox to the sandbox's
//    recipient key, and issues a single-use session+key-bound commit_token.
// 5. Sandbox opens blind boxes in memory, seals under VMK, byte-for-byte
//    self-verifies every envelope, zeros plaintext, and returns ciphertext only.
// 6. Avibe atomically swaps the row in place with PRAGMA secure_delete=ON,
//    expires active grants and pending requests, verifies removal, and commits.
import type { VaultSecret } from '@/context/ApiContext';
import { isVaultPasskeyFallback, refusedWindowReason } from './vaultBrowserHandoff';
import type { BlindBox } from './vaultCrypto';
import { vaultRecordName } from './vaultFields';
import {
  factorForStandardUpgradeAssertion,
  type StandardUpgradeAuthorizeResult,
  type StandardUpgradeBlindBoxItem,
  type StandardUpgradeCompleteResult,
  type StandardUpgradeContext,
  type StandardUpgradeKeyCompleteResult,
  type StandardUpgradeKeyContext,
  type StandardUpgradeKeyMode,
  type StandardUpgradeKeySignature,
  type StandardUpgradeKeyVerifyContext,
  type StandardUpgradeKeyVerifyResult,
  type StandardUpgradeSealedEnvelope,
  type StandardUpgradeSealedItem,
  type StandardUpgradeSessionBegin,
} from './vaultStandardUpgradeWire';

export {
  factorForStandardUpgradeAssertion,
  parseStandardUpgradeAuthorizeResult,
  parseStandardUpgradeCompleteResult,
  parseStandardUpgradeKeyCompleteResult,
  parseStandardUpgradeKeyVerifyResult,
  parseStandardUpgradeSessionBegin,
  STANDARD_UPGRADE_AUTHORIZE_OP,
  STANDARD_UPGRADE_BEGIN_OP,
  STANDARD_UPGRADE_CANCEL_OP,
  STANDARD_UPGRADE_COMPLETE_OP,
  STANDARD_UPGRADE_KEY_AUTHORIZE_OP,
  STANDARD_UPGRADE_KEY_BEGIN_OP,
  STANDARD_UPGRADE_KEY_CANCEL_OP,
  STANDARD_UPGRADE_KEY_COMPLETE_OP,
  STANDARD_UPGRADE_KEY_OPS,
  STANDARD_UPGRADE_KEY_VERIFY_OP,
  STANDARD_UPGRADE_OPS,
  type StandardUpgradeAuthorizeResult,
  type StandardUpgradeBlindBoxItem,
  type StandardUpgradeCompleteResult,
  type StandardUpgradeContext,
  type StandardUpgradeKeyCompleteResult,
  type StandardUpgradeKeyContext,
  type StandardUpgradeKeyMode,
  type StandardUpgradeKeySignature,
  type StandardUpgradeKeyVerifyContext,
  type StandardUpgradeKeyVerifyResult,
  type StandardUpgradeSealedEnvelope,
  type StandardUpgradeSealedItem,
  type StandardUpgradeSessionBegin,
} from './vaultStandardUpgradeWire';

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);

export type StandardUpgradeFailure =
  | 'cancelled'
  | 'popup_blocked'
  | 'app_unavailable'
  | 'passkey_refused'
  | 'app_unconfirmed'
  | 'browser_fallback'
  | 'passkey_wrong_credential'
  | 'passkey_uv_missing'
  | 'passkey_prf_mismatch'
  | 'rebox_unavailable'
  | 'sandbox_unavailable'
  | 'setup_required'
  | 'legacy_registration'
  | 'factor_unavailable'
  | 'expired'
  | 'clock_skew'
  | 'changed'
  | 'not_visible'
  | 'keychain_auth_required'
  | 'already_protected'
  | 'owner_only'
  | 'self_verify_failed'
  | 'root_mismatch'
  | 'commit_invalid'
  | 'commit_uncertain'
  | 'failed';

export type StandardUpgradeOutcome =
  | { ok: true; secret: VaultSecret; verifiedStandardRemoved: boolean; walCleanupPending: boolean }
  | { ok: false; reason: StandardUpgradeFailure; message?: string };

const SERVER_REASONS: Record<string, StandardUpgradeFailure> = {
  vault_standard_upgrade_setup_required: 'setup_required',
  vault_standard_upgrade_legacy_registration_missing: 'legacy_registration',
  vault_standard_upgrade_factor_unavailable: 'factor_unavailable',
  vault_standard_upgrade_already_protected: 'already_protected',
  vault_standard_upgrade_authz_expired: 'expired',
  vault_standard_upgrade_commit_expired: 'expired',
  vault_standard_upgrade_authz_used: 'failed',
  vault_standard_upgrade_commit_used: 'commit_invalid',
  vault_standard_upgrade_commit_invalid: 'commit_invalid',
  vault_standard_upgrade_state_changed: 'changed',
  vault_standard_upgrade_verification_failed: 'self_verify_failed',
  vault_standard_upgrade_root_mismatch: 'root_mismatch',
  vault_secret_access_denied: 'owner_only',
  avault_upgrade_required: 'rebox_unavailable',
  avault_authorization_required: 'keychain_auth_required',
};

const SANDBOX_REASONS: Record<string, StandardUpgradeFailure> = {
  standard_upgrade_unavailable: 'sandbox_unavailable',
  authorization_cancelled: 'cancelled',
  authorization_window_closed: 'cancelled',
  passkey_cancelled: 'cancelled',
  passkey_wrong_credential: 'passkey_wrong_credential',
  passkey_uv_missing: 'passkey_uv_missing',
  passkey_prf_mismatch: 'passkey_prf_mismatch',
  sandbox_reset: 'cancelled',
  authorization_popup_blocked: 'popup_blocked',
  sandbox_app_unavailable: 'app_unavailable',
  passkey_refused_in_app: 'passkey_refused',
  passkey_app_unconfirmed: 'app_unconfirmed',
  authorization_window_timeout: 'expired',
  standard_upgrade_context_expired: 'expired',
  standard_upgrade_context_clock_skew: 'clock_skew',
  sandbox_not_visible: 'not_visible',
  upgrade_self_verify_failed: 'self_verify_failed',
  standard_upgrade_verify_failed: 'self_verify_failed',
  upgrade_root_mismatch: 'root_mismatch',
};

const errorCode = (error: unknown): string | undefined =>
  isRecord(error) && typeof error.code === 'string' ? error.code : undefined;

const errorText = (error: unknown): string | undefined => {
  if (error instanceof Error && error.message.trim()) return error.message.trim();
  if (isRecord(error) && typeof error.message === 'string' && error.message.trim()) {
    return error.message.trim();
  }
  return undefined;
};

export const standardUpgradeFailureFromSandbox = (error: unknown): StandardUpgradeFailure => {
  if (isVaultPasskeyFallback(error)) return 'browser_fallback';
  const code = errorCode(error);
  return (code && SANDBOX_REASONS[code]) || 'failed';
};

const serverFailureOutcome = (
  code: string | undefined,
  message: string | undefined,
): { ok: false; reason: StandardUpgradeFailure; message?: string } => {
  const knownReason = code ? SERVER_REASONS[code] : undefined;
  return {
    ok: false,
    reason: knownReason ?? 'failed',
    ...(message && message.trim() ? { message: message.trim() } : {}),
  };
};

type StandardUpgradeApi = {
  createVaultStandardUpgradeChallenge: (
    name: string,
    payload: { recipient_public_key: string },
  ) => Promise<{
    ok: boolean;
    upgrade_kind?: 'static' | 'keypair';
    mode?: StandardUpgradeKeyMode;
    context?: StandardUpgradeContext | StandardUpgradeKeyContext;
    wrap_meta?: string;
    requires_root_attestation?: boolean;
    code?: string;
    message?: string;
  }>;
  reboxVaultStandardUpgrade: (
    name: string,
    payload: {
      context: StandardUpgradeContext | StandardUpgradeKeyContext;
      recipient_public_key: string;
      authorization: {
        kind: 'webauthn';
        challenge_id: string;
        factor_id: string;
        assertion: StandardUpgradeAuthorizeResult['assertion'];
      };
    },
  ) => Promise<{
    ok: boolean;
    upgrade_kind?: 'static' | 'keypair';
    mode?: StandardUpgradeKeyMode;
    request_id?: string;
    secret?: string;
    default_field?: string;
    wrap_meta?: string;
    commit_token?: string;
    items?: Array<{ field: string; name: string; blind_box: BlindBox }>;
    blind_box?: BlindBox;
    code?: string;
    message?: string;
  }>;
  stageVaultStandardUpgrade?: (
    name: string,
    payload: {
      commit_token: string;
      recipient_public_key_sha256: string;
      envelope: StandardUpgradeSealedEnvelope;
    },
  ) => Promise<{
    ok: boolean;
    verify_context?: StandardUpgradeKeyVerifyContext;
    staged_envelope?: StandardUpgradeSealedEnvelope;
    code?: string;
    message?: string;
  }>;
  cancelVaultStandardUpgrade?: (
    name: string,
    payload?: { verify_challenge_id?: string },
  ) => Promise<{
    ok: boolean;
    cancelled?: number;
    code?: string;
    message?: string;
  }>;
  commitVaultStandardUpgrade: (
    name: string,
    payload:
      | {
          commit_token: string;
          recipient_public_key_sha256: string;
          envelopes: StandardUpgradeSealedItem[];
        }
      | {
          verify_challenge_id: string;
          actual_envelope_sha256: string;
          signatures: Record<string, StandardUpgradeKeySignature>;
        },
  ) => Promise<{
    ok: boolean;
    secret?: VaultSecret;
    wal_checkpoint_completed?: boolean;
    wal_cleanup_pending?: boolean;
    verified_standard_removed?: boolean;
    code?: string;
    message?: string;
  }>;
};

type StandardUpgradeSandbox = {
  status?: () => Promise<{ state?: string }>;
  lock?: () => Promise<unknown>;
  beginStandardUpgrade: () => Promise<StandardUpgradeSessionBegin>;
  authorizeStandardUpgrade: (
    payload: { upgradeSessionId: string; context: StandardUpgradeContext; wrapMeta: string },
    authorizationWindow?: string,
  ) => Promise<StandardUpgradeAuthorizeResult>;
  completeStandardUpgrade: (payload: {
    upgradeSessionId: string;
    requestId: string;
    wrapMeta: string;
    items: StandardUpgradeBlindBoxItem[];
  }) => Promise<StandardUpgradeCompleteResult>;
  cancelStandardUpgrade: (upgradeSessionId?: string) => Promise<void>;
};

export async function upgradeStandardSecret(
  api: StandardUpgradeApi,
  getSandbox: () => Promise<StandardUpgradeSandbox>,
  secretName: string,
  authorizationWindow: string | undefined,
): Promise<StandardUpgradeOutcome> {
  if (!authorizationWindow) return { ok: false, reason: refusedWindowReason() };

  let sandbox: StandardUpgradeSandbox;
  let session: StandardUpgradeSessionBegin;
  try {
    sandbox = await getSandbox();
    session = await sandbox.beginStandardUpgrade();
  } catch (error) {
    return { ok: false, reason: standardUpgradeFailureFromSandbox(error) };
  }

  let completedInSandbox = false;
  try {
    const requestChallenge = (recipientPublicKey: string) =>
      api
        .createVaultStandardUpgradeChallenge(secretName, {
          recipient_public_key: recipientPublicKey,
        })
        .catch((error) => ({
          ok: false as const,
          code: errorCode(error),
          message: errorText(error),
          context: undefined,
          wrap_meta: undefined,
          requires_root_attestation: undefined,
        }));

    let challenge = await requestChallenge(session.recipientPublicKey);
    if (!challenge.ok || !challenge.context || typeof challenge.wrap_meta !== 'string' || !challenge.wrap_meta) {
      return serverFailureOutcome(challenge.code, challenge.message);
    }

    if (challenge.requires_root_attestation && typeof sandbox.lock === 'function') {
      // Legacy root attestation requires a fresh live PRF + AES-GCM VMK unwrap in the sandbox.
      // Calling lock() clears both the cached VMK and the current upgrade session, so re-begin
      // and bind a fresh challenge only when the sandbox is not already locked.
      try {
        const currentState = typeof sandbox.status === 'function' ? (await sandbox.status())?.state : undefined;
        if (currentState !== 'locked' && currentState !== 'needs-setup') {
          await sandbox.lock();
          session = await sandbox.beginStandardUpgrade();
          challenge = await requestChallenge(session.recipientPublicKey);
          if (!challenge.ok || !challenge.context || typeof challenge.wrap_meta !== 'string' || !challenge.wrap_meta) {
            return serverFailureOutcome(challenge.code, challenge.message);
          }
        }
      } catch (error) {
        return { ok: false, reason: standardUpgradeFailureFromSandbox(error) };
      }
    }

    const context = challenge.context;
    const wrapMeta = challenge.wrap_meta;
    if (
      context.v !== 1 ||
      context.purpose !== 'vault-standard-upgrade' ||
      typeof context.challengeId !== 'string' ||
      context.challengeId.length === 0 ||
      !context.target ||
      context.target.name !== secretName ||
      !Array.isArray(context.target.fields) ||
      context.target.fields.length === 0 ||
      context.recipientPublicKeySha256 !== session.recipientPublicKeySha256
    ) {
      return { ok: false, reason: 'failed' };
    }
    const expectedFields = new Set(context.target.fields);
    if (expectedFields.size !== context.target.fields.length) {
      return { ok: false, reason: 'failed' };
    }

    let authResult: StandardUpgradeAuthorizeResult;
    try {
      authResult = await sandbox.authorizeStandardUpgrade(
        {
          upgradeSessionId: session.upgradeSessionId,
          context,
          wrapMeta,
        },
        authorizationWindow,
      );
    } catch (error) {
      return { ok: false, reason: standardUpgradeFailureFromSandbox(error) };
    }

    const factorId = factorForStandardUpgradeAssertion(context, authResult.assertion.rawId);
    if (!factorId) return { ok: false, reason: 'failed' };

    const reboxed = await api
      .reboxVaultStandardUpgrade(secretName, {
        context,
        recipient_public_key: session.recipientPublicKey,
        authorization: {
          kind: 'webauthn',
          challenge_id: authResult.challengeId,
          factor_id: factorId,
          assertion: authResult.assertion,
        },
      })
      .catch((error) => ({
        ok: false as const,
        code: errorCode(error),
        message: errorText(error),
        request_id: undefined,
        secret: undefined,
        default_field: undefined,
        wrap_meta: undefined,
        commit_token: undefined,
        items: undefined,
      }));
    if (
      !reboxed.ok ||
      reboxed.request_id !== context.challengeId ||
      reboxed.secret !== context.target.name ||
      typeof reboxed.default_field !== 'string' ||
      !reboxed.default_field ||
      typeof reboxed.commit_token !== 'string' ||
      !reboxed.commit_token ||
      !Array.isArray(reboxed.items) ||
      reboxed.items.length !== expectedFields.size
    ) {
      return serverFailureOutcome(reboxed.code, reboxed.message);
    }

    const blindBoxItems: StandardUpgradeBlindBoxItem[] = [];
    const seenFields = new Set<string>();
    for (const item of reboxed.items) {
      if (
        !expectedFields.has(item.field) ||
        seenFields.has(item.field) ||
        item.name !== vaultRecordName(context.target.name, item.field, reboxed.default_field)
      ) {
        return { ok: false, reason: 'failed' };
      }
      seenFields.add(item.field);
      blindBoxItems.push({
        field: item.field,
        name: item.name,
        blindBox: item.blind_box,
      });
    }

    let sealed: StandardUpgradeCompleteResult;
    try {
      sealed = await sandbox.completeStandardUpgrade({
        upgradeSessionId: session.upgradeSessionId,
        requestId: context.challengeId,
        wrapMeta: reboxed.wrap_meta || wrapMeta,
        items: blindBoxItems,
      });
      completedInSandbox = true;
    } catch (error) {
      return { ok: false, reason: standardUpgradeFailureFromSandbox(error) };
    }

    const committed = await api
      .commitVaultStandardUpgrade(secretName, {
        commit_token: reboxed.commit_token,
        recipient_public_key_sha256: session.recipientPublicKeySha256,
        envelopes: sealed.envelopes,
      })
      .catch((error) => ({
        ok: false as const,
        code: errorCode(error),
        message: errorText(error),
        secret: undefined,
        wal_checkpoint_completed: undefined,
        wal_cleanup_pending: undefined,
        verified_standard_removed: undefined,
      }));
    if (!committed.ok || !committed.secret) {
      return serverFailureOutcome(committed.code, committed.message);
    }
    const walCleanupPending =
      typeof committed.wal_cleanup_pending === 'boolean'
        ? committed.wal_cleanup_pending
        : typeof committed.secret.wal_cleanup_pending === 'boolean'
          ? committed.secret.wal_cleanup_pending
          : !committed.verified_standard_removed;
    return {
      ok: true,
      secret: committed.secret,
      verifiedStandardRemoved: Boolean(committed.verified_standard_removed),
      walCleanupPending,
    };
  } finally {
    if (!completedInSandbox) {
      void sandbox.cancelStandardUpgrade(session.upgradeSessionId).catch(() => {});
    }
  }
}

export type StagedStandardKeyUpgrade = {
  secretName: string;
  verifyContext: StandardUpgradeKeyVerifyContext;
  stagedEnvelope: StandardUpgradeSealedEnvelope;
};

export type StandardKeyUpgradeStageOutcome =
  | { ok: true; staged: StagedStandardKeyUpgrade }
  | { ok: false; reason: StandardUpgradeFailure; message?: string };

type StandardKeyUpgradeSandbox = {
  status?: () => Promise<{ state?: string }>;
  lock?: () => Promise<unknown>;
  beginStandardUpgradeKey: () => Promise<StandardUpgradeSessionBegin>;
  authorizeStandardUpgradeKey: (
    payload: { upgradeSessionId: string; context: StandardUpgradeKeyContext; wrapMeta: string },
    authorizationWindow?: string,
  ) => Promise<StandardUpgradeAuthorizeResult>;
  completeStandardUpgradeKey: (payload: {
    upgradeSessionId: string;
    requestId: string;
    wrapMeta: string;
    blindBox: BlindBox;
    expectedName: string;
    expectedMode: StandardUpgradeKeyMode;
  }) => Promise<StandardUpgradeKeyCompleteResult>;
  cancelStandardUpgradeKey: (upgradeSessionId?: string) => Promise<void>;
  verifyStandardUpgradeKey: (
    payload: { context: StandardUpgradeKeyVerifyContext; stagedEnvelope: StandardUpgradeSealedEnvelope },
    authorizationWindow?: string,
  ) => Promise<StandardUpgradeKeyVerifyResult>;
};

/**
 * Phase 1 of Standard -> Protected signing-key / HD-wallet conversion:
 * opens avault rebox-key blind box inside Sandbox Instance #1, seals under VMK,
 * persists the verbatim candidate envelope via /upgrade-protection/stage (without
 * touching vault_secrets), and IMMEDIATELY destroys Sandbox Instance #1 via
 * resetSandbox() so Phase 2 runs in a completely fresh instance with zero shared state.
 */
export async function stageStandardKeyUpgrade(
  api: StandardUpgradeApi,
  getSandbox: () => Promise<StandardKeyUpgradeSandbox>,
  resetSandbox: () => void,
  secretName: string,
  authorizationWindow: string | undefined,
): Promise<StandardKeyUpgradeStageOutcome> {
  if (!authorizationWindow) return { ok: false, reason: refusedWindowReason() };
  if (!api.stageVaultStandardUpgrade) return { ok: false, reason: 'failed' };

  let sandbox: StandardKeyUpgradeSandbox;
  let session: StandardUpgradeSessionBegin;
  try {
    sandbox = await getSandbox();
    session = await sandbox.beginStandardUpgradeKey();
  } catch (error) {
    return { ok: false, reason: standardUpgradeFailureFromSandbox(error) };
  }

  let completedInSandbox = false;
  let shouldResetSandbox = false;
  try {
    const requestChallenge = (recipientPublicKey: string) =>
      api
        .createVaultStandardUpgradeChallenge(secretName, {
          recipient_public_key: recipientPublicKey,
        })
        .catch((error) => ({
          ok: false as const,
          code: errorCode(error),
          message: errorText(error),
          context: undefined,
          wrap_meta: undefined,
          requires_root_attestation: undefined,
        }));

    let challenge = await requestChallenge(session.recipientPublicKey);
    if (!challenge.ok || !challenge.context || typeof challenge.wrap_meta !== 'string' || !challenge.wrap_meta) {
      return serverFailureOutcome(challenge.code, challenge.message);
    }

    if (challenge.requires_root_attestation && typeof sandbox.lock === 'function') {
      try {
        const currentState = typeof sandbox.status === 'function' ? (await sandbox.status())?.state : undefined;
        if (currentState !== 'locked' && currentState !== 'needs-setup') {
          await sandbox.lock();
          session = await sandbox.beginStandardUpgradeKey();
          challenge = await requestChallenge(session.recipientPublicKey);
          if (!challenge.ok || !challenge.context || typeof challenge.wrap_meta !== 'string' || !challenge.wrap_meta) {
            return serverFailureOutcome(challenge.code, challenge.message);
          }
        }
      } catch (error) {
        return { ok: false, reason: standardUpgradeFailureFromSandbox(error) };
      }
    }

    const context = challenge.context;
    const wrapMeta = challenge.wrap_meta;
    if (
      context.v !== 1 ||
      context.purpose !== 'vault-standard-upgrade-key' ||
      typeof context.challengeId !== 'string' ||
      context.challengeId.length === 0 ||
      !context.target ||
      context.target.name !== secretName ||
      context.recipientPublicKeySha256 !== session.recipientPublicKeySha256
    ) {
      return { ok: false, reason: 'failed' };
    }

    let authResult: StandardUpgradeAuthorizeResult;
    try {
      authResult = await sandbox.authorizeStandardUpgradeKey(
        {
          upgradeSessionId: session.upgradeSessionId,
          context,
          wrapMeta,
        },
        authorizationWindow,
      );
    } catch (error) {
      return { ok: false, reason: standardUpgradeFailureFromSandbox(error) };
    }

    const factorId = factorForStandardUpgradeAssertion(context, authResult.assertion.rawId);
    if (!factorId) return { ok: false, reason: 'failed' };

    const reboxed = await api
      .reboxVaultStandardUpgrade(secretName, {
        context,
        recipient_public_key: session.recipientPublicKey,
        authorization: {
          kind: 'webauthn',
          challenge_id: authResult.challengeId,
          factor_id: factorId,
          assertion: authResult.assertion,
        },
      })
      .catch((error) => ({
        ok: false as const,
        code: errorCode(error),
        message: errorText(error),
        request_id: undefined,
        secret: undefined,
        mode: undefined,
        wrap_meta: undefined,
        commit_token: undefined,
        blind_box: undefined,
      }));
    if (
      !reboxed.ok ||
      reboxed.request_id !== context.challengeId ||
      reboxed.secret !== context.target.name ||
      reboxed.mode !== context.target.mode ||
      typeof reboxed.commit_token !== 'string' ||
      !reboxed.commit_token ||
      !reboxed.blind_box
    ) {
      return serverFailureOutcome(reboxed.code, reboxed.message);
    }

    let sealed: StandardUpgradeKeyCompleteResult;
    try {
      sealed = await sandbox.completeStandardUpgradeKey({
        upgradeSessionId: session.upgradeSessionId,
        requestId: context.challengeId,
        wrapMeta: reboxed.wrap_meta || wrapMeta,
        blindBox: reboxed.blind_box,
        expectedName: context.target.name,
        expectedMode: context.target.mode,
      });
      completedInSandbox = true;
    } catch (error) {
      return { ok: false, reason: standardUpgradeFailureFromSandbox(error) };
    }

    const staged = await api
      .stageVaultStandardUpgrade(secretName, {
        commit_token: reboxed.commit_token,
        recipient_public_key_sha256: session.recipientPublicKeySha256,
        envelope: sealed.envelope,
      })
      .catch((error) => ({
        ok: false as const,
        code: errorCode(error),
        message: errorText(error),
        verify_context: undefined,
        staged_envelope: undefined,
      }));
    if (!staged.ok || !staged.verify_context || !staged.staged_envelope) {
      return serverFailureOutcome(staged.code, staged.message);
    }

    // A2 hard isolation: destroy Sandbox Instance #1 completely before Phase 2 starts.
    shouldResetSandbox = true;
    return {
      ok: true,
      staged: {
        secretName,
        verifyContext: staged.verify_context,
        stagedEnvelope: staged.staged_envelope,
      },
    };
  } finally {
    if (!completedInSandbox) {
      void sandbox.cancelStandardUpgradeKey(session.upgradeSessionId).catch(() => {});
    }
    if (shouldResetSandbox) {
      resetSandbox();
    }
  }
}

/**
 * Phase 2 of Standard -> Protected signing-key / HD-wallet conversion:
 * mounts a brand-new Sandbox Instance #2 (never saw blind-box plaintext or Phase 1 VMK),
 * verifies the server-persisted verbatim stagedEnvelope via fresh Passkey #2, submits
 * B1/B2 proof signatures to /upgrade-protection/commit, and destroys Instance #2 on exit.
 */
export async function verifyAndCommitStandardKeyUpgrade(
  api: StandardUpgradeApi,
  getSandbox: () => Promise<StandardKeyUpgradeSandbox>,
  resetSandbox: () => void,
  staged: StagedStandardKeyUpgrade,
  authorizationWindow: string | undefined,
): Promise<StandardUpgradeOutcome> {
  if (!authorizationWindow) return { ok: false, reason: refusedWindowReason() };

  let verifyResult: StandardUpgradeKeyVerifyResult;
  try {
    const freshSandbox = await getSandbox();
    verifyResult = await freshSandbox.verifyStandardUpgradeKey(
      {
        context: staged.verifyContext,
        stagedEnvelope: staged.stagedEnvelope,
      },
      authorizationWindow,
    );
  } catch (error) {
    return { ok: false, reason: standardUpgradeFailureFromSandbox(error) };
  } finally {
    // Dispose Sandbox Instance #2 unconditionally so no instance lingers after proof.
    resetSandbox();
  }

  const committed = await api
    .commitVaultStandardUpgrade(staged.secretName, {
      verify_challenge_id: verifyResult.verifyChallengeId,
      actual_envelope_sha256: verifyResult.actualEnvelopeSha256,
      signatures: verifyResult.signatures,
    })
    .catch((error) => ({
      ok: false as const,
      code: errorCode(error),
      message: errorText(error),
      secret: undefined,
      wal_checkpoint_completed: undefined,
      wal_cleanup_pending: undefined,
      verified_standard_removed: undefined,
    }));
  if (!committed.ok || !committed.secret) {
    if (!committed.code) {
      return { ok: false, reason: 'commit_uncertain' };
    }
    return serverFailureOutcome(committed.code, committed.message);
  }
  const walCleanupPending =
    typeof committed.wal_cleanup_pending === 'boolean'
      ? committed.wal_cleanup_pending
      : typeof committed.secret.wal_cleanup_pending === 'boolean'
        ? committed.secret.wal_cleanup_pending
        : !committed.verified_standard_removed;
  return {
    ok: true,
    secret: committed.secret,
    verifiedStandardRemoved: Boolean(committed.verified_standard_removed),
    walCleanupPending,
  };
}

export async function cancelStandardKeyUpgrade(
  api: StandardUpgradeApi,
  secretName: string,
  verifyChallengeId?: string,
): Promise<void> {
  if (!api.cancelVaultStandardUpgrade) return;
  await api
    .cancelVaultStandardUpgrade(secretName, verifyChallengeId ? { verify_challenge_id: verifyChallengeId } : {})
    .catch(() => {});
}
