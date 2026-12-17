// Wire contract for 1-for-1 Protected Vault Passkey replacement on sandbox.avibe.bot.
import type { VaultWebAuthnSerializedCredential } from '@/context/ApiContext';

export const PASSKEY_ROTATE_AUTHORIZE_OP = 'authorizePasskeyRotate' as const;
export const PASSKEY_ROTATE_CREATE_OP = 'createReplacementPasskey' as const;
export const PASSKEY_ROTATE_VERIFY_OP = 'verifyReplacementPasskey' as const;
export const PASSKEY_ROTATE_CANCEL_OP = 'cancelPasskeyRotate' as const;

export const PASSKEY_ROTATE_OPS = [
  PASSKEY_ROTATE_AUTHORIZE_OP,
  PASSKEY_ROTATE_CREATE_OP,
  PASSKEY_ROTATE_VERIFY_OP,
  PASSKEY_ROTATE_CANCEL_OP,
] as const;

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
  factor: PasskeyRotateFactor;
};

export type PasskeyRotateSampleRecord = {
  name: string;
  ciphertext: string;
  nonce: string;
  wrap_meta: string;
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
};

export type PasskeyRotateVerifyResult = {
  rotationId: string;
  challengeId: string;
  assertion: PasskeyRotateSerializedAssertion;
  tag2: string;
};

const BASE64URL = /^[A-Za-z0-9_-]+$/;
const BASE64 = /^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/;
const SHA256_HEX = /^[0-9a-f]{64}$/;
const RECORD_ONLY_FIELDS = ['scheme', 'record_meta', 'dek_nonce', 'wrapped_dek'] as const;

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

export function parsePasskeyRotateAuthorizeResult(
  value: unknown,
  context: Pick<PasskeyRotateAuthorizeContext, 'rotationId' | 'challengeId'>,
): PasskeyRotateAuthorizeResult | null {
  if (!isRecord(value) || !exactKeys(value, ['rotationId', 'challengeId', 'assertion'])) return null;
  if (value.rotationId !== context.rotationId || value.challengeId !== context.challengeId) return null;
  if (!isSerializedAssertion(value.assertion)) return null;
  return value as PasskeyRotateAuthorizeResult;
}

export function parsePasskeyRotateCreateResult(
  value: unknown,
  expectedRotationId: string,
): PasskeyRotateCreateResult | null {
  if (!isRecord(value) || !exactKeys(value, ['rotationId', 'newWrapMeta', 'registration', 'tag1'])) return null;
  if (value.rotationId !== expectedRotationId) return null;
  if (typeof value.newWrapMeta !== 'string' || !value.newWrapMeta) return null;
  if (!isRegistration(value.registration)) return null;
  if (typeof value.tag1 !== 'string' || !SHA256_HEX.test(value.tag1)) return null;
  return value as PasskeyRotateCreateResult;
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
