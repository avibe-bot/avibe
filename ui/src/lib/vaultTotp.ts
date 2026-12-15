/**
 * Pure WebCrypto RFC 6238 TOTP parser & live preview generator for Vault UI.
 *
 * Used strictly on the creation/edit form BEFORE sealing so the user can verify
 * and click-to-copy the live 6/8-digit code when binding a new 2FA service.
 * Saved TOTP seeds are never decrypted in the Avibe browser UI: Standard codes
 * are computed inside local `avault`, and Protected codes inside `sandbox.avibe.bot`.
 */

export type TotpAlgorithm = 'SHA-1' | 'SHA-256' | 'SHA-512';

export type ParsedTotpSpec = {
  secret: Uint8Array;
  algorithm: TotpAlgorithm;
  algorithmLabel: 'SHA1' | 'SHA256' | 'SHA512';
  digits: 6 | 8;
  period: number;
  issuer: string | null;
  account: string | null;
};

export type TotpCodeResult = {
  code: string;
  period: number;
  remainingSeconds: number;
  expiresAtUnix: number;
};

export const DEFAULT_TOTP_PERIOD_SECS = 30;
export const DEFAULT_TOTP_DIGITS = 6 as const;
export const MAX_TOTP_PERIOD_SECS = 300;
export const MAX_TOTP_SECRET_BYTES = 512;
export const MAX_TOTP_INPUT_BYTES = 4096;

const TOTP_NAME_WORDS = new Set(['totp', 'otp', '2fa', 'mfa']);

/**
 * Whether a secret or field name says it holds a 2FA seed: `totp`, `otp`, `2fa` or `mfa` as a
 * standalone word. Words split on separators, camelCase boundaries and a letter before `2fa`
 * (`stripe2FA`), so `GITHUB_TOTP` and `githubTotp` match while `laptop`, `hotp` and `oauth2_token`
 * do not.
 */
export function isTotpFieldName(name: string): boolean {
  const isWord = (word: string) => TOTP_NAME_WORDS.has(word.toLowerCase());
  return name
    .replace(/([a-zA-Z])(2[fF][aA])(?=$|[^A-Za-z0-9])/g, '$1_$2')
    .split(/[^A-Za-z0-9]+/)
    .some((token) =>
      // A whole token first, so `2FA` is not cut at its digit by the camelCase rule below.
      isWord(token) ||
      token
        .replace(/([a-z0-9])([A-Z])/g, '$1_$2')
        .replace(/([A-Z]+)([A-Z][a-z])/g, '$1_$2')
        .split('_')
        .some(isWord),
    );
}

/** Whether a value starts like a time-based `otpauth://totp/` URI, even while it is still being typed. */
export function isTotpUriValue(raw: string): boolean {
  return raw.trim().toLowerCase().startsWith('otpauth://totp/');
}

function parseAlgorithm(raw: string): { algorithm: TotpAlgorithm; label: 'SHA1' | 'SHA256' | 'SHA512' } {
  const upper = raw.trim().toUpperCase();
  if (upper === 'SHA1' || upper === 'SHA-1') return { algorithm: 'SHA-1', label: 'SHA1' };
  if (upper === 'SHA256' || upper === 'SHA-256') return { algorithm: 'SHA-256', label: 'SHA256' };
  if (upper === 'SHA512' || upper === 'SHA-512') return { algorithm: 'SHA-512', label: 'SHA512' };
  throw new Error('unsupported_algorithm');
}

function decodeBase32Char(code: number): number {
  if (code >= 0x41 && code <= 0x5a) return code - 0x41; // A-Z
  if (code >= 0x61 && code <= 0x7a) return code - 0x61; // a-z
  if (code >= 0x32 && code <= 0x37) return code - 0x32 + 26; // 2-7
  return -1;
}

export function decodeBase32(raw: string): Uint8Array {
  const values: number[] = [];
  let seenPadding = false;
  try {
    for (let i = 0; i < raw.length; i += 1) {
      const code = raw.charCodeAt(i);
      if (code === 0x20 || code === 0x2d || code === 0x09 || code === 0x0d || code === 0x0a) continue;
      if (code === 0x3d) {
        seenPadding = true;
        continue;
      }
      if (seenPadding) throw new Error('invalid_base32');
      const val = decodeBase32Char(code);
      if (val < 0) throw new Error('invalid_base32');
      values.push(val);
    }
    if (values.length === 0) throw new Error('empty_secret');
    const rem = values.length % 8;
    if (rem === 1 || rem === 3 || rem === 6) throw new Error('invalid_base32');
    const expectedBytes = Math.floor((values.length * 5) / 8);
    if (expectedBytes === 0) throw new Error('empty_secret');
    if (expectedBytes > MAX_TOTP_SECRET_BYTES) throw new Error('secret_too_long');

    const out = new Uint8Array(expectedBytes);
    let outLen = 0;
    let buffer = 0;
    let bits = 0;
    for (let i = 0; i < values.length; i += 1) {
      buffer = (buffer << 5) | values[i];
      bits += 5;
      if (bits >= 8) {
        bits -= 8;
        out[outLen++] = (buffer >>> bits) & 0xff;
      }
    }
    return out.subarray(0, outLen);
  } finally {
    values.fill(0);
  }
}

function decodeLabelComponent(raw: string): string {
  try {
    return decodeURIComponent(raw).trim();
  } catch {
    return raw.trim();
  }
}

export function parseTotpInput(raw: string): ParsedTotpSpec {
  if (raw.length > MAX_TOTP_INPUT_BYTES) throw new Error('input_too_long');
  const trimmed = raw.trim();
  if (!trimmed) throw new Error('empty_input');

  if (trimmed.slice(0, 10).toLowerCase() === 'otpauth://') {
    const rest = trimmed.slice(10);
    const qIndex = rest.indexOf('?');
    if (qIndex < 0) throw new Error('invalid_otpauth');
    const pathPart = rest.slice(0, qIndex);
    const slashIndex = pathPart.indexOf('/');
    const kind = (slashIndex >= 0 ? pathPart.slice(0, slashIndex) : pathPart).toLowerCase();
    if (kind !== 'totp') throw new Error('unsupported_otpauth_kind');

    const labelRaw = slashIndex >= 0 ? decodeLabelComponent(pathPart.slice(slashIndex + 1)) : '';
    const hashIndex = rest.indexOf('#', qIndex + 1);
    const query = hashIndex >= 0 ? rest.slice(qIndex + 1, hashIndex) : rest.slice(qIndex + 1);
    const params = new URLSearchParams(query);
    const rawSecret = params.get('secret');
    if (!rawSecret) throw new Error('missing_secret');

    const rawAlg = params.get('algorithm');
    const { algorithm, label: algorithmLabel } = rawAlg && rawAlg.trim()
      ? parseAlgorithm(rawAlg)
      : { algorithm: 'SHA-1' as const, label: 'SHA1' as const };

    let digits: 6 | 8 = DEFAULT_TOTP_DIGITS;
    const rawDigits = params.get('digits');
    if (rawDigits !== null && rawDigits.trim() !== '') {
      const parsedDigits = Number(rawDigits.trim());
      if (parsedDigits !== 6 && parsedDigits !== 8) throw new Error('invalid_digits');
      digits = parsedDigits;
    }

    let period = DEFAULT_TOTP_PERIOD_SECS;
    const rawPeriod = params.get('period');
    if (rawPeriod !== null && rawPeriod.trim() !== '') {
      const parsedPeriod = Number(rawPeriod.trim());
      if (!Number.isInteger(parsedPeriod) || parsedPeriod < 1 || parsedPeriod > MAX_TOTP_PERIOD_SECS) {
        throw new Error('invalid_period');
      }
      period = parsedPeriod;
    }

    let issuer: string | null = params.get('issuer')?.trim() || null;
    let account: string | null = null;
    if (labelRaw) {
      const colonIdx = labelRaw.indexOf(':');
      if (colonIdx >= 0) {
        const labelIssuer = labelRaw.slice(0, colonIdx).trim();
        const labelAccount = labelRaw.slice(colonIdx + 1).trim();
        if (!issuer && labelIssuer) issuer = labelIssuer;
        if (labelAccount) account = labelAccount;
      } else {
        account = labelRaw;
      }
    }

    return {
      secret: decodeBase32(rawSecret),
      algorithm,
      algorithmLabel,
      digits,
      period,
      issuer,
      account,
    };
  }

  return {
    secret: decodeBase32(trimmed),
    algorithm: 'SHA-1',
    algorithmLabel: 'SHA1',
    digits: DEFAULT_TOTP_DIGITS,
    period: DEFAULT_TOTP_PERIOD_SECS,
    issuer: null,
    account: null,
  };
}

export function disposeTotpSpec(spec: ParsedTotpSpec | null | undefined): void {
  spec?.secret.fill(0);
}

export function formatTotpCode(code: string): string {
  const half = Math.floor(code.length / 2);
  return half > 0 ? `${code.slice(0, half)} ${code.slice(half)}` : code;
}

export async function generateTotpAt(spec: ParsedTotpSpec, unixSeconds: number): Promise<TotpCodeResult> {
  if (!Number.isFinite(unixSeconds) || unixSeconds < 0) {
    throw new Error('invalid_timestamp');
  }
  const wholeSeconds = Math.floor(unixSeconds);
  const counter = BigInt(Math.floor(wholeSeconds / spec.period));
  const counterBuf = new ArrayBuffer(8);
  new DataView(counterBuf).setBigUint64(0, counter, false);

  const keyBytes = new Uint8Array(spec.secret.byteLength);
  keyBytes.set(spec.secret);
  let macBytes: Uint8Array | undefined;
  try {
    const key = await crypto.subtle.importKey(
      'raw',
      keyBytes,
      { name: 'HMAC', hash: { name: spec.algorithm } },
      false,
      ['sign'],
    );
    const sig = await crypto.subtle.sign('HMAC', key, counterBuf);
    macBytes = new Uint8Array(sig);
    const offset = macBytes[macBytes.length - 1] & 0x0f;
    const binary =
      ((macBytes[offset] & 0x7f) << 24) |
      ((macBytes[offset + 1] & 0xff) << 16) |
      ((macBytes[offset + 2] & 0xff) << 8) |
      (macBytes[offset + 3] & 0xff);
    const code = String((binary >>> 0) % (10 ** spec.digits)).padStart(spec.digits, '0');
    const remainingSeconds = spec.period - (wholeSeconds % spec.period);
    return {
      code,
      period: spec.period,
      remainingSeconds,
      expiresAtUnix: wholeSeconds + remainingSeconds,
    };
  } finally {
    keyBytes.fill(0);
    macBytes?.fill(0);
  }
}

type BarcodeDetectorLike = {
  detect: (source: ImageBitmapSource) => Promise<Array<{ rawValue?: string }>>;
};
type BarcodeDetectorCtor = new (opts?: { formats?: string[] }) => BarcodeDetectorLike;

export function supportsBrowserQrDecode(): boolean {
  return typeof (globalThis as { BarcodeDetector?: BarcodeDetectorCtor }).BarcodeDetector === 'function';
}

export async function decodeQrImageToTotpText(file: File): Promise<string> {
  const Ctor = (globalThis as { BarcodeDetector?: BarcodeDetectorCtor }).BarcodeDetector;
  if (typeof Ctor !== 'function') {
    throw new Error('qr_scanner_unsupported');
  }
  const bitmap = await createImageBitmap(file);
  try {
    const detector = new Ctor({ formats: ['qr_code'] });
    const detected = await detector.detect(bitmap);
    const match = detected.find((item) => typeof item.rawValue === 'string' && item.rawValue.trim().length > 0);
    if (!match?.rawValue) {
      throw new Error('qr_not_found');
    }
    return match.rawValue.trim();
  } finally {
    bitmap.close();
  }
}
