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
import { isVaultPasskeyFallback } from './vaultBrowserHandoff';
import type { BlindBox } from './vaultCrypto';
import { vaultRecordName } from './vaultFields';
import {
  factorForStandardUpgradeAssertion,
  type StandardUpgradeAuthorizeResult,
  type StandardUpgradeBlindBoxItem,
  type StandardUpgradeCompleteResult,
  type StandardUpgradeContext,
  type StandardUpgradeSealedItem,
  type StandardUpgradeSessionBegin,
} from './vaultStandardUpgradeWire';

export {
  factorForStandardUpgradeAssertion,
  parseStandardUpgradeAuthorizeResult,
  parseStandardUpgradeCompleteResult,
  parseStandardUpgradeSessionBegin,
  STANDARD_UPGRADE_AUTHORIZE_OP,
  STANDARD_UPGRADE_BEGIN_OP,
  STANDARD_UPGRADE_CANCEL_OP,
  STANDARD_UPGRADE_COMPLETE_OP,
  STANDARD_UPGRADE_OPS,
  type StandardUpgradeAuthorizeResult,
  type StandardUpgradeBlindBoxItem,
  type StandardUpgradeCompleteResult,
  type StandardUpgradeContext,
  type StandardUpgradeSealedEnvelope,
  type StandardUpgradeSealedItem,
  type StandardUpgradeSessionBegin,
} from './vaultStandardUpgradeWire';

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);

export type StandardUpgradeFailure =
  | 'cancelled'
  | 'popup_blocked'
  | 'browser_fallback'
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
  | 'failed';

export type StandardUpgradeOutcome =
  | { ok: true; secret: VaultSecret; verifiedStandardRemoved: boolean }
  | { ok: false; reason: StandardUpgradeFailure; message?: string };

const SERVER_REASONS: Record<string, StandardUpgradeFailure> = {
  vault_standard_upgrade_setup_required: 'setup_required',
  vault_standard_upgrade_legacy_registration_missing: 'legacy_registration',
  vault_standard_upgrade_factor_unavailable: 'factor_unavailable',
  vault_standard_upgrade_already_protected: 'already_protected',
  vault_standard_upgrade_authz_expired: 'expired',
  vault_standard_upgrade_commit_expired: 'expired',
  vault_standard_upgrade_authz_used: 'failed',
  vault_standard_upgrade_commit_used: 'failed',
  vault_standard_upgrade_state_changed: 'changed',
  vault_secret_access_denied: 'owner_only',
  avault_upgrade_required: 'rebox_unavailable',
  avault_authorization_required: 'keychain_auth_required',
};

const SANDBOX_REASONS: Record<string, StandardUpgradeFailure> = {
  standard_upgrade_unavailable: 'sandbox_unavailable',
  authorization_cancelled: 'cancelled',
  authorization_window_closed: 'cancelled',
  passkey_cancelled: 'cancelled',
  sandbox_reset: 'cancelled',
  authorization_popup_blocked: 'popup_blocked',
  authorization_window_timeout: 'expired',
  standard_upgrade_context_expired: 'expired',
  standard_upgrade_context_clock_skew: 'clock_skew',
  sandbox_not_visible: 'not_visible',
  upgrade_self_verify_failed: 'self_verify_failed',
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
    context?: StandardUpgradeContext;
    wrap_meta?: string;
    code?: string;
    message?: string;
  }>;
  reboxVaultStandardUpgrade: (
    name: string,
    payload: {
      context: StandardUpgradeContext;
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
    request_id?: string;
    secret?: string;
    default_field?: string;
    wrap_meta?: string;
    commit_token?: string;
    items?: Array<{ field: string; name: string; blind_box: BlindBox }>;
    code?: string;
    message?: string;
  }>;
  commitVaultStandardUpgrade: (
    name: string,
    payload: {
      commit_token: string;
      recipient_public_key_sha256: string;
      envelopes: StandardUpgradeSealedItem[];
    },
  ) => Promise<{
    ok: boolean;
    secret?: VaultSecret;
    verified_standard_removed?: boolean;
    code?: string;
    message?: string;
  }>;
};

type StandardUpgradeSandbox = {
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
  if (!authorizationWindow) return { ok: false, reason: 'popup_blocked' };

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
    const challenge = await api
      .createVaultStandardUpgradeChallenge(secretName, {
        recipient_public_key: session.recipientPublicKey,
      })
      .catch((error) => ({
        ok: false as const,
        code: errorCode(error),
        message: errorText(error),
        context: undefined,
        wrap_meta: undefined,
      }));
    if (!challenge.ok || !challenge.context || typeof challenge.wrap_meta !== 'string' || !challenge.wrap_meta) {
      return serverFailureOutcome(challenge.code, challenge.message);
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
        verified_standard_removed: undefined,
      }));
    if (!committed.ok || !committed.secret) {
      return serverFailureOutcome(committed.code, committed.message);
    }
    return {
      ok: true,
      secret: committed.secret,
      verifiedStandardRemoved: Boolean(committed.verified_standard_removed),
    };
  } finally {
    if (!completedInSandbox) {
      void sandbox.cancelStandardUpgrade(session.upgradeSessionId).catch(() => {});
    }
  }
}
