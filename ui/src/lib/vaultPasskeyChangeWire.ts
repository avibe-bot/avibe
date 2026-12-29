// Wire contract for Protected Vault Passkey management (1-for-1 replace, add 2nd passkey,
// and halfway 2 -> 1 revoke) on sandbox.avibe.bot.
import type { VaultWebAuthnSerializedCredential } from '@/context/ApiContext';

export const PASSKEY_ROTATE_AUTHORIZE_OP = 'authorizePasskeyRotate' as const;
export const PASSKEY_ROTATE_CREATE_OP = 'createReplacementPasskey' as const;
export const PASSKEY_ROTATE_VERIFY_OP = 'verifyReplacementPasskey' as const;
export const PASSKEY_ROTATE_CANCEL_OP = 'cancelPasskeyRotate' as const;
export const PASSKEY_ROTATE_REVOKE_OP = 'revokePasskeyRotate' as const;
export const PASSKEY_ROTATE_RESOLVE_EXPIRED_OP = 'resolvePasskeyRotateExpired' as const;

export type PasskeyRotateExpiredOutcome = 'unchanged' | 'unchanged-made' | 'unknown';
export type PasskeyRotateExpiredFlow = 'add' | 'replace';

/** Display hints passed to `vault-sandbox#72` so the single security window names each passkey accurately. */
export type PasskeyRotateUiKeyInfo = {
  providerId?: string | null;
  createdAt?: string;
};

export type PasskeyRotateUiContext = {
  firstKey?: PasskeyRotateUiKeyInfo;
  targetKey?: PasskeyRotateUiKeyInfo;
  otherKey?: PasskeyRotateUiKeyInfo | null;
  newProviderId?: string | null;
};

// Keep the original 4-op set unchanged so older pinned sandboxes remain compatible for 1-key rotation.
// `revokePasskeyRotate` is checked separately via `supportsPasskeyRevoke()`.
export const PASSKEY_ROTATE_OPS = [
  PASSKEY_ROTATE_AUTHORIZE_OP,
  PASSKEY_ROTATE_CREATE_OP,
  PASSKEY_ROTATE_VERIFY_OP,
  PASSKEY_ROTATE_CANCEL_OP,
] as const;

export type PasskeyRotateMode = 'add' | 'replace';

export type PasskeyRotateFactor = {
  factorId: string;
  credentialId: string;
};

export type PasskeyRotateDaemonSignature = {
  alg: 'ed25519';
  keyId: string;
  value: string;
};

type PasskeyRotateBaseContext = {
  v: 1;
  mode?: PasskeyRotateMode;
  rotationId: string;
  challengeId: string;
  nonce: string;
  expiresAt: string;
  rpId: string;
  origin: string;
  vaultHost: string;
  protectedCount: number;
  oldRootSha256: string;
  daemonSignature?: PasskeyRotateDaemonSignature;
};

export type PasskeyRotateAuthorizeContext = PasskeyRotateBaseContext & {
  purpose: 'vault-passkey-rotate-authorize';
  factors: PasskeyRotateFactor[];
};

export type PasskeyRotateVerifyContext = PasskeyRotateBaseContext & {
  purpose: 'vault-passkey-rotate-verify';
  serverNonce: string;
  newRootSha256: string;
  rewrappedDigest?: string;
  factor: PasskeyRotateFactor;
};

export type PasskeyRotateRecordInput = {
  record_key: string;
  name: string;
  field: string | null;
  dek_nonce: string;
  wrapped_dek: string;
  record_meta?: Record<string, unknown> | null;
};

export type PasskeyRotateRewrappedRecord = {
  record_key: string;
  name: string;
  field: string | null;
  dek_nonce: string;
  wrapped_dek: string;
};

export type PasskeyRotateRollbackRootMeta = {
  v: 1;
  nonce: string;
  ciphertext: string;
};

export type PasskeyRotateSampleRecord = {
  name: string;
  ciphertext: string;
  nonce: string;
  wrap_meta: string;
};

export type PasskeyRotateRevokeSampleRecord = PasskeyRotateSampleRecord & {
  record_key?: string;
};

export type PasskeyRotateSerializedAssertion = VaultWebAuthnSerializedCredential & {
  type: 'public-key';
  response: {
    clientDataJSON: string;
    authenticatorData: string;
    signature: string;
    userHandle: string | null;
  };
};

export type PasskeyRotateAuthorizeResult = {
  rotationId: string;
  challengeId: string;
  assertion: PasskeyRotateSerializedAssertion;
};

export type PasskeyRotateRegistration = {
  challenge_id: string;
  credential: VaultWebAuthnSerializedCredential & {
    type: 'public-key';
  };
};

export type PasskeyRotateCreateResult = {
  rotationId: string;
  newWrapMeta: string;
  registration: PasskeyRotateRegistration;
  tag1: string;
  rewrappedRecords?: PasskeyRotateRewrappedRecord[];
  rewrappedDigest?: string;
  confirmLegacyNotApple?: boolean;
  confirmUnverifiedStore?: boolean;
  aaguid?: string | null;
  providerId?: string | null;
  independence?: 'verified' | 'unverified';
};

export type PasskeyRotateCreateOrRevokeResult =
  | PasskeyRotateCreateResult
  | { kind: 'revoke-chosen'; rotationId: string }
  | ({ kind: 'revoke' } & PasskeyRotateRevokeResult);

export type PasskeyRotateVerifyResult = {
  rotationId: string;
  challengeId: string;
  assertion: PasskeyRotateSerializedAssertion;
  tag2: string;
};

/**
 * Exact locked snake_case wire result from sandbox `revokePasskeyRotate`,
 * matching `POST /api/vault/passkey/change/revoke` 1:1.
 */
export type PasskeyRotateRevokeResult = {
  rotation_id: string;
  new_wrap_meta: string;
  rewrapped_records: PasskeyRotateRewrappedRecord[];
  rewrapped_digest: string;
  rollback_clear_commitment: string;
  rollback_root_meta?: PasskeyRotateRollbackRootMeta;
};

const BASE64URL = /^[A-Za-z0-9_-]+$/;
const BASE64 = /^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/;
const SHA256_HEX = /^[0-9a-f]{64}$/;
const CANONICAL_AAGUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const RECORD_ONLY_FIELDS = ['scheme', 'record_meta', 'dek_nonce', 'wrapped_dek'] as const;

/** Normalize an optional AAGUID to lowercase canonical UUID; returns `undefined` for null, empty, or malformed values. */
export function normalizeExistingAaguid(value: unknown): string | undefined {
  if (typeof value !== 'string') return undefined;
  const normalized = value.trim().toLowerCase();
  return CANONICAL_AAGUID_RE.test(normalized) ? normalized : undefined;
}

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);

const exactKeys = (value: Record<string, unknown>, keys: readonly string[]): boolean => {
  const own = Object.keys(value).sort();
  return own.length === keys.length && [...keys].sort().every((key, index) => key === own[index]);
};

const isBase64 = (value: unknown): value is string =>
  typeof value === 'string' && value.length > 0 && BASE64.test(value);

function isSerializedAssertion(value: unknown): value is PasskeyRotateSerializedAssertion {
  if (!isRecord(value) || !exactKeys(value, ['id', 'rawId', 'type', 'response'])) return false;
  if (value.type !== 'public-key') return false;
  if (typeof value.id !== 'string' || !BASE64URL.test(value.id) || !isBase64(value.rawId)) return false;
  const response = value.response;
  if (!isRecord(response) || !exactKeys(response, ['clientDataJSON', 'authenticatorData', 'signature', 'userHandle'])) {
    return false;
  }
  if (!isBase64(response.clientDataJSON) || !isBase64(response.authenticatorData) || !isBase64(response.signature)) {
    return false;
  }
  if (response.userHandle !== null && !isBase64(response.userHandle)) return false;
  return true;
}

function isRegistration(value: unknown): value is PasskeyRotateRegistration {
  if (!isRecord(value) || !exactKeys(value, ['challenge_id', 'credential'])) return false;
  if (typeof value.challenge_id !== 'string' || !value.challenge_id) return false;
  const credential = value.credential;
  if (!isRecord(credential) || credential.type !== 'public-key') return false;
  if (typeof credential.id !== 'string' || !credential.id || typeof credential.rawId !== 'string' || !credential.rawId) {
    return false;
  }
  return isRecord(credential.response);
}

function isRewrappedRecord(value: unknown): value is PasskeyRotateRewrappedRecord {
  if (!isRecord(value) || !exactKeys(value, ['record_key', 'name', 'field', 'dek_nonce', 'wrapped_dek'])) {
    return false;
  }
  if (typeof value.record_key !== 'string' || !value.record_key) return false;
  if (typeof value.name !== 'string' || !value.name) return false;
  if (value.field !== null && (typeof value.field !== 'string' || !value.field)) return false;
  return isBase64(value.dek_nonce) && isBase64(value.wrapped_dek);
}

function isRollbackRootMeta(value: unknown): value is PasskeyRotateRollbackRootMeta {
  if (!isRecord(value) || !exactKeys(value, ['v', 'nonce', 'ciphertext'])) return false;
  return value.v === 1 && isBase64(value.nonce) && isBase64(value.ciphertext);
}

export function parsePasskeyRotateAuthorizeResult(
  value: unknown,
  context: Pick<PasskeyRotateAuthorizeContext, 'rotationId' | 'challengeId'>,
): PasskeyRotateAuthorizeResult | null {
  if (!isRecord(value) || !exactKeys(value, ['rotationId', 'challengeId', 'assertion'])) return null;
  if (value.rotationId !== context.rotationId || value.challengeId !== context.challengeId) return null;
  if (!isSerializedAssertion(value.assertion)) return null;
  return value as PasskeyRotateAuthorizeResult;
}

const CREATE_ALLOWED_KEYS = new Set([
  'rotationId',
  'newWrapMeta',
  'registration',
  'tag1',
  'rewrappedRecords',
  'rewrappedDigest',
  'confirmLegacyNotApple',
  'confirmUnverifiedStore',
  'aaguid',
  'providerId',
  'independence',
]);

export function parsePasskeyRotateCreateResult(
  value: unknown,
  expectedRotationId: string,
): PasskeyRotateCreateResult | null {
  if (!isRecord(value)) return null;
  const ownKeys = Object.keys(value);
  if (ownKeys.some((key) => !CREATE_ALLOWED_KEYS.has(key))) return null;
  if (value.rotationId !== expectedRotationId) return null;
  if (typeof value.newWrapMeta !== 'string' || !value.newWrapMeta) return null;
  if (!isRegistration(value.registration)) return null;
  if (typeof value.tag1 !== 'string' || !SHA256_HEX.test(value.tag1)) return null;

  const hasRewrapped = value.rewrappedRecords !== undefined;
  const hasDigest = value.rewrappedDigest !== undefined;
  if (hasRewrapped !== hasDigest) return null;
  if (hasRewrapped) {
    if (!Array.isArray(value.rewrappedRecords) || !value.rewrappedRecords.every(isRewrappedRecord)) return null;
    if (typeof value.rewrappedDigest !== 'string' || !SHA256_HEX.test(value.rewrappedDigest)) return null;
  }
  if (value.confirmLegacyNotApple !== undefined && typeof value.confirmLegacyNotApple !== 'boolean') return null;
  if (value.confirmUnverifiedStore !== undefined && typeof value.confirmUnverifiedStore !== 'boolean') return null;
  if (value.aaguid !== undefined && value.aaguid !== null && typeof value.aaguid !== 'string') return null;
  if (value.providerId !== undefined && value.providerId !== null && typeof value.providerId !== 'string') return null;
  if (value.independence !== undefined && value.independence !== 'verified' && value.independence !== 'unverified') {
    return null;
  }
  return value as PasskeyRotateCreateResult;
}

export function isPasskeyRotateRevokeChosenResult(
  value: PasskeyRotateCreateOrRevokeResult,
): value is { kind: 'revoke-chosen'; rotationId: string } {
  return 'kind' in value && value.kind === 'revoke-chosen';
}

export function isPasskeyRotateRevokeResult(
  value: PasskeyRotateCreateOrRevokeResult,
): value is { kind: 'revoke' } & PasskeyRotateRevokeResult {
  return 'kind' in value && value.kind === 'revoke';
}

export function parsePasskeyRotateCreateOrRevokeResult(
  value: unknown,
  expectedRotationId: string,
): PasskeyRotateCreateOrRevokeResult | null {
  if (
    isRecord(value)
    && exactKeys(value, ['action', 'rotationId'])
    && value.action === 'revoke'
    && value.rotationId === expectedRotationId
  ) {
    return { kind: 'revoke-chosen', rotationId: expectedRotationId };
  }
  const created = parsePasskeyRotateCreateResult(value, expectedRotationId);
  if (created) return created;
  const directRevoke = parsePasskeyRotateRevokeResult(value, expectedRotationId);
  if (directRevoke) return { kind: 'revoke', ...directRevoke };
  if (isRecord(value) && 'revoke' in value) {
    const wrapped = parsePasskeyRotateRevokeResult(value.revoke, expectedRotationId);
    if (wrapped) return { kind: 'revoke', ...wrapped };
  }
  return null;
}

export function parsePasskeyRotateVerifyResult(
  value: unknown,
  context: Pick<PasskeyRotateVerifyContext, 'rotationId' | 'challengeId'>,
): PasskeyRotateVerifyResult | null {
  if (!isRecord(value) || !exactKeys(value, ['rotationId', 'challengeId', 'assertion', 'tag2'])) return null;
  if (value.rotationId !== context.rotationId || value.challengeId !== context.challengeId) return null;
  if (!isSerializedAssertion(value.assertion)) return null;
  if (typeof value.tag2 !== 'string' || !SHA256_HEX.test(value.tag2)) return null;
  return value as PasskeyRotateVerifyResult;
}

const REVOKE_REQUIRED_KEYS = [
  'rotation_id',
  'new_wrap_meta',
  'rewrapped_records',
  'rewrapped_digest',
  'rollback_clear_commitment',
] as const;

export function parsePasskeyRotateRevokeResult(
  value: unknown,
  expectedRotationId: string,
): PasskeyRotateRevokeResult | null {
  if (!isRecord(value)) return null;
  const keys = Object.keys(value);
  const allowed = new Set<string>([...REVOKE_REQUIRED_KEYS, 'rollback_root_meta']);
  if (keys.some((key) => !allowed.has(key))) return null;
  if (REVOKE_REQUIRED_KEYS.some((key) => !(key in value))) return null;
  if (value.rotation_id !== expectedRotationId) return null;
  if (typeof value.new_wrap_meta !== 'string' || !value.new_wrap_meta) return null;
  if (!Array.isArray(value.rewrapped_records) || !value.rewrapped_records.every(isRewrappedRecord)) return null;
  if (typeof value.rewrapped_digest !== 'string' || !SHA256_HEX.test(value.rewrapped_digest)) return null;
  if (typeof value.rollback_clear_commitment !== 'string' || !SHA256_HEX.test(value.rollback_clear_commitment)) {
    return null;
  }
  if (value.rollback_root_meta !== undefined && !isRollbackRootMeta(value.rollback_root_meta)) return null;
  return value as PasskeyRotateRevokeResult;
}

function canonicalJson(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(',')}]`;
  if (value !== null && typeof value === 'object') {
    const entries = Object.entries(value as Record<string, unknown>).sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0));
    return `{${entries.map(([key, item]) => `${JSON.stringify(key)}:${canonicalJson(item)}`).join(',')}}`;
  }
  return JSON.stringify(value);
}

function rootIdentity(wrapMeta: string): string {
  try {
    const parsed = JSON.parse(wrapMeta) as unknown;
    if (!isRecord(parsed)) return wrapMeta;
    const root = { ...parsed };
    for (const key of RECORD_ONLY_FIELDS) delete root[key];
    return canonicalJson(root);
  } catch {
    return wrapMeta;
  }
}

/** Compare two wrap_meta strings by canonical Vault root identity (ignoring key order & record fields). */
export function samePasskeyRootWrapMeta(
  left: string | null | undefined,
  right: string | null | undefined,
): boolean {
  if (!left || !right) return false;
  return left === right || rootIdentity(left) === rootIdentity(right);
}
