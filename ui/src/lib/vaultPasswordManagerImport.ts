/**
 * Pure browser-side password manager import parser and security normalization layer
 * for 1Password (`.1pux`, `.csv`) and Bitwarden (`.json`, `.csv`).
 *
 * Security & product invariants:
 * - Pure in-memory parsing with zero network calls; values never leave the browser unsealed.
 * - `notes` and `url` (all URIs) are always sealed as encrypted fields, never plaintext `description`.
 * - `description` is strictly `null` and `policy` is strictly `null` (never derives `allowed_hosts`).
 * - Tags normalize whitespace to `-`, lowercase/clean, deduplicate, and strictly strip/block
 *   any `skill:` prefix (case-insensitive, including nested `skill:skill:foo`).
 * - TOTP candidates are validated with `parseTotpInput` and immediately disposed via `disposeTotpSpec`.
 *   Unsupported schemes (`steam://`, `otpauth://hotp/...`, malformed) fall back to regular encrypted `'secret'`.
 * - A name the Vault already has is never overwritten: `resolveImportConflicts` marks it and gives the
 *   next free name (`_2`, `_3`, ...), under which the item comes in only if the person takes it anyway.
 * - An item that cannot be imported is always reported in `skipped[]`. The one exception is an item
 *   deleted in its source: nobody expects it back, so it is left out and not counted in `totalCount`.
 *   An archived item is not deleted: it is listed like any other and carries the tag `archived`.
 * - Of an item that comes in, no field with content is lost without a word: it is imported, or the item
 *   says so (`passkey_skipped`; `fields_unread` with the labels in `unreadFields`, for an attachment or a
 *   kind of value this reader does not know). Only a pointer to another item or field is passed over.
 *   An item that holds nothing but such content is skipped with the reason `fields_unread` and the same
 *   labels; `empty` is said only of what is empty.
 * - An SSH key is an ordinary item with the fields `private_key`, `public_key` and `fingerprint`; a
 *   payment card is one with `number`, `expiry`, `cvv` and `holder`.
 * - Every kind of item that has fields comes in as an ordinary item (a wireless router, an email account,
 *   a bank account, an identity, a kind not known yet). Only a crypto wallet stays out for its own road,
 *   and what has nothing but an attached file, which `fields_unread` says.
 * - A secret's name is not sealed. It comes from the item's title; only when the title has no Latin
 *   letter or digit does it come from the main part of the site's domain (`aliyun` of
 *   `signin.aliyun.com`), never from a subdomain, a path or a query.
 * - There is no limit to how many items one import takes; the caller saves them one by one.
 */

import Papa from 'papaparse';

import { MAX_VAULT_FIELDS, VAULT_FIELD_PATTERN } from './vaultFields';
import type { NameIssue } from './vaultNameCheck';
import { disposeTotpSpec, isTotpFieldName, isTotpUriValue, parseTotpInput, type ParsedTotpSpec } from './vaultTotp';
import {
  extractZipTextEntry,
  MAX_IMPORT_FILE_BYTES,
  MAX_UNCOMPRESSED_EXPORT_BYTES,
  VaultZipError,
} from './vaultZip';

export { MAX_IMPORT_FILE_BYTES, MAX_UNCOMPRESSED_EXPORT_BYTES };

const MAX_FIELD_NAME_LEN = 64;
const MAX_SECRET_NAME_BASE_LEN = 64;
const MAX_TAG_LEN = 64;

export type PasswordManagerSourceFormat =
  | 'onepassword_1pux'
  | 'onepassword_csv'
  | 'bitwarden_json'
  | 'bitwarden_csv';

/** The tag that marks where an import came from, so the batch can be found again in the Vault. */
export type ImportSourceTag = '1password' | 'bitwarden';

export type ImportCategory =
  | 'login'
  | 'secure_note'
  | 'password'
  | 'database'
  | 'server'
  | 'api_credential'
  | 'ssh_key'
  | 'payment_card'
  /** Any other kind: its fields come in as they are. */
  | 'other';

export type ImportFieldType = 'secret' | 'totp';

export type ImportSkipReason =
  | 'dedicated_key_flow'
  | 'unsupported_category'
  /** It holds something, and nothing of it can be read here: `unreadFields` says what. */
  | 'fields_unread'
  | 'empty';

export type ImportItemWarning =
  | 'passkey_skipped'
  | 'fields_truncated'
  | 'fields_unread'
  | 'totp_fallback';

export type ImportParseErrorCode =
  | 'file_too_large'
  | 'unsupported_file_type'
  | 'invalid_utf8'
  | 'corrupt_archive'
  | 'missing_export_data'
  | 'archive_too_large'
  | 'encrypted_export'
  | 'invalid_json'
  | 'unrecognized_csv'
  | 'malformed_csv'
  | 'empty_export'
  | 'browser_unsupported';

export class PasswordManagerImportError extends Error {
  readonly code: ImportParseErrorCode;

  constructor(code: ImportParseErrorCode, message: string) {
    super(message);
    this.name = 'PasswordManagerImportError';
    this.code = code;
  }
}

export type ParsedImportField = {
  /** Validated lowercase Vault field name (`^[a-z][a-z0-9_]{0,63}$`). */
  fieldName: string;
  /** Original field label/key from the source export. */
  sourceLabel: string;
  /**
   * Raw parsed value held strictly in browser memory until sealed or disposed. There is no masked
   * preview beside it: the review lists field names only, and a password is too short to show its ends.
   */
  value: string;
  /** `'totp'` when verified as RFC 6238 TOTP; otherwise `'secret'`. */
  fieldType: ImportFieldType;
  /** Reason a TOTP candidate was kept as a regular encrypted `'secret'` instead of `'totp'`. */
  totpFallbackReason?: string;
};

export type ParsedImportItem = {
  id: string;
  title: string;
  suggestedName: string;
  category: ImportCategory;
  sourceCategory: string;
  sourceVault?: string;
  /** Strictly `null`: notes and URLs are always encrypted fields, never plaintext description. */
  description: null;
  /** Strictly `null`: `allowed_hosts` is never populated from imported URLs. */
  policy: null;
  tags: string[];
  fields: ParsedImportField[];
  defaultField: string;
  fieldTypes: Record<string, 'totp'>;
  truncatedFieldCount: number;
  /**
   * The source's labels of fields that hold something and were not imported: an attachment, or a kind of
   * value this reader does not know. Labels only, never the content.
   */
  unreadFields: string[];
  warnings: ImportItemWarning[];
};

export type SkippedImportItem = {
  title: string;
  sourceCategory: string;
  reason: ImportSkipReason;
  /** As on a `ParsedImportItem`: labels of fields that hold something and did not come in. */
  unreadFields?: string[];
  sourceVault?: string;
};

export type ParsedPasswordManagerImport = {
  format: PasswordManagerSourceFormat;
  items: ParsedImportItem[];
  skipped: SkippedImportItem[];
  /** `items` and `skipped` together. Items deleted in the source are not among them. */
  totalCount: number;
  /** The tag every item of this import is saved with (see `importedItemTags`). */
  sourceTag: ImportSourceTag;
};

export type ImportConflictResolution = {
  itemId: string;
  /** The name the person sees for the item. */
  originalName: string;
  /** The name it is saved under: `originalName`, or the next free `_2`, `_3`, ... when that is taken. */
  resolvedName: string;
  /** Why `originalName` is taken, or `null` when it is free. */
  conflict: NameIssue | null;
};

export type ImportFileLike = {
  name: string;
  size?: number;
  arrayBuffer: () => Promise<ArrayBuffer>;
};

type CategoryResolution =
  | { kind: 'import'; category: ImportCategory; sourceCategory: string }
  | { kind: 'skip'; reason: 'dedicated_key_flow' | 'unsupported_category'; sourceCategory: string };

type RawFieldCandidate = {
  rawKey: string;
  sourceLabel: string;
  value: string;
  explicitTotp?: boolean;
  coreField?: boolean;
};

const CATEGORY_FALLBACK_NAMES: Record<ImportCategory, string> = {
  ssh_key: 'IMPORTED_SSH_KEY',
  payment_card: 'IMPORTED_CARD',
  other: 'IMPORTED_ITEM',
  login: 'IMPORTED_LOGIN',
  secure_note: 'IMPORTED_NOTE',
  password: 'IMPORTED_PASSWORD',
  database: 'IMPORTED_DATABASE',
  server: 'IMPORTED_SERVER',
  api_credential: 'IMPORTED_API_CREDENTIAL',
};

const GENERIC_TOTP_TITLES = new Set([
  '',
  'totp',
  'otp',
  'otpauth',
  'one-time password',
  'one_time_password',
  'one time password',
  'onetimepassword',
  '2fa',
  'mfa',
]);

const CANONICAL_1PUX_SECTION_IDS = new Set([
  'username',
  'password',
  'credential',
  'hostname',
  'server',
  'database',
  'port',
]);

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function asNonEmptyString(value: unknown): string | null {
  return typeof value === 'string' && value.length > 0 ? value : null;
}

function asTrimmedString(value: unknown): string {
  return typeof value === 'string' ? value.trim() : '';
}

function stripUtf8Bom(text: string): string {
  return text.startsWith('\uFEFF') ? text.slice(1) : text;
}

function decodeStrictUtf8(bytes: Uint8Array): string {
  try {
    return new TextDecoder('utf-8', { fatal: true }).decode(bytes);
  } catch {
    throw new PasswordManagerImportError('invalid_utf8', 'File is not valid UTF-8 text.');
  }
}

function stripNonWhitespaceControlChars(raw: string): string {
  let out = '';
  for (let i = 0; i < raw.length; i += 1) {
    const code = raw.charCodeAt(i);
    const isWhitespaceControl = code === 0x09 || code === 0x0a || code === 0x0d;
    if ((code < 0x20 && !isWhitespaceControl) || code === 0x7f) continue;
    out += raw[i];
  }
  return out;
}

/**
 * Normalize an untrusted tag from an external password manager export:
 * - Strips non-whitespace control chars, collapses whitespace to `-`, lowercases, trims hyphens.
 * - Strictly strips/blocks any `skill:` prefix (case-insensitive, including nested
 *   `skill:skill:foo` or whitespace/hyphen variants) so an export can never silently
 *   bind an Agent skill.
 */
export function normalizeImportTag(raw: string): string | null {
  let value = stripNonWhitespaceControlChars(raw).trim();
  if (!value) return null;

  let prev: string;
  do {
    prev = value;
    value = value.replace(/^skill[\s-]*:/i, '').trim();
  } while (value !== prev);

  value = value
    .toLowerCase()
    .replace(/\s+/g, '-')
    .replace(/-{2,}/g, '-')
    .replace(/^-+|-+$/g, '');

  do {
    prev = value;
    value = value.replace(/^skill-*:/i, '').replace(/^-+|-+$/g, '');
  } while (value !== prev);

  if (value.length > MAX_TAG_LEN) {
    value = value.slice(0, MAX_TAG_LEN).replace(/-+$/g, '');
  }

  if (!value || /\s/.test(value) || /^skill:/i.test(value)) {
    return null;
  }
  return value;
}

export function normalizeImportTags(rawTags: readonly string[]): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const raw of rawTags) {
    if (typeof raw !== 'string') continue;
    const normalized = normalizeImportTag(raw);
    if (!normalized || seen.has(normalized)) continue;
    seen.add(normalized);
    out.push(normalized);
  }
  return out;
}

/** Normalize an arbitrary field label/key into a unique Vault field name (`^[a-z][a-z0-9_]{0,63}$`). */
function normalizeImportFieldName(rawKey: string, used: ReadonlySet<string>): string {
  const ascii = rawKey
    .normalize('NFKD')
    .replace(/[\u0300-\u036f]/g, '')
    .trim()
    .toLowerCase();
  let candidate = ascii
    .replace(/[^a-z0-9_]+/g, '_')
    .replace(/^_+/, '')
    .replace(/_+$/, '');
  if (!candidate || !/^[a-z]/.test(candidate)) {
    candidate = `f_${candidate || 'field'}`;
  }
  candidate = candidate.slice(0, MAX_FIELD_NAME_LEN).replace(/_+$/, '') || 'f_field';
  let unique = candidate;
  let suffix = 2;
  while (used.has(unique) || !VAULT_FIELD_PATTERN.test(unique)) {
    const tail = `_${suffix}`;
    suffix += 1;
    const stem = candidate.slice(0, MAX_FIELD_NAME_LEN - tail.length).replace(/_+$/, '') || 'f';
    unique = `${stem}${tail}`;
  }
  return unique;
}

/** Second-level labels that are part of a public suffix under a two-letter country code (`example.co.uk`). */
const COUNTRY_SECOND_LEVEL_LABELS = new Set(['co', 'com', 'net', 'org', 'gov', 'edu', 'ac', 'or', 'ne', 'go']);

/**
 * The main part of a web address's domain, as a name stem: `ALIYUN` for `https://signin.aliyun.com/a?b`.
 * A secret's name is not sealed while the address is, so this is the one word of the address that may
 * show, and only for an item whose title gives no name. Subdomains, paths, queries, ports, IP addresses,
 * single-label hosts and non-web schemes give nothing.
 */
function mainDomainNameStem(rawUrl: string): string | null {
  const trimmed = rawUrl.trim();
  if (!trimmed) return null;
  let host: string;
  try {
    const parsed = new URL(/^[a-z][a-z0-9+.-]*:\/\//i.test(trimmed) ? trimmed : `https://${trimmed}`);
    if (parsed.protocol !== 'https:' && parsed.protocol !== 'http:') return null;
    host = parsed.hostname.toLowerCase();
  } catch {
    return null;
  }
  if (!host || host.includes(':') || /^[0-9.]+$/.test(host)) return null;
  const labels = host.split('.').filter(Boolean);
  if (labels.length < 2) return null;
  const tld = labels[labels.length - 1];
  let main = labels[labels.length - 2];
  if (labels.length >= 3 && tld.length === 2 && COUNTRY_SECOND_LEVEL_LABELS.has(main)) {
    main = labels[labels.length - 3];
  }
  // A punycode label would read as noise, not as the site's name.
  if (main.startsWith('xn--')) return null;
  const stem = main.replace(/[^a-z0-9]+/g, '_').replace(/^_+|_+$/g, '').toUpperCase();
  return stem || null;
}

/**
 * The names given so far in one parse, and for each base the suffix to try next, so that a thousand
 * items with one title cost a thousand steps and not a million.
 */
type BatchNames = { usedLower: Set<string>; nextSuffix: Map<string, number> };

function newBatchNames(): BatchNames {
  return { usedLower: new Set(), nextSuffix: new Map() };
}

/** `base_N` for the lowest N from `firstSuffix` on that is still free; a name taken by another item is passed over. */
function takeSuffixedName(base: string, firstSuffix: number, names: BatchNames): string {
  const baseLower = base.toLowerCase();
  let suffix = names.nextSuffix.get(baseLower) ?? firstSuffix;
  while (true) {
    const candidate = `${base}_${suffix}`;
    const lower = candidate.toLowerCase();
    suffix += 1;
    if (!names.usedLower.has(lower)) {
      names.usedLower.add(lower);
      names.nextSuffix.set(baseLower, suffix);
      return candidate;
    }
  }
}

/**
 * Derive a valid `^[A-Za-z_][A-Za-z0-9_]*$` secret name unique case-insensitively across the batch:
 * from the title, or, when the title has no Latin letter or digit, from `siteStem` (see `mainDomainNameStem`).
 */
function suggestBatchSecretName(
  title: string,
  category: ImportCategory,
  names: BatchNames,
  siteStem: string | null = null,
): string {
  const fromTitle = title
    .normalize('NFKD')
    .replace(/[\u0300-\u036f]/g, '')
    .replace(/[^A-Za-z0-9]+/g, '_')
    .replace(/^_+|_+$/g, '')
    .toUpperCase();
  const ascii = fromTitle || siteStem || '';

  if (!ascii) {
    return takeSuffixedName(CATEGORY_FALLBACK_NAMES[category], 1, names);
  }

  let base = /^[A-Z_]/.test(ascii) ? ascii : `IMPORTED_${ascii}`;
  if (base.length > MAX_SECRET_NAME_BASE_LEN) {
    base = base.slice(0, MAX_SECRET_NAME_BASE_LEN).replace(/_+$/g, '') || CATEGORY_FALLBACK_NAMES[category];
  }

  if (!names.usedLower.has(base.toLowerCase())) {
    names.usedLower.add(base.toLowerCase());
    return base;
  }
  return takeSuffixedName(base, 2, names);
}

function classifyTotpFallbackReason(rawValue: string, error: unknown): string {
  const lower = rawValue.trim().toLowerCase();
  if (lower.startsWith('steam://')) return 'unsupported_steam_scheme';
  if (lower.startsWith('otpauth://hotp/')) return 'unsupported_hotp';
  if (error instanceof Error && error.message) return error.message;
  return 'invalid_totp';
}

function evaluateFieldType(
  candidate: RawFieldCandidate,
): { fieldType: ImportFieldType; totpFallbackReason?: string } {
  const trimmedLower = candidate.value.trim().toLowerCase();
  const looksLikeOtpScheme =
    isTotpUriValue(candidate.value) ||
    trimmedLower.startsWith('otpauth://') ||
    trimmedLower.startsWith('steam://');
  const shouldCheckTotp =
    candidate.explicitTotp === true ||
    looksLikeOtpScheme ||
    (!candidate.coreField && isTotpFieldName(candidate.sourceLabel));

  if (!shouldCheckTotp) {
    return { fieldType: 'secret' };
  }

  let spec: ParsedTotpSpec | null = null;
  try {
    spec = parseTotpInput(candidate.value);
    return { fieldType: 'totp' };
  } catch (error) {
    return {
      fieldType: 'secret',
      totpFallbackReason: classifyTotpFallbackReason(candidate.value, error),
    };
  } finally {
    disposeTotpSpec(spec);
  }
}

function chooseDefaultField(category: ImportCategory, fields: readonly ParsedImportField[]): string {
  const hasField = (name: string) => fields.some((field) => field.fieldName === name);
  if (
    (category === 'login' || category === 'password' || category === 'database' || category === 'server' || category === 'other') &&
    hasField('password')
  ) {
    return 'password';
  }
  if (category === 'api_credential' && hasField('credential')) {
    return 'credential';
  }
  if (category === 'secure_note' && hasField('notes')) {
    return 'notes';
  }
  if (category === 'ssh_key' && hasField('private_key')) {
    return 'private_key';
  }
  if (category === 'payment_card' && hasField('number')) {
    return 'number';
  }
  return fields[0].fieldName;
}

/**
 * The fields of an SSH key item. The private key is stored as the export gives it, line breaks and all;
 * the OpenSSH form is preferred where the export carries both, since that is what `ssh-add` reads.
 */
function sshKeyFieldCandidates(key: {
  privateKeys: readonly unknown[];
  publicKey: unknown;
  fingerprint: unknown;
}): RawFieldCandidate[] {
  const privateKeys = key.privateKeys.map(asNonEmptyString).filter((value): value is string => value !== null);
  const privateKey = privateKeys.find((value) => value.includes('BEGIN OPENSSH PRIVATE KEY')) ?? privateKeys[0];
  const publicKey = asNonEmptyString(key.publicKey);
  const fingerprint = asNonEmptyString(key.fingerprint);
  const candidates: RawFieldCandidate[] = [];
  if (privateKey) candidates.push({ rawKey: 'private_key', sourceLabel: 'private key', value: privateKey, coreField: true });
  if (publicKey) candidates.push({ rawKey: 'public_key', sourceLabel: 'public key', value: publicKey, coreField: true });
  if (fingerprint) candidates.push({ rawKey: 'fingerprint', sourceLabel: 'fingerprint', value: fingerprint, coreField: true });
  return candidates;
}

/** The tag an item archived in its source is listed with. Archived is kept, not deleted. */
const ARCHIVED_TAG = 'archived';

/** A payment card's fields come first and in this order, whatever order the export has them in. */
const CARD_FIELD_ORDER = ['number', 'expiry', 'cvv', 'holder'];

/** 1Password's own ids of a card's fields, and the names they are saved under. */
const ONEPASSWORD_CARD_FIELD_NAMES: Record<string, string> = {
  ccnum: 'number',
  expiry: 'expiry',
  cvv: 'cvv',
  cardholder: 'holder',
};

function orderCardFields(candidates: readonly RawFieldCandidate[]): RawFieldCandidate[] {
  const rank = (candidate: RawFieldCandidate) => {
    const index = candidate.coreField ? CARD_FIELD_ORDER.indexOf(candidate.rawKey) : -1;
    return index < 0 ? CARD_FIELD_ORDER.length : index;
  };
  // Array.prototype.sort is stable: the other fields keep the export's order.
  return [...candidates].sort((a, b) => rank(a) - rank(b));
}

/** `12/2026` from 1Password's `monthYear` number (`202612`); anything else as it stands. */
function formatMonthYear(monthYear: number): string {
  const year = Math.trunc(monthYear / 100);
  const month = monthYear % 100;
  if (!Number.isInteger(monthYear) || year < 1000 || year > 9999 || month < 1 || month > 12) {
    return String(monthYear);
  }
  return `${String(month).padStart(2, '0')}/${year}`;
}

/** `12/2026` from Bitwarden's separate month and year; what there is when one of them is missing. */
function joinCardExpiry(rawMonth: unknown, rawYear: unknown): string {
  const month = asTrimmedString(rawMonth);
  const year = asTrimmedString(rawYear);
  const paddedMonth = /^[0-9]$/.test(month) ? `0${month}` : month;
  return [paddedMonth, year].filter(Boolean).join('/');
}

function isPasskeyOnlyRemaining(candidates: readonly RawFieldCandidate[]): boolean {
  return candidates.every((candidate) => {
    const key = candidate.rawKey.trim().toLowerCase();
    return key === 'url' || key === 'username';
  });
}

function finalizeParsedItem(params: {
  index: number;
  title: string;
  category: ImportCategory;
  sourceCategory: string;
  sourceVault?: string;
  rawTags: readonly string[];
  rawFields: readonly RawFieldCandidate[];
  hasSkippedPasskey: boolean;
  unreadFields?: readonly string[];
  batchNames: BatchNames;
}): { item: ParsedImportItem } | { skipped: SkippedImportItem } {
  const nonEmpty = params.rawFields.filter((field) => field.value.length > 0);
  const unreadFields = [...(params.unreadFields ?? [])];
  const unread = unreadFields.length > 0 ? { unreadFields } : {};
  if (nonEmpty.length === 0) {
    return {
      skipped: {
        title: params.title,
        sourceCategory: params.sourceCategory,
        reason: params.hasSkippedPasskey ? 'dedicated_key_flow' : unreadFields.length > 0 ? 'fields_unread' : 'empty',
        ...unread,
        ...(params.sourceVault ? { sourceVault: params.sourceVault } : {}),
      },
    };
  }

  if (params.hasSkippedPasskey && isPasskeyOnlyRemaining(nonEmpty)) {
    return {
      skipped: {
        title: params.title,
        sourceCategory: params.sourceCategory,
        reason: 'dedicated_key_flow',
        ...unread,
        ...(params.sourceVault ? { sourceVault: params.sourceVault } : {}),
      },
    };
  }

  const usedFieldNames = new Set<string>();
  const fields: ParsedImportField[] = [];
  const fieldTypes: Record<string, 'totp'> = {};
  const warnings = new Set<ImportItemWarning>();
  let truncatedFieldCount = 0;

  if (params.hasSkippedPasskey) {
    warnings.add('passkey_skipped');
  }

  for (const candidate of nonEmpty) {
    if (fields.length >= MAX_VAULT_FIELDS) {
      truncatedFieldCount += 1;
      continue;
    }

    const fieldName = normalizeImportFieldName(candidate.rawKey, usedFieldNames);
    usedFieldNames.add(fieldName);
    const { fieldType, totpFallbackReason } = evaluateFieldType(candidate);
    if (fieldType === 'totp') {
      fieldTypes[fieldName] = 'totp';
    } else if (totpFallbackReason) {
      warnings.add('totp_fallback');
    }

    fields.push({
      fieldName,
      sourceLabel: candidate.sourceLabel,
      value: candidate.value,
      fieldType,
      ...(totpFallbackReason ? { totpFallbackReason } : {}),
    });
  }

  if (truncatedFieldCount > 0) {
    warnings.add('fields_truncated');
  }
  if (unreadFields.length > 0) {
    warnings.add('fields_unread');
  }

  const firstAddress = nonEmpty.find((candidate) => candidate.coreField && candidate.rawKey === 'url');
  const suggestedName = suggestBatchSecretName(
    params.title,
    params.category,
    params.batchNames,
    firstAddress ? mainDomainNameStem(firstAddress.value) : null,
  );
  const defaultField = chooseDefaultField(params.category, fields);

  return {
    item: {
      id: `pm-import-${params.index}`,
      title: params.title,
      suggestedName,
      category: params.category,
      sourceCategory: params.sourceCategory,
      ...(params.sourceVault ? { sourceVault: params.sourceVault } : {}),
      description: null,
      policy: null,
      tags: normalizeImportTags(params.rawTags),
      fields,
      defaultField,
      fieldTypes,
      truncatedFieldCount,
      unreadFields,
      warnings: [...warnings],
    },
  };
}

function resolveOnePasswordCategory(rawCategory: string): CategoryResolution {
  const trimmed = rawCategory.trim();
  const normalized = trimmed.toLowerCase().replace(/[\s_-]+/g, ' ');

  switch (normalized) {
    case '001':
    case 'login':
      return { kind: 'import', category: 'login', sourceCategory: trimmed || 'Login' };
    case '003':
    case 'secure note':
    case 'securenote':
    case 'note':
      return { kind: 'import', category: 'secure_note', sourceCategory: trimmed || 'Secure Note' };
    case '005':
    case 'password':
      return { kind: 'import', category: 'password', sourceCategory: trimmed || 'Password' };
    case '102':
    case 'database':
      return { kind: 'import', category: 'database', sourceCategory: trimmed || 'Database' };
    case '110':
    case 'server':
      return { kind: 'import', category: 'server', sourceCategory: trimmed || 'Server' };
    case '112':
    case 'api credential':
    case 'apicredential':
      return { kind: 'import', category: 'api_credential', sourceCategory: trimmed || 'API Credential' };

    case '114':
    case 'ssh key':
    case 'sshkey':
      return { kind: 'import', category: 'ssh_key', sourceCategory: trimmed || 'SSH Key' };

    case '115':
    case 'crypto wallet':
    case 'cryptowallet':
    case 'seed phrase':
      return { kind: 'skip', reason: 'dedicated_key_flow', sourceCategory: trimmed || 'Crypto Wallet' };

    case '002':
    case 'credit card':
    case 'creditcard':
    case 'card':
      return { kind: 'import', category: 'payment_card', sourceCategory: trimmed || 'Credit Card' };

    // Every other kind, known by name or not (identity 004, document 006, software licence 100, bank
    // account 101, wireless router 109, email account 111, ...): an ordinary item with the fields it has.
    default:
      return { kind: 'import', category: 'other', sourceCategory: trimmed || 'Unknown' };
  }
}

/** `firstName` gives `first Name`: the words of a camel-case key, for a field's name. */
function wordsOfKey(key: string): string {
  return key.replace(/([a-z0-9])([A-Z])/g, '$1 $2');
}

/**
 * The plain values of an object known only by its keys (a Bitwarden identity, a kind of item not known
 * yet), each as a field named after its key. What is no plain value and holds something is named in
 * `unreadFields`.
 */
function plainEntryCandidates(source: Record<string, unknown>, unreadFields: string[]): RawFieldCandidate[] {
  const candidates: RawFieldCandidate[] = [];
  for (const [key, raw] of Object.entries(source)) {
    const label = wordsOfKey(key);
    if (typeof raw === 'string' || typeof raw === 'number' || typeof raw === 'boolean') {
      const value = String(raw);
      if (value) candidates.push({ rawKey: label, sourceLabel: label, value });
    } else if (holdsContent(raw)) {
      unreadFields.push(label);
    }
  }
  return candidates;
}

type OnePasswordFieldValue =
  /** `also` is a second value the same field carries: the provider of an email address. */
  | { kind: 'value'; value: string; explicitTotp?: boolean; also?: { label: string; value: string } }
  | { kind: 'passkey' }
  /** Nothing in it, or a pointer to another item. */
  | { kind: 'skip' }
  /** It holds something this reader cannot take: an attachment, or a kind of value it does not know. */
  | { kind: 'unread' };

/**
 * Whether an unknown value holds anything at all. Nesting deeper than any export goes is taken to hold
 * something rather than followed: the field is then reported, and no file can exhaust the stack here.
 */
function holdsContent(value: unknown, depth = 0): boolean {
  if (value == null || value === '') return false;
  if (typeof value !== 'object') return true;
  if (depth >= 16) return true;
  const children: unknown[] = Array.isArray(value) ? value : Object.values(value);
  return children.some((child) => holdsContent(child, depth + 1));
}

/**
 * The value of a section field. A 1PUX field's value is an object with one key that says its kind
 * (`string`, `concealed`, `totp`, `email`, `monthYear`, `address`, ...). Every kind is either read here,
 * or reported as `unread`: none is dropped silently.
 */
function extractOnePasswordSectionFieldValue(rawValue: unknown): OnePasswordFieldValue {
  if (typeof rawValue === 'string') {
    return rawValue.length > 0 ? { kind: 'value', value: rawValue } : { kind: 'skip' };
  }
  if (!isRecord(rawValue)) return holdsContent(rawValue) ? { kind: 'unread' } : { kind: 'skip' };

  if ('passkey' in rawValue && rawValue.passkey != null) {
    return { kind: 'passkey' };
  }
  // A reference points at another item; it is no value of this one.
  if ('reference' in rawValue) {
    return { kind: 'skip' };
  }
  // An attachment lies in the archive's `files` folder, which is never opened.
  if ('file' in rawValue) {
    return holdsContent(rawValue.file) ? { kind: 'unread' } : { kind: 'skip' };
  }

  if (typeof rawValue.totp === 'string' && rawValue.totp.length > 0) {
    return { kind: 'value', value: rawValue.totp, explicitTotp: true };
  }

  const stringKeys = ['concealed', 'string', 'url', 'email', 'phone', 'menu', 'creditCardNumber', 'creditCardType', 'gender'];
  for (const key of stringKeys) {
    const val = rawValue[key];
    if (typeof val === 'string' && val.length > 0) {
      return { kind: 'value', value: val };
    }
  }

  // An email field's value is an object: the address, and the provider it belongs to.
  if (isRecord(rawValue.email)) {
    const address = asNonEmptyString(rawValue.email.email_address);
    const provider = asNonEmptyString(rawValue.email.provider);
    if (address) {
      return { kind: 'value', value: address, ...(provider ? { also: { label: 'provider', value: provider } } : {}) };
    }
    if (provider) return { kind: 'value', value: provider };
    return holdsContent(rawValue.email) ? { kind: 'unread' } : { kind: 'skip' };
  }

  // Seconds since 1970, kept as the export has them: which day that is depends on a time zone it does not name.
  if (typeof rawValue.date === 'number' && Number.isFinite(rawValue.date)) {
    return { kind: 'value', value: String(rawValue.date) };
  }
  if (typeof rawValue.monthYear === 'number' && Number.isFinite(rawValue.monthYear)) {
    return { kind: 'value', value: formatMonthYear(rawValue.monthYear) };
  }

  if (isRecord(rawValue.address)) {
    const address = rawValue.address;
    const parts = ['street', 'city', 'state', 'zip', 'country'].map((part) => asTrimmedString(address[part])).filter(Boolean);
    if (parts.length > 0) {
      return { kind: 'value', value: parts.join(', ') };
    }
    return holdsContent(address) ? { kind: 'unread' } : { kind: 'skip' };
  }

  // A kind this reader does not know by name. One plain value is kept as it stands; anything else that
  // holds something is reported, so that it is not lost without a word.
  const filled = Object.values(rawValue).filter((entry) => holdsContent(entry));
  if (filled.length === 0) return { kind: 'skip' };
  const [only] = filled;
  if (filled.length === 1 && (typeof only === 'string' || typeof only === 'number' || typeof only === 'boolean')) {
    return { kind: 'value', value: String(only) };
  }
  return { kind: 'unread' };
}

function parseOnePassword1puxJson(text: string): ParsedPasswordManagerImport {
  let root: unknown;
  try {
    root = JSON.parse(stripUtf8Bom(text));
  } catch {
    throw new PasswordManagerImportError('invalid_json', '1Password export.data is not valid JSON.');
  }

  if (!isRecord(root) || !Array.isArray(root.accounts)) {
    throw new PasswordManagerImportError('invalid_json', '1Password export.data is missing accounts.');
  }

  const items: ParsedImportItem[] = [];
  const skipped: SkippedImportItem[] = [];
  const batchNames = newBatchNames();
  let totalRawItems = 0;

  for (const account of root.accounts) {
    if (!isRecord(account) || !Array.isArray(account.vaults)) continue;
    for (const vault of account.vaults) {
      if (!isRecord(vault) || !Array.isArray(vault.items)) continue;
      const vaultAttrs = isRecord(vault.attrs) ? vault.attrs : null;
      const sourceVault = vaultAttrs ? asTrimmedString(vaultAttrs.name) || undefined : undefined;

      for (const rawItem of vault.items) {
        if (!isRecord(rawItem)) continue;
        // The format knows the states `active` and `archived`. A deleted item is left out without a word.
        const state = asTrimmedString(rawItem.state).toLowerCase();
        if (rawItem.trashed === true || state === 'trashed' || state === 'deleted') continue;
        totalRawItems += 1;

        const overview = isRecord(rawItem.overview) ? rawItem.overview : {};
        const details = isRecord(rawItem.details) ? rawItem.details : {};
        const title = asTrimmedString(overview.title);
        const rawCategory =
          asTrimmedString(rawItem.categoryUuid) ||
          asTrimmedString(rawItem.category) ||
          asTrimmedString(rawItem.categoryName);
        const categoryResolution = resolveOnePasswordCategory(rawCategory);

        if (categoryResolution.kind === 'skip') {
          skipped.push({
            title,
            sourceCategory: categoryResolution.sourceCategory,
            reason: categoryResolution.reason,
            ...(sourceVault ? { sourceVault } : {}),
          });
          continue;
        }

        const rawFields: RawFieldCandidate[] = [];
        const unreadFields: string[] = [];
        let hasPassword = false;
        let hasSkippedPasskey = false;

        if (Array.isArray(details.loginFields)) {
          for (const lf of details.loginFields) {
            if (!isRecord(lf)) continue;
            const value = asNonEmptyString(lf.value);
            if (!value) continue;
            const designation = asTrimmedString(lf.designation).toLowerCase();
            const fieldType = asTrimmedString(lf.fieldType).toUpperCase();
            if (!designation && (fieldType === 'B' || fieldType === 'I' || fieldType === 'C')) {
              continue;
            }
            if (designation === 'username') {
              rawFields.push({ rawKey: 'username', sourceLabel: 'username', value, coreField: true });
            } else if (designation === 'password') {
              hasPassword = true;
              rawFields.push({ rawKey: 'password', sourceLabel: 'password', value, coreField: true });
            } else {
              const label = asTrimmedString(lf.name) || asTrimmedString(lf.id) || 'field';
              rawFields.push({ rawKey: label, sourceLabel: label, value });
            }
          }
        }

        const directPassword = asNonEmptyString(details.password);
        if (directPassword && !hasPassword) {
          rawFields.push({ rawKey: 'password', sourceLabel: 'password', value: directPassword, coreField: true });
        }

        const seenUrls = new Set<string>();
        const pushUrl = (rawUrl: unknown) => {
          const url = asTrimmedString(rawUrl);
          if (!url || seenUrls.has(url)) return;
          seenUrls.add(url);
          rawFields.push({ rawKey: 'url', sourceLabel: 'url', value: url, coreField: true });
        };
        pushUrl(overview.url);
        if (Array.isArray(overview.urls)) {
          for (const urlEntry of overview.urls) {
            if (isRecord(urlEntry)) {
              pushUrl(urlEntry.url);
            } else {
              pushUrl(urlEntry);
            }
          }
        }

        const notesPlain = asNonEmptyString(details.notesPlain);
        if (notesPlain) {
          rawFields.push({ rawKey: 'notes', sourceLabel: 'notes', value: notesPlain, coreField: true });
        }

        if (Array.isArray(details.sections)) {
          for (const section of details.sections) {
            if (!isRecord(section) || !Array.isArray(section.fields)) continue;
            for (const secField of section.fields) {
              if (!isRecord(secField)) continue;
              if (isRecord(secField.value) && isRecord(secField.value.sshKey)) {
                const sshKey = secField.value.sshKey;
                const metadata = isRecord(sshKey.metadata) ? sshKey.metadata : {};
                rawFields.push(...sshKeyFieldCandidates({
                  privateKeys: [metadata.privateKey, sshKey.privateKey],
                  publicKey: metadata.publicKey ?? sshKey.publicKey,
                  fingerprint: metadata.fingerprint ?? sshKey.fingerprint,
                }));
                continue;
              }
              const rawTitle = asTrimmedString(secField.title);
              const rawId = asTrimmedString(secField.id);
              const extracted = extractOnePasswordSectionFieldValue(secField.value);
              if (extracted.kind === 'passkey') {
                hasSkippedPasskey = true;
                continue;
              }
              if (extracted.kind === 'unread') {
                unreadFields.push(rawTitle || rawId || 'field');
                continue;
              }
              if (extracted.kind === 'skip') continue;

              const titleLower = rawTitle.toLowerCase();
              const idLower = rawId.toLowerCase();
              const cardFieldName =
                categoryResolution.category === 'payment_card' && Object.hasOwn(ONEPASSWORD_CARD_FIELD_NAMES, idLower)
                  ? ONEPASSWORD_CARD_FIELD_NAMES[idLower]
                  : null;
              if (cardFieldName) {
                rawFields.push({ rawKey: cardFieldName, sourceLabel: rawTitle || rawId, value: extracted.value, coreField: true });
                continue;
              }
              let rawKey: string;
              if (
                extracted.explicitTotp &&
                (GENERIC_TOTP_TITLES.has(titleLower) || idLower.startsWith('totp_'))
              ) {
                rawKey = 'totp';
              } else if (CANONICAL_1PUX_SECTION_IDS.has(idLower)) {
                rawKey = idLower;
              } else {
                rawKey = rawTitle || rawId || (extracted.explicitTotp ? 'totp' : 'field');
              }

              rawFields.push({
                rawKey,
                sourceLabel: rawTitle || rawId || rawKey,
                value: extracted.value,
                explicitTotp: extracted.explicitTotp,
              });
              if (extracted.also) {
                const alsoLabel = `${rawTitle || rawId || rawKey} ${extracted.also.label}`;
                rawFields.push({ rawKey: alsoLabel, sourceLabel: alsoLabel, value: extracted.also.value });
              }
            }
          }
        }

        // A document item's file lies in the archive's `files` folder, which is never opened.
        if (isRecord(details.documentAttributes) && holdsContent(details.documentAttributes)) {
          unreadFields.push(asTrimmedString(details.documentAttributes.fileName) || 'document');
        }

        const rawTags = Array.isArray(overview.tags)
          ? overview.tags.filter((tag): tag is string => typeof tag === 'string')
          : [];
        if (state === 'archived') rawTags.push(ARCHIVED_TAG);

        const outcome = finalizeParsedItem({
          index: items.length + 1,
          title,
          category: categoryResolution.category,
          sourceCategory: categoryResolution.sourceCategory,
          sourceVault,
          rawTags,
          rawFields: categoryResolution.category === 'payment_card' ? orderCardFields(rawFields) : rawFields,
          hasSkippedPasskey,
          unreadFields,
          batchNames,
        });

        if ('item' in outcome) {
          items.push(outcome.item);
        } else {
          skipped.push(outcome.skipped);
        }
      }
    }
  }

  if (totalRawItems === 0) {
    throw new PasswordManagerImportError('empty_export', '1Password export contains no items.');
  }

  return {
    format: 'onepassword_1pux',
    sourceTag: '1password',
    items,
    skipped,
    totalCount: totalRawItems,
  };
}

function parseBitwardenJson(text: string): ParsedPasswordManagerImport {
  let root: unknown;
  try {
    root = JSON.parse(stripUtf8Bom(text));
  } catch {
    throw new PasswordManagerImportError('invalid_json', 'Bitwarden export is not valid JSON.');
  }

  if (!isRecord(root)) {
    throw new PasswordManagerImportError('invalid_json', 'Bitwarden export root must be a JSON object.');
  }

  // Fail closed FIRST on encrypted exports (both account-restricted and password-protected).
  if (
    root.encrypted === true ||
    typeof root.encKeyValidation_DO_NOT_EDIT === 'string' ||
    typeof root.data === 'string'
  ) {
    throw new PasswordManagerImportError(
      'encrypted_export',
      'Encrypted Bitwarden exports cannot be imported. Export as unencrypted JSON instead.',
    );
  }

  if (!Array.isArray(root.items)) {
    throw new PasswordManagerImportError('invalid_json', 'Bitwarden JSON export is missing an items array.');
  }

  if (root.items.length === 0) {
    throw new PasswordManagerImportError('empty_export', 'Bitwarden export contains no items.');
  }

  const folderNames = new Map<string, string>();
  if (Array.isArray(root.folders)) {
    for (const folder of root.folders) {
      if (!isRecord(folder)) continue;
      const id = asTrimmedString(folder.id);
      const name = asTrimmedString(folder.name);
      if (id && name) folderNames.set(id, name);
    }
  }

  const collectionNames = new Map<string, string>();
  if (Array.isArray(root.collections)) {
    for (const collection of root.collections) {
      if (!isRecord(collection)) continue;
      const id = asTrimmedString(collection.id);
      const name = asTrimmedString(collection.name);
      if (id && name) collectionNames.set(id, name);
    }
  }

  const items: ParsedImportItem[] = [];
  const skipped: SkippedImportItem[] = [];
  const batchNames = newBatchNames();
  let totalRawItems = 0;

  for (const rawItem of root.items) {
    if (!isRecord(rawItem)) continue;
    // Bitwarden leaves its trash out of an export; an item that says it was deleted is left out here too.
    if (rawItem.deletedDate != null && rawItem.deletedDate !== '') continue;
    totalRawItems += 1;

    const title = asTrimmedString(rawItem.name);
    const typeNum = typeof rawItem.type === 'number' ? rawItem.type : -1;
    const sourceCategory = bitwardenTypeLabel(typeNum);

    let category: ImportCategory;
    if (typeNum === 1) {
      category = 'login';
    } else if (typeNum === 2) {
      category = 'secure_note';
    } else if (typeNum === 3) {
      category = 'payment_card';
    } else if (typeNum === 5) {
      category = 'ssh_key';
    } else {
      // An identity (4), or a kind that came later: an ordinary item with the plain values it has.
      category = 'other';
    }

    const rawFields: RawFieldCandidate[] = [];
    const unreadFields: string[] = [];
    // The item's own objects that are read by their known shape; every other one is read by its keys below.
    const readByShape = new Set<string>(['secureNote']);
    let hasSkippedPasskey = false;

    if (typeNum === 1 && isRecord(rawItem.login)) {
      readByShape.add('login');
      const login = rawItem.login;
      const username = asNonEmptyString(login.username);
      if (username) {
        rawFields.push({ rawKey: 'username', sourceLabel: 'username', value: username, coreField: true });
      }
      const password = asNonEmptyString(login.password);
      if (password) {
        rawFields.push({ rawKey: 'password', sourceLabel: 'password', value: password, coreField: true });
      }
      const totp = asNonEmptyString(login.totp);
      if (totp) {
        rawFields.push({
          rawKey: 'totp',
          sourceLabel: 'totp',
          value: totp,
          explicitTotp: true,
          coreField: true,
        });
      }

      const seenUrls = new Set<string>();
      if (Array.isArray(login.uris)) {
        for (const uriEntry of login.uris) {
          const uri = isRecord(uriEntry) ? asTrimmedString(uriEntry.uri) : asTrimmedString(uriEntry);
          if (!uri || seenUrls.has(uri)) continue;
          seenUrls.add(uri);
          rawFields.push({ rawKey: 'url', sourceLabel: 'url', value: uri, coreField: true });
        }
      }

      if (Array.isArray(login.fido2Credentials) && login.fido2Credentials.length > 0) {
        hasSkippedPasskey = true;
      }
    }

    if (typeNum === 3 && isRecord(rawItem.card)) {
      readByShape.add('card');
      const card = rawItem.card;
      const cardFields: Array<[string, string]> = [
        ['number', asTrimmedString(card.number)],
        ['expiry', joinCardExpiry(card.expMonth, card.expYear)],
        ['cvv', asTrimmedString(card.code)],
        ['holder', asTrimmedString(card.cardholderName)],
        ['brand', asTrimmedString(card.brand)],
      ];
      for (const [rawKey, value] of cardFields) {
        if (value) rawFields.push({ rawKey, sourceLabel: rawKey, value, coreField: true });
      }
    }

    if (typeNum === 5 && isRecord(rawItem.sshKey)) {
      readByShape.add('sshKey');
      const sshKey = rawItem.sshKey;
      rawFields.push(...sshKeyFieldCandidates({
        privateKeys: [sshKey.privateKey],
        publicKey: sshKey.publicKey,
        fingerprint: sshKey.keyFingerprint ?? sshKey.fingerprint,
      }));
    }

    // What this reader has no closer knowledge of (an identity, the object of a kind that came later):
    // its plain values come in under their own keys, so that none is lost.
    for (const [key, value] of Object.entries(rawItem)) {
      if (readByShape.has(key) || !isRecord(value)) continue;
      rawFields.push(...plainEntryCandidates(value, unreadFields));
    }

    // An attachment is no part of a JSON export; where one is listed, the item says that it did not come in.
    if (Array.isArray(rawItem.attachments)) {
      for (const attachment of rawItem.attachments) {
        if (!holdsContent(attachment)) continue;
        unreadFields.push((isRecord(attachment) ? asTrimmedString(attachment.fileName) : '') || 'attachment');
      }
    }

    const notes = asNonEmptyString(rawItem.notes);
    if (notes) {
      rawFields.push({ rawKey: 'notes', sourceLabel: 'notes', value: notes, coreField: true });
    }

    if (Array.isArray(rawItem.fields)) {
      for (const customField of rawItem.fields) {
        if (!isRecord(customField)) continue;
        // Bitwarden field types: 0 = Text, 1 = Hidden, 2 = Boolean, 3 = Linked. A linked field points at
        // another field and has no value of its own; any other kind that carries a value is kept.
        if (customField.type === 3) continue;
        const rawValue = customField.value;
        const label = asTrimmedString(customField.name) || 'field';
        if (typeof rawValue !== 'string' && typeof rawValue !== 'number' && typeof rawValue !== 'boolean') {
          // Not a value Bitwarden writes; if it holds something, the item says that it was not imported.
          if (holdsContent(rawValue)) unreadFields.push(label);
          continue;
        }
        const value = String(rawValue);
        if (!value) continue;
        rawFields.push({ rawKey: label, sourceLabel: label, value });
      }
    }

    const rawTags: string[] = [];
    const folderId = asTrimmedString(rawItem.folderId);
    if (folderId) {
      const folderName = folderNames.get(folderId);
      if (folderName) rawTags.push(folderName);
    }
    if (Array.isArray(rawItem.collectionIds)) {
      for (const colId of rawItem.collectionIds) {
        if (typeof colId !== 'string') continue;
        const colName = collectionNames.get(colId);
        if (colName) rawTags.push(colName);
      }
    }
    if (rawItem.archivedDate != null && rawItem.archivedDate !== '') rawTags.push(ARCHIVED_TAG);

    const outcome = finalizeParsedItem({
      index: items.length + 1,
      title,
      category,
      sourceCategory,
      rawTags,
      rawFields,
      hasSkippedPasskey,
      unreadFields,
      batchNames,
    });

    if ('item' in outcome) {
      items.push(outcome.item);
    } else {
      skipped.push(outcome.skipped);
    }
  }

  if (totalRawItems === 0) {
    throw new PasswordManagerImportError('empty_export', 'Bitwarden export contains no items.');
  }

  return {
    format: 'bitwarden_json',
    sourceTag: 'bitwarden',
    items,
    skipped,
    totalCount: totalRawItems,
  };
}

function bitwardenTypeLabel(typeNum: number): string {
  switch (typeNum) {
    case 1:
      return 'Login';
    case 2:
      return 'Secure Note';
    case 3:
      return 'Card';
    case 4:
      return 'Identity';
    case 5:
      return 'SSH Key';
    default:
      return `Type ${typeNum}`;
  }
}

function parseCsvRows(text: string): string[][] {
  const cleaned = stripUtf8Bom(text);
  if (!cleaned.trim()) {
    throw new PasswordManagerImportError('empty_export', 'CSV export is empty.');
  }

  // Both products write commas; a guessed delimiter could split a row of secrets in the wrong places.
  const parsed = Papa.parse<string[]>(cleaned, {
    header: false,
    delimiter: ',',
    skipEmptyLines: 'greedy',
  });

  // The parser recovers from broken quoting by guessing, and a guess can fold the following rows into
  // one password. Such a file is refused whole rather than imported in part.
  if (parsed.errors.length > 0) {
    throw new PasswordManagerImportError('malformed_csv', 'CSV export has broken quoting and cannot be read safely.');
  }

  const rows = parsed.data.filter((row) => Array.isArray(row) && row.some((cell) => cell.length > 0));
  if (rows.length === 0) {
    throw new PasswordManagerImportError('empty_export', 'CSV export contains no rows.');
  }
  return rows;
}

function detectCsvFormat(headers: readonly string[]): 'bitwarden_csv' | 'onepassword_csv' | null {
  const normalized = new Set(headers.map((h) => h.trim().toLowerCase()));

  const hasBitwardenCore = normalized.has('type') && normalized.has('name');
  const hasBitwardenLogin =
    normalized.has('login_uri') ||
    normalized.has('login_username') ||
    normalized.has('login_password') ||
    normalized.has('login_totp') ||
    normalized.has('reprompt') ||
    normalized.has('collections') ||
    (normalized.has('folder') && normalized.has('favorite') && normalized.has('fields'));
  if (hasBitwardenCore && hasBitwardenLogin) {
    return 'bitwarden_csv';
  }

  const hasOnePasswordTitle = normalized.has('title');
  const onePasswordSignals = [
    'username',
    'password',
    'otpauth',
    'one-time password',
    'url',
    'website',
    'notes',
    'type',
    'tags',
    'archived',
  ].filter((col) => normalized.has(col)).length;

  if (hasOnePasswordTitle && onePasswordSignals >= 2) {
    return 'onepassword_csv';
  }

  return null;
}

function splitBitwardenCsvUris(raw: string): string[] {
  const trimmed = raw.trim();
  if (!trimmed) return [];
  const results: string[] = [];
  for (const line of trimmed.split(/\r?\n/)) {
    const parts = line.split(/,(?=\s*(?:https?|ftp|androidapp|iosapp|ssh):\/\/)/i);
    for (const part of parts) {
      const uri = part.trim();
      if (uri) results.push(uri);
    }
  }
  return results;
}

/**
 * The `fields` column of a Bitwarden CSV: one `name: value` a line, as its exporter writes them. A value
 * of several lines continues on the lines that follow, so a line that does not begin a field belongs to
 * the value before it, exactly as it stands: empty, or ending in a colon. Only a line shaped like
 * `name: value` inside a value cannot be told from a new field; the JSON export has no such doubt.
 * A cell that does not begin with a field at all comes in whole, as one field named `fields`.
 */
function parseBitwardenCsvFieldsColumn(raw: string): Array<{ key: string; value: string }> {
  if (!raw) return [];
  const lines = raw.replace(/\r\n/g, '\n').replace(/\r/g, '\n').split('\n');
  const parsed: Array<{ key: string; value: string }> = [];

  for (const line of lines) {
    const colonSpaceIdx = line.indexOf(': ');
    const key = colonSpaceIdx > 0 ? line.slice(0, colonSpaceIdx).trim() : '';
    if (key) {
      parsed.push({ key, value: line.slice(colonSpaceIdx + 2) });
    } else if (parsed.length > 0) {
      parsed[parsed.length - 1].value += `\n${line}`;
    } else if (line.trim()) {
      // The cell does not begin with a field, so it is not what the exporter writes: kept whole.
      return [{ key: 'fields', value: raw }];
    }
  }

  return parsed.filter((entry) => entry.value.length > 0);
}

/** The columns of a Bitwarden CSV this reader reads, or leaves out on purpose (`favorite`, `reprompt`). */
const BITWARDEN_CSV_COLUMNS = new Set([
  'folder',
  'favorite',
  'type',
  'name',
  'notes',
  'fields',
  'reprompt',
  'login_uri',
  'login_username',
  'login_password',
  'login_totp',
  'collections',
]);

function parseBitwardenCsvRows(headers: readonly string[], dataRows: readonly string[][]): ParsedPasswordManagerImport {
  if (dataRows.length === 0) {
    throw new PasswordManagerImportError('empty_export', 'Bitwarden CSV export contains no items.');
  }

  const colIndex = new Map<string, number>();
  headers.forEach((header, idx) => {
    const key = header.trim().toLowerCase();
    if (!key) return;
    // Bitwarden's columns are fixed; of two with one name, one would be read and the other dropped.
    if (colIndex.has(key)) {
      throw new PasswordManagerImportError('malformed_csv', 'Bitwarden CSV export names a column twice.');
    }
    colIndex.set(key, idx);
  });

  const cell = (row: readonly string[], col: string): string => {
    const idx = colIndex.get(col);
    return idx !== undefined && idx < row.length ? row[idx] : '';
  };

  const items: ParsedImportItem[] = [];
  const skipped: SkippedImportItem[] = [];
  const batchNames = newBatchNames();

  for (const row of dataRows) {
    const title = cell(row, 'name').trim();
    const rawType = cell(row, 'type').trim().toLowerCase();

    let category: ImportCategory;
    let sourceCategory: string;
    if (rawType === 'login' || rawType === '') {
      category = 'login';
      sourceCategory = 'Login';
    } else if (rawType === 'note' || rawType === 'secure note') {
      category = 'secure_note';
      sourceCategory = 'Secure Note';
    } else if (rawType === 'sshkey' || rawType === 'ssh key' || rawType === 'ssh_key') {
      // A CSV export has no column for the key itself; the JSON export has.
      skipped.push({ title, sourceCategory: 'SSH Key', reason: 'unsupported_category' });
      continue;
    } else {
      skipped.push({
        title,
        sourceCategory: rawType || 'Unknown',
        reason: 'unsupported_category',
      });
      continue;
    }

    const rawFields: RawFieldCandidate[] = [];
    const username = cell(row, 'login_username');
    if (username) {
      rawFields.push({ rawKey: 'username', sourceLabel: 'username', value: username, coreField: true });
    }
    const password = cell(row, 'login_password');
    if (password) {
      rawFields.push({ rawKey: 'password', sourceLabel: 'password', value: password, coreField: true });
    }
    const totp = cell(row, 'login_totp');
    if (totp) {
      rawFields.push({
        rawKey: 'totp',
        sourceLabel: 'totp',
        value: totp,
        explicitTotp: true,
        coreField: true,
      });
    }

    const seenUrls = new Set<string>();
    for (const uri of splitBitwardenCsvUris(cell(row, 'login_uri'))) {
      if (seenUrls.has(uri)) continue;
      seenUrls.add(uri);
      rawFields.push({ rawKey: 'url', sourceLabel: 'url', value: uri, coreField: true });
    }

    const notes = cell(row, 'notes');
    if (notes) {
      rawFields.push({ rawKey: 'notes', sourceLabel: 'notes', value: notes, coreField: true });
    }

    for (const custom of parseBitwardenCsvFieldsColumn(cell(row, 'fields'))) {
      rawFields.push({ rawKey: custom.key, sourceLabel: custom.key, value: custom.value });
    }

    // A column this reader does not know is kept as a field, not dropped.
    for (const [key, idx] of colIndex) {
      if (BITWARDEN_CSV_COLUMNS.has(key) || !row[idx]) continue;
      const label = headers[idx].trim();
      rawFields.push({ rawKey: label, sourceLabel: label, value: row[idx] });
    }

    const rawTags: string[] = [];
    const folder = cell(row, 'folder').trim();
    if (folder) rawTags.push(folder);
    const collections = cell(row, 'collections').trim();
    if (collections) {
      for (const part of collections.split(',')) {
        if (part.trim()) rawTags.push(part.trim());
      }
    }

    const outcome = finalizeParsedItem({
      index: items.length + 1,
      title,
      category,
      sourceCategory,
      rawTags,
      rawFields,
      hasSkippedPasskey: false,
      batchNames,
    });

    if ('item' in outcome) {
      items.push(outcome.item);
    } else {
      skipped.push(outcome.skipped);
    }
  }

  return {
    format: 'bitwarden_csv',
    sourceTag: 'bitwarden',
    items,
    skipped,
    totalCount: dataRows.length,
  };
}

function isTruthyCsvFlag(raw: string): boolean {
  const lower = raw.trim().toLowerCase();
  return lower === 'true' || lower === '1' || lower === 'yes';
}

function parseOnePasswordCsvRows(headers: readonly string[], dataRows: readonly string[][]): ParsedPasswordManagerImport {
  if (dataRows.length === 0) {
    throw new PasswordManagerImportError('empty_export', '1Password CSV export contains no items.');
  }

  const normalizedHeaders = headers.map((h) => h.trim().toLowerCase());
  // What an item is, not what it holds, and the addresses, which have their own loop. Every other cell
  // with a value is either read below or kept as a field: a second `password` column is not dropped.
  const NOT_FIELD_COLUMNS = new Set(['title', 'url', 'website', 'type', 'tags', 'favorite', 'archived', 'trashed', 'vault']);

  const items: ParsedImportItem[] = [];
  const skipped: SkippedImportItem[] = [];
  const batchNames = newBatchNames();
  let totalRows = 0;

  for (const row of dataRows) {
    const readColumns = new Set<number>();
    const getFirst = (names: readonly string[]): string => {
      for (const name of names) {
        const idx = normalizedHeaders.indexOf(name);
        if (idx >= 0 && idx < row.length && row[idx].length > 0) {
          readColumns.add(idx);
          return row[idx];
        }
      }
      return '';
    };

    // A deleted item is left out without a word.
    if (isTruthyCsvFlag(getFirst(['trashed']))) continue;
    totalRows += 1;

    const title = getFirst(['title']).trim();
    const rawType = getFirst(['type']).trim();
    const sourceVault = getFirst(['vault']).trim() || undefined;

    const categoryResolution: CategoryResolution = rawType
      ? resolveOnePasswordCategory(rawType)
      : { kind: 'import', category: 'login', sourceCategory: 'Login' };

    if (
      categoryResolution.kind === 'skip' ||
      categoryResolution.category === 'ssh_key' ||
      categoryResolution.category === 'payment_card'
    ) {
      // A CSV export has no column for an SSH key or a card's number; the .1pux export has.
      skipped.push({
        title,
        sourceCategory: categoryResolution.sourceCategory,
        reason: categoryResolution.kind === 'skip' ? categoryResolution.reason : 'unsupported_category',
        ...(sourceVault ? { sourceVault } : {}),
      });
      continue;
    }

    const rawFields: RawFieldCandidate[] = [];
    const seenUrls = new Set<string>();

    const username = getFirst(['username']);
    if (username) {
      rawFields.push({ rawKey: 'username', sourceLabel: 'username', value: username, coreField: true });
    }
    const password = getFirst(['password']);
    if (password) {
      rawFields.push({ rawKey: 'password', sourceLabel: 'password', value: password, coreField: true });
    }
    const otp = getFirst(['otpauth', 'one-time password', 'totp']);
    if (otp) {
      rawFields.push({
        rawKey: 'totp',
        sourceLabel: 'totp',
        value: otp,
        explicitTotp: true,
        coreField: true,
      });
    }

    for (let idx = 0; idx < normalizedHeaders.length; idx += 1) {
      const col = normalizedHeaders[idx];
      if (col !== 'url' && col !== 'website') continue;
      const cellVal = idx < row.length ? row[idx] : '';
      if (!cellVal.trim()) continue;
      for (const line of cellVal.split(/\r?\n/)) {
        const url = line.trim();
        if (!url || seenUrls.has(url)) continue;
        seenUrls.add(url);
        rawFields.push({ rawKey: 'url', sourceLabel: 'url', value: url, coreField: true });
      }
    }

    const notes = getFirst(['notes']);
    if (notes) {
      rawFields.push({ rawKey: 'notes', sourceLabel: 'notes', value: notes, coreField: true });
    }

    // Every other column that holds a value is kept as an encrypted field.
    for (let idx = 0; idx < normalizedHeaders.length; idx += 1) {
      const col = normalizedHeaders[idx];
      if (!col || readColumns.has(idx) || NOT_FIELD_COLUMNS.has(col)) continue;
      const cellVal = idx < row.length ? row[idx] : '';
      if (!cellVal) continue;
      const originalHeader = headers[idx].trim() || col;
      rawFields.push({ rawKey: originalHeader, sourceLabel: originalHeader, value: cellVal });
    }

    const rawTagsStr = getFirst(['tags']);
    const rawTags = rawTagsStr
      ? rawTagsStr.split(/[;,]/).map((part) => part.trim()).filter(Boolean)
      : [];
    if (isTruthyCsvFlag(getFirst(['archived']))) rawTags.push(ARCHIVED_TAG);

    const effectiveCategory: ImportCategory =
      !rawType && !username && !password && !otp && seenUrls.size === 0 && Boolean(notes)
        ? 'secure_note'
        : categoryResolution.category;

    const outcome = finalizeParsedItem({
      index: items.length + 1,
      title,
      category: effectiveCategory,
      sourceCategory: rawType ? categoryResolution.sourceCategory : (effectiveCategory === 'secure_note' ? 'Secure Note' : 'Login'),
      sourceVault,
      rawTags,
      rawFields,
      hasSkippedPasskey: false,
      batchNames,
    });

    if ('item' in outcome) {
      items.push(outcome.item);
    } else {
      skipped.push(outcome.skipped);
    }
  }

  if (totalRows === 0) {
    throw new PasswordManagerImportError('empty_export', '1Password CSV export contains no items.');
  }

  return {
    format: 'onepassword_csv',
    sourceTag: '1password',
    items,
    skipped,
    totalCount: totalRows,
  };
}

/**
 * The rows must be a table: each as wide as the header, and no value in a column that has no name. A cell
 * is found by its column's place, so one comma too many or too few would put a value under another name
 * or drop it. Such a file is refused whole; no cell's content goes into the message.
 */
function assertCsvTable(headers: readonly string[], dataRows: readonly string[][]): void {
  const namelessColumns = headers.flatMap((header, idx) => (header.trim() ? [] : [idx]));
  dataRows.forEach((row, rowIdx) => {
    if (row.length !== headers.length) {
      throw new PasswordManagerImportError(
        'malformed_csv',
        `CSV data row ${rowIdx + 1} has ${row.length} columns where the header has ${headers.length}.`,
      );
    }
    if (namelessColumns.some((idx) => row[idx].length > 0)) {
      throw new PasswordManagerImportError(
        'malformed_csv',
        `CSV data row ${rowIdx + 1} has a value in a column without a name.`,
      );
    }
  });
}

function parseCsvText(text: string): ParsedPasswordManagerImport {
  const rows = parseCsvRows(text);
  const [headers, ...dataRows] = rows;
  const format = detectCsvFormat(headers);
  if (!format) {
    throw new PasswordManagerImportError(
      'unrecognized_csv',
      'CSV headers do not match 1Password or Bitwarden export formats.',
    );
  }
  assertCsvTable(headers, dataRows);
  return format === 'bitwarden_csv'
    ? parseBitwardenCsvRows(headers, dataRows)
    : parseOnePasswordCsvRows(headers, dataRows);
}

function fileExtension(filename: string): string {
  const trimmed = filename.trim();
  const base = trimmed.split(/[\\/]/).pop() ?? '';
  const dot = base.lastIndexOf('.');
  return dot >= 0 ? base.slice(dot).toLowerCase() : '';
}

/**
 * Parse raw bytes of a 1Password (`.1pux`, `.csv`) or Bitwarden (`.json`, `.csv`) export
 * strictly in browser memory.
 */
export async function parsePasswordManagerImportBytes(
  filename: string,
  bytes: Uint8Array,
): Promise<ParsedPasswordManagerImport> {
  if (bytes.byteLength > MAX_IMPORT_FILE_BYTES) {
    throw new PasswordManagerImportError('file_too_large', 'Import file exceeds the 20 MiB size limit.');
  }

  const ext = fileExtension(filename);
  if (ext === '.1pux') {
    let exportDataText: string;
    try {
      exportDataText = await extractZipTextEntry(bytes, 'export.data');
    } catch (error) {
      if (error instanceof VaultZipError) {
        throw new PasswordManagerImportError(error.code, error.message);
      }
      throw new PasswordManagerImportError('corrupt_archive', 'Unable to read .1pux archive.');
    }
    return parseOnePassword1puxJson(exportDataText);
  }

  if (ext === '.json') {
    const text = decodeStrictUtf8(bytes);
    return parseBitwardenJson(text);
  }

  if (ext === '.csv') {
    const text = decodeStrictUtf8(bytes);
    return parseCsvText(text);
  }

  throw new PasswordManagerImportError(
    'unsupported_file_type',
    'Unsupported file type. Choose a 1Password (.1pux, .csv) or Bitwarden (.json, .csv) export.',
  );
}

/**
 * Parse a `File` (or file-like object) of a 1Password or Bitwarden export strictly in browser memory.
 */
export async function parsePasswordManagerImportFile(
  file: ImportFileLike,
): Promise<ParsedPasswordManagerImport> {
  if (typeof file.size === 'number' && file.size > MAX_IMPORT_FILE_BYTES) {
    throw new PasswordManagerImportError('file_too_large', 'Import file exceeds the 20 MiB size limit.');
  }
  const buffer = await file.arrayBuffer();
  const bytes = new Uint8Array(buffer);
  try {
    return await parsePasswordManagerImportBytes(file.name, bytes);
  } finally {
    bytes.fill(0);
  }
}

/**
 * Give each item the name it is saved under, against the Vault's existing names AND the items before it
 * in the list (without regard to case, as `nameIssueAmong` judges it). A free name stays; a taken one gets the next free
 * `_2`, `_3`, ... and `conflict` says why. Nothing here overwrites, and there is no mode that would.
 *
 * Pass the items that are to be saved. The review marks an item whose own name is taken and leaves it
 * unticked; it comes in under `resolvedName` only when the person ticks it all the same.
 */
export function resolveImportConflicts(
  items: readonly { id: string; suggestedName: string; targetName?: string }[],
  existingVaultNames: readonly string[],
): ImportConflictResolution[] {
  // Looked up by name, not searched: a list of twenty thousand must not cost its square.
  const takenExact = new Set<string>(existingVaultNames);
  const takenByLower = new Map<string, string>();
  for (const name of existingVaultNames) {
    const lower = name.toLowerCase();
    if (!takenByLower.has(lower)) takenByLower.set(lower, name);
  }
  const issueWith = (name: string): NameIssue | null => {
    if (!name) return null;
    if (takenExact.has(name)) return { kind: 'taken' };
    const other = takenByLower.get(name.toLowerCase());
    return other === undefined ? null : { kind: 'case', existing: other };
  };

  const nextSuffix = new Map<string, number>();
  const resolutions: ImportConflictResolution[] = [];

  for (const item of items) {
    const originalName = (item.targetName ?? item.suggestedName).trim();
    const conflict = issueWith(originalName);

    let resolvedName = originalName;
    if (conflict) {
      const baseLower = originalName.toLowerCase();
      let suffix = nextSuffix.get(baseLower) ?? 2;
      resolvedName = `${originalName}_${suffix}`;
      while (issueWith(resolvedName) !== null) {
        suffix += 1;
        resolvedName = `${originalName}_${suffix}`;
      }
      nextSuffix.set(baseLower, suffix + 1);
    }
    takenExact.add(resolvedName);
    if (!takenByLower.has(resolvedName.toLowerCase())) takenByLower.set(resolvedName.toLowerCase(), resolvedName);
    resolutions.push({ itemId: item.id, originalName, resolvedName, conflict });
  }

  return resolutions;
}

/** The tags an imported item is saved with: its source first, so one import can be found again, then its own. */
export function importedItemTags(
  result: Pick<ParsedPasswordManagerImport, 'sourceTag'>,
  item: Pick<ParsedImportItem, 'tags'>,
): string[] {
  return [result.sourceTag, ...item.tags.filter((tag) => tag !== result.sourceTag)];
}

/**
 * Clear every parsed plaintext field value in place so references can be released
 * immediately after sealing or cancelling an import.
 */
export function disposeParsedImport(result: ParsedPasswordManagerImport | null | undefined): void {
  if (!result) return;
  for (const item of result.items) {
    for (const field of item.fields) {
      field.value = '';
    }
  }
}
