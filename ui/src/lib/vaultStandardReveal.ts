// Client-side orchestrator for Standard-tier owner view & copy.
// Generates a one-time ephemeral X25519 keypair, requests a server challenge,
// asserts the owner's Passkey in the top-level sandbox.avibe.bot window, fetches
// HPKE-reboxed ciphertext from Avibe, decrypts in browser memory only, and drops
// the ephemeral private key immediately.
import { isVaultPasskeyFallback, refusedWindowReason } from './vaultBrowserHandoff';
import { generateStandardRevealKeypair, type BlindBox } from './vaultCrypto';
import { vaultRecordName } from './vaultFields';
import {
  factorForStandardRevealAssertion,
  type StandardRevealContext,
  type StandardRevealResult,
} from './vaultStandardRevealWire';

export {
  factorForStandardRevealAssertion,
  parseStandardRevealResult,
  STANDARD_REVEAL_OP,
  type StandardRevealContext,
  type StandardRevealResult,
} from './vaultStandardRevealWire';

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);

export type StandardRevealFailure =
  | 'cancelled'
  | 'popup_blocked'
  | 'app_unavailable'
  | 'passkey_refused'
  | 'app_unconfirmed'
  | 'browser_fallback'
  | 'passkey_wrong_credential'
  | 'passkey_uv_missing'
  | 'passkey_prf_mismatch'
  | 'binary_value'
  | 'rebox_unavailable'
  | 'sandbox_unavailable'
  | 'unavailable'
  | 'setup_required'
  | 'legacy_registration'
  | 'factor_unavailable'
  | 'expired'
  | 'clock_skew'
  | 'changed'
  | 'not_visible'
  | 'keychain_auth_required'
  | 'failed';

export type RevealedStandardField = {
  field: string;
  name: string;
  value: string;
};

export type StandardRevealOutcome =
  | {
      ok: true;
      secret: string;
      defaultField: string;
      items: RevealedStandardField[];
    }
  | { ok: false; reason: StandardRevealFailure; message?: string };

const SERVER_REASONS: Record<string, StandardRevealFailure> = {
  vault_standard_reveal_setup_required: 'setup_required',
  vault_standard_reveal_legacy_registration_missing: 'legacy_registration',
  vault_standard_reveal_factor_unavailable: 'factor_unavailable',
  vault_standard_reveal_context_unsupported: 'unavailable',
  vault_standard_reveal_authz_expired: 'expired',
  vault_standard_reveal_authz_used: 'failed',
  vault_standard_reveal_state_changed: 'changed',
  avault_upgrade_required: 'rebox_unavailable',
  avault_authorization_required: 'keychain_auth_required',
};

const SANDBOX_REASONS: Record<string, StandardRevealFailure> = {
  standard_reveal_unavailable: 'sandbox_unavailable',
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
  standard_reveal_context_expired: 'expired',
  standard_reveal_context_clock_skew: 'clock_skew',
  sandbox_not_visible: 'not_visible',
};

export const standardRevealFailureFromServer = (code: string | undefined): StandardRevealFailure =>
  (code && SERVER_REASONS[code]) || 'failed';

export const standardRevealFailureFromSandbox = (error: unknown): StandardRevealFailure => {
  if (isVaultPasskeyFallback(error)) return 'browser_fallback';
  const code = isRecord(error) && typeof error.code === 'string' ? error.code : undefined;
  return (code && SANDBOX_REASONS[code]) || 'failed';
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

const serverFailureOutcome = (
  code: string | undefined,
  message: string | undefined,
): { ok: false; reason: StandardRevealFailure; message?: string } => {
  const knownReason = code ? SERVER_REASONS[code] : undefined;
  if (knownReason) {
    return {
      ok: false,
      reason: knownReason,
      ...(message && message.trim() ? { message: message.trim() } : {}),
    };
  }
  return { ok: false, reason: 'failed' };
};

type StandardRevealApi = {
  createVaultStandardRevealChallenge: (
    name: string,
    payload: { recipient_public_key: string; fields?: string[] },
  ) => Promise<{ ok: boolean; context?: StandardRevealContext; code?: string; message?: string }>;
  completeVaultStandardReveal: (
    name: string,
    payload: {
      context: StandardRevealContext;
      recipient_public_key: string;
      authorization: {
        kind: 'webauthn';
        challenge_id: string;
        factor_id: string;
        assertion: StandardRevealResult['assertion'];
      };
    },
  ) => Promise<{
    ok: boolean;
    request_id?: string;
    secret?: string;
    default_field?: string;
    items?: Array<{ field: string; name: string; blind_box: BlindBox }>;
    code?: string;
    message?: string;
  }>;
};

type StandardRevealSandbox = {
  authorizeStandardReveal: (
    payload: { context: StandardRevealContext },
    authorizationWindow?: string,
  ) => Promise<StandardRevealResult>;
};

export async function revealStandardSecret(
  api: StandardRevealApi,
  getSandbox: () => Promise<StandardRevealSandbox>,
  secretName: string,
  authorizationWindow: string | undefined,
): Promise<StandardRevealOutcome> {
  if (!authorizationWindow) return { ok: false, reason: refusedWindowReason() };

  const keypair = await generateStandardRevealKeypair();
  try {
    const challenge = await api
      .createVaultStandardRevealChallenge(secretName, { recipient_public_key: keypair.publicKeyB64 })
      .catch((error) => ({ ok: false as const, code: errorCode(error), message: errorText(error) }));
    if (!challenge.ok || !challenge.context) {
      return serverFailureOutcome(challenge.code, challenge.message);
    }
    const context = challenge.context;
    if (
      context.v !== 1 ||
      context.purpose !== 'vault-standard-reveal' ||
      typeof context.challengeId !== 'string' ||
      context.challengeId.length === 0 ||
      !context.target ||
      context.target.name !== secretName ||
      !Array.isArray(context.target.fields) ||
      context.target.fields.length === 0 ||
      context.recipientPublicKeySha256 !== keypair.publicKeySha256
    ) {
      return { ok: false, reason: 'failed' };
    }
    const expectedFields = new Set(context.target.fields);
    if (expectedFields.size !== context.target.fields.length) {
      return { ok: false, reason: 'failed' };
    }

    let result: StandardRevealResult;
    try {
      const sandbox = await getSandbox();
      result = await sandbox.authorizeStandardReveal({ context }, authorizationWindow);
    } catch (error) {
      return { ok: false, reason: standardRevealFailureFromSandbox(error) };
    }

    const factorId = factorForStandardRevealAssertion(context, result.assertion.rawId);
    if (!factorId) return { ok: false, reason: 'failed' };

    const done = await api
      .completeVaultStandardReveal(secretName, {
        context,
        recipient_public_key: keypair.publicKeyB64,
        authorization: {
          kind: 'webauthn',
          challenge_id: result.challengeId,
          factor_id: factorId,
          assertion: result.assertion,
        },
      })
      .catch((error) => ({
        ok: false as const,
        code: errorCode(error),
        message: errorText(error),
        items: undefined,
        request_id: undefined,
        secret: undefined,
        default_field: undefined,
      }));

    if (
      !done.ok ||
      done.request_id !== context.challengeId ||
      done.secret !== context.target.name ||
      typeof done.default_field !== 'string' ||
      done.default_field.length === 0 ||
      !Array.isArray(done.items) ||
      done.items.length !== expectedFields.size
    ) {
      return serverFailureOutcome(done.code, done.message);
    }

    const seenFields = new Set<string>();
    const revealed: RevealedStandardField[] = [];
    for (const item of done.items) {
      if (
        !expectedFields.has(item.field) ||
        seenFields.has(item.field) ||
        item.name !== vaultRecordName(context.target.name, item.field, done.default_field)
      ) {
        return { ok: false, reason: 'failed' };
      }
      seenFields.add(item.field);
      const value = await keypair.open(item.blind_box, context.challengeId, item.name);
      revealed.push({ field: item.field, name: item.name, value });
    }
    return {
      ok: true,
      secret: context.target.name,
      defaultField: done.default_field,
      items: revealed,
    };
  } catch (error) {
    if (errorCode(error) === 'non_utf8_value') {
      return { ok: false, reason: 'binary_value' };
    }
    return { ok: false, reason: 'failed' };
  } finally {
    keypair.destroy();
  }
}
