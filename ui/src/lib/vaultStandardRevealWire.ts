// Wire contract for Standard-tier owner view & copy authorization on sandbox.avibe.bot.
import type { VaultWebAuthnSerializedCredential } from '@/context/ApiContext';

/** Sandbox operation name; offered only when the pinned build advertises it in capabilities. */
export const STANDARD_REVEAL_OP = 'authorizeStandardReveal' as const;

export type StandardRevealContext = {
  v: 1;
  purpose: 'vault-standard-reveal';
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

export type StandardRevealResult = {
  challengeId: string;
  assertion: VaultWebAuthnSerializedCredential & {
    type: 'public-key';
    response: { clientDataJSON: string; authenticatorData: string; signature: string; userHandle: string | null };
  };
};

const BASE64URL = /^[A-Za-z0-9_-]+$/;
const BASE64 = /^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/;

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);

const exactKeys = (value: Record<string, unknown>, keys: readonly string[]) => {
  const own = Object.keys(value).sort();
  return own.length === keys.length && [...keys].sort().every((key, index) => key === own[index]);
};

const isBase64 = (value: unknown): value is string => typeof value === 'string' && value.length > 0 && BASE64.test(value);

export function parseStandardRevealResult(value: unknown, context: StandardRevealContext): StandardRevealResult | null {
  if (!isRecord(value) || !exactKeys(value, ['challengeId', 'assertion'])) return null;
  if (value.challengeId !== context.challengeId) return null;
  const assertion = value.assertion;
  if (!isRecord(assertion) || !exactKeys(assertion, ['id', 'rawId', 'type', 'response'])) return null;
  if (assertion.type !== 'public-key') return null;
  if (typeof assertion.id !== 'string' || !BASE64URL.test(assertion.id) || !isBase64(assertion.rawId)) return null;
  const response = assertion.response;
  if (!isRecord(response) || !exactKeys(response, ['clientDataJSON', 'authenticatorData', 'signature', 'userHandle'])) return null;
  if (!isBase64(response.clientDataJSON) || !isBase64(response.authenticatorData) || !isBase64(response.signature)) return null;
  if (response.userHandle !== null && !isBase64(response.userHandle)) return null;
  return value as StandardRevealResult;
}

const decodeBase64 = (value: string): Uint8Array | null => {
  if (!BASE64.test(value)) return null;
  try {
    return Uint8Array.from(atob(value), (char) => char.charCodeAt(0));
  } catch {
    return null;
  }
};

const sameBytes = (a: Uint8Array, b: Uint8Array) => a.length === b.length && a.every((byte, index) => byte === b[index]);

export function factorForStandardRevealAssertion(context: StandardRevealContext, rawId: string): string | null {
  const raw = decodeBase64(rawId);
  if (!raw || raw.length === 0) return null;
  const matches = context.factors.filter((factor) => {
    const credential = decodeBase64(factor.credentialId);
    return credential !== null && sameBytes(credential, raw);
  });
  return matches.length === 1 ? matches[0].factorId : null;
}
