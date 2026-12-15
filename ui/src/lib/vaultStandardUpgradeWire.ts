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

export const STANDARD_UPGRADE_KEY_BEGIN_OP = 'beginStandardUpgradeKey' as const;
export const STANDARD_UPGRADE_KEY_AUTHORIZE_OP = 'authorizeStandardUpgradeKey' as const;
export const STANDARD_UPGRADE_KEY_COMPLETE_OP = 'completeStandardUpgradeKey' as const;
export const STANDARD_UPGRADE_KEY_CANCEL_OP = 'cancelStandardUpgradeKey' as const;
export const STANDARD_UPGRADE_KEY_VERIFY_OP = 'verifyStandardUpgradeKey' as const;

export const STANDARD_UPGRADE_KEY_OPS = [
  STANDARD_UPGRADE_KEY_BEGIN_OP,
  STANDARD_UPGRADE_KEY_AUTHORIZE_OP,
  STANDARD_UPGRADE_KEY_COMPLETE_OP,
  STANDARD_UPGRADE_KEY_CANCEL_OP,
  STANDARD_UPGRADE_KEY_VERIFY_OP,
] as const;

export type StandardUpgradeKeyMode = 'keypair-secp256k1' | 'keypair-ed25519' | 'hd-seed';

export type StandardUpgradeKeyTarget =
  | {
      secretId: string;
      name: string;
      mode: 'keypair-secp256k1';
      expectedPublicKey: string;
      addresses: { eth: string; btc_legacy: string; btc_segwit: string; btc_taproot: string };
    }
  | {
      secretId: string;
      name: string;
      mode: 'keypair-ed25519';
      expectedPublicKey: string;
      addresses: { solana: string };
    }
  | {
      secretId: string;
      name: string;
      mode: 'hd-seed';
      enabledAccountCount: number;
      expectedAccount0: { evm: string; bitcoin: string; solana: string };
      account0Addresses: { eth: string; btc_taproot: string; solana: string };
    };

export type StandardUpgradeKeyContext = {
  v: 1;
  purpose: 'vault-standard-upgrade-key';
  challengeId: string;
  nonce: string;
  expiresAt: string;
  rpId: string;
  origin: string;
  target: StandardUpgradeKeyTarget;
  recipientPublicKeySha256: string;
  factors: Array<{ factorId: string; credentialId: string }>;
};

export type StandardUpgradeKeyCompleteResult = {
  name: string;
  mode: StandardUpgradeKeyMode;
  envelope: StandardUpgradeSealedEnvelope;
};

export type StandardUpgradeKeyVerifyContext = {
  v: 1;
  purpose: 'vault-standard-upgrade-key-verify';
  verifyChallengeId: string;
  secretId: string;
  name: string;
  mode: StandardUpgradeKeyMode;
  proofNonce: string;
  stagedEnvelopeSha256: string;
  expiresAt: string;
  rpId: string;
  origin: string;
  slots: string[];
  expectedPublicKey?: string;
  expectedAccounts?: Array<{
    account: number;
    evm: string;
    bitcoin: string;
    bitcoin_p2pkh: string;
    bitcoin_p2wpkh: string;
    solana: string;
  }>;
  enabledAccountCount?: number;
};

export type StandardUpgradeKeySignatureScheme =
  | 'ecdsa-secp256k1-recoverable'
  | 'ecdsa-secp256k1-der'
  | 'schnorr-secp256k1-bip341-keypath'
  | 'ed25519';

export type StandardUpgradeKeySignature = {
  scheme?: StandardUpgradeKeySignatureScheme;
  signature: string;
  recovery_id?: number | null;
};

export type StandardUpgradeKeyVerifyResult = {
  verifyChallengeId: string;
  actualEnvelopeSha256: string;
  signatures: Record<string, StandardUpgradeKeySignature>;
};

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
  context: Pick<StandardUpgradeContext, 'challengeId'>,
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

export function parseStandardUpgradeKeyCompleteResult(
  value: unknown,
  expectedName: string,
  expectedMode: StandardUpgradeKeyMode,
): StandardUpgradeKeyCompleteResult | null {
  if (!isRecord(value) || !exactKeys(value, ['name', 'mode', 'envelope'])) return null;
  if (value.name !== expectedName || value.mode !== expectedMode) return null;
  const env = value.envelope;
  if (!isRecord(env) || !exactKeys(env, ['ciphertext', 'nonce', 'wrap_meta'])) return null;
  if (!isBase64(env.ciphertext) || !isBase64(env.nonce) || typeof env.wrap_meta !== 'string' || !env.wrap_meta) {
    return null;
  }
  return value as StandardUpgradeKeyCompleteResult;
}

const HD_VERIFY_SLOT = /^hd:(\d+):(evm|solana|btc:(?:p2pkh|p2wpkh|p2tr))$/;
const HD_ACCOUNT_LIMIT = 20;

export function expectedSchemeForVerifySlot(
  slot: string,
  mode: StandardUpgradeKeyMode,
): StandardUpgradeKeySignatureScheme | null {
  if (mode === 'keypair-secp256k1') {
    if (slot === 'local:secp256k1:ecdsa') return 'ecdsa-secp256k1-recoverable';
    if (slot === 'local:secp256k1:taproot') return 'schnorr-secp256k1-bip341-keypath';
    return null;
  }
  if (mode === 'keypair-ed25519') {
    return slot === 'local:ed25519' ? 'ed25519' : null;
  }
  const match = HD_VERIFY_SLOT.exec(slot);
  if (!match) return null;
  const acct = Number(match[1]);
  if (!Number.isInteger(acct) || acct < 0 || acct >= HD_ACCOUNT_LIMIT || String(acct) !== match[1]) {
    return null;
  }
  const target = match[2];
  if (target === 'evm') return 'ecdsa-secp256k1-recoverable';
  if (target === 'solana') return 'ed25519';
  if (target === 'btc:p2tr') return 'schnorr-secp256k1-bip341-keypath';
  if (target === 'btc:p2pkh' || target === 'btc:p2wpkh') return 'ecdsa-secp256k1-der';
  return null;
}

export function parseStandardUpgradeKeyVerifyResult(
  value: unknown,
  context: StandardUpgradeKeyVerifyContext,
): StandardUpgradeKeyVerifyResult | null {
  if (!isRecord(value) || !exactKeys(value, ['verifyChallengeId', 'actualEnvelopeSha256', 'signatures'])) {
    return null;
  }
  if (
    value.verifyChallengeId !== context.verifyChallengeId ||
    value.actualEnvelopeSha256 !== context.stagedEnvelopeSha256
  ) {
    return null;
  }
  const sigs = value.signatures;
  if (!isRecord(sigs) || !exactKeys(sigs, context.slots)) return null;
  for (const slot of context.slots) {
    const expectedScheme = expectedSchemeForVerifySlot(slot, context.mode);
    if (!expectedScheme) return null;
    const entry = sigs[slot];
    if (!isRecord(entry) || typeof entry.signature !== 'string' || entry.signature.length === 0) return null;
    for (const k of Object.keys(entry)) {
      if (k !== 'signature' && k !== 'recovery_id' && k !== 'scheme') return null;
    }
    if ('scheme' in entry && entry.scheme !== expectedScheme) {
      return null;
    }
    if (expectedScheme === 'ecdsa-secp256k1-recoverable') {
      if (
        typeof entry.recovery_id !== 'number' ||
        !Number.isInteger(entry.recovery_id) ||
        entry.recovery_id < 0 ||
        entry.recovery_id > 3
      ) {
        return null;
      }
    } else if (entry.recovery_id !== undefined && entry.recovery_id !== null) {
      return null;
    }
  }
  return value as StandardUpgradeKeyVerifyResult;
}

export function factorForStandardUpgradeAssertion(
  context: Pick<StandardUpgradeContext, 'factors'>,
  rawId: string,
): string | null {
  const raw = decodeBase64(rawId);
  if (!raw || raw.length === 0) return null;
  const matches = context.factors.filter((factor) => {
    const credential = decodeBase64(factor.credentialId);
    return credential !== null && sameBytes(credential, raw);
  });
  return matches.length === 1 ? matches[0].factorId : null;
}
