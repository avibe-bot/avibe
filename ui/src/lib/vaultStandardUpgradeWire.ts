// Wire contract for one-way Standard -> Protected Vault conversion on sandbox.avibe.bot.
import type { VaultWebAuthnSerializedCredential } from '@/context/ApiContext';
import type { BlindBox } from './vaultCrypto';

export const STANDARD_UPGRADE_BEGIN_OP = 'beginStandardUpgrade' as const;
export const STANDARD_UPGRADE_AUTHORIZE_OP = 'authorizeStandardUpgrade' as const;
export const STANDARD_UPGRADE_COMPLETE_OP = 'completeStandardUpgrade' as const;
export const STANDARD_UPGRADE_CANCEL_OP = 'cancelStandardUpgrade' as const;

export const STANDARD_UPGRADE_OPS = [
  STANDARD_UPGRADE_BEGIN_OP,
  STANDARD_UPGRADE_AUTHORIZE_OP,
  STANDARD_UPGRADE_COMPLETE_OP,
  STANDARD_UPGRADE_CANCEL_OP,
] as const;

export type StandardUpgradeContext = {
  v: 1;
  purpose: 'vault-standard-upgrade';
  challengeId: string;
  nonce: string;
  expiresAt: string;
  rpId: string;
  origin: string;
  target: {
    secretId: string;
    name: string;
    fields: string[];
  };
  recipientPublicKeySha256: string;
  factors: Array<{ factorId: string; credentialId: string }>;
};

export type StandardUpgradeSessionBegin = {
  upgradeSessionId: string;
  recipientPublicKey: string;
  recipientPublicKeySha256: string;
};

export type StandardUpgradeAuthorizeResult = {
  challengeId: string;
  assertion: VaultWebAuthnSerializedCredential & {
    type: 'public-key';
    response: { clientDataJSON: string; authenticatorData: string; signature: string; userHandle: string | null };
  };
};

export type StandardUpgradeBlindBoxItem = {
  field: string;
  name: string;
  blindBox: BlindBox;
};

export type StandardUpgradeSealedEnvelope = {
  ciphertext: string;
  nonce: string;
  wrap_meta: string;
};

export type StandardUpgradeSealedItem = {
  field: string;
  name: string;
  envelope: StandardUpgradeSealedEnvelope;
};

export type StandardUpgradeCompleteResult = {
  envelopes: StandardUpgradeSealedItem[];
};

const BASE64URL = /^[A-Za-z0-9_-]+$/;
const BASE64 = /^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/;
const SHA256_HEX = /^[0-9a-f]{64}$/;
const SESSION_ID = /^[A-Za-z0-9_-]{8,80}$/;

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);

const exactKeys = (value: Record<string, unknown>, keys: readonly string[]) => {
  const own = Object.keys(value).sort();
  return own.length === keys.length && [...keys].sort().every((key, index) => key === own[index]);
};

const isBase64 = (value: unknown): value is string =>
  typeof value === 'string' && value.length > 0 && BASE64.test(value);

export function parseStandardUpgradeSessionBegin(value: unknown): StandardUpgradeSessionBegin | null {
  if (!isRecord(value) || !exactKeys(value, ['upgradeSessionId', 'recipientPublicKey', 'recipientPublicKeySha256'])) {
    return null;
  }
  if (
    typeof value.upgradeSessionId !== 'string' ||
    !SESSION_ID.test(value.upgradeSessionId) ||
    !isBase64(value.recipientPublicKey) ||
    typeof value.recipientPublicKeySha256 !== 'string' ||
    !SHA256_HEX.test(value.recipientPublicKeySha256)
  ) {
    return null;
  }
  return value as StandardUpgradeSessionBegin;
}

export function parseStandardUpgradeAuthorizeResult(
  value: unknown,
  context: StandardUpgradeContext,
): StandardUpgradeAuthorizeResult | null {
  if (!isRecord(value) || !exactKeys(value, ['challengeId', 'assertion'])) return null;
  if (value.challengeId !== context.challengeId) return null;
  const assertion = value.assertion;
  if (!isRecord(assertion) || !exactKeys(assertion, ['id', 'rawId', 'type', 'response'])) return null;
  if (assertion.type !== 'public-key') return null;
  if (typeof assertion.id !== 'string' || !BASE64URL.test(assertion.id) || !isBase64(assertion.rawId)) return null;
  const response = assertion.response;
  if (!isRecord(response) || !exactKeys(response, ['clientDataJSON', 'authenticatorData', 'signature', 'userHandle'])) {
    return null;
  }
  if (!isBase64(response.clientDataJSON) || !isBase64(response.authenticatorData) || !isBase64(response.signature)) {
    return null;
  }
  if (response.userHandle !== null && !isBase64(response.userHandle)) return null;
  return value as StandardUpgradeAuthorizeResult;
}

export function parseStandardUpgradeCompleteResult(
  value: unknown,
  expectedCount: number,
): StandardUpgradeCompleteResult | null {
  if (!isRecord(value) || !exactKeys(value, ['envelopes']) || !Array.isArray(value.envelopes)) return null;
  if (value.envelopes.length !== expectedCount || expectedCount < 1) return null;
  for (const item of value.envelopes) {
    if (!isRecord(item) || !exactKeys(item, ['field', 'name', 'envelope'])) return null;
    if (typeof item.field !== 'string' || !item.field || typeof item.name !== 'string' || !item.name) return null;
    const env = item.envelope;
    if (!isRecord(env) || !exactKeys(env, ['ciphertext', 'nonce', 'wrap_meta'])) return null;
    if (!isBase64(env.ciphertext) || !isBase64(env.nonce) || typeof env.wrap_meta !== 'string' || !env.wrap_meta) {
      return null;
    }
  }
  return value as StandardUpgradeCompleteResult;
}

const decodeBase64 = (value: string): Uint8Array | null => {
  if (!BASE64.test(value)) return null;
  try {
    return Uint8Array.from(atob(value), (char) => char.charCodeAt(0));
  } catch {
    return null;
  }
};

const sameBytes = (a: Uint8Array, b: Uint8Array) =>
  a.length === b.length && a.every((byte, index) => byte === b[index]);

export function factorForStandardUpgradeAssertion(context: StandardUpgradeContext, rawId: string): string | null {
  const raw = decodeBase64(rawId);
  if (!raw || raw.length === 0) return null;
  const matches = context.factors.filter((factor) => {
    const credential = decodeBase64(factor.credentialId);
    return credential !== null && sameBytes(credential, raw);
  });
  return matches.length === 1 ? matches[0].factorId : null;
}
