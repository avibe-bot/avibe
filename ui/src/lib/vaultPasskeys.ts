import type { TFunction } from 'i18next';

import type {
  ApiContextType,
  VaultPasskeyKeySummary,
  VaultPasskeyProviderId,
  VaultPasskeyStatus,
} from '@/context/ApiContext';
import { isTwoPasskeysManagementEnabled } from './vaultTwoPasskeysGate';

const LATIN_EDGE = { start: /^(?=\w)/, end: /(?<=\w)$/ };
const RECORD_ONLY_FIELDS = ['scheme', 'record_meta', 'dek_nonce', 'wrapped_dek'] as const;
const PASSKEY_NAME_TAG_RE = /^[0-9a-f]{4}$/i;

/** Set an ASCII/Latin/digit token cleanly into Chinese prose with surrounding spaces where needed. */
function setIntoZh(name: string): string {
  return name.replace(LATIN_EDGE.start, ' ').replace(LATIN_EDGE.end, ' ');
}

function isZh(language: string): boolean {
  return language.toLowerCase().startsWith('zh');
}

export function isSameLocalDay(aIso: string, bIso: string): boolean {
  const a = new Date(aIso);
  const b = new Date(bIso);
  if (Number.isNaN(a.getTime()) || Number.isNaN(b.getTime())) return false;
  return a.toDateString() === b.toDateString();
}

export function isTodayLocal(iso: string, now = Date.now()): boolean {
  return isSameLocalDay(iso, new Date(now).toISOString());
}

/** A day in the reader's language, with its year once that is a year or more ago. */
export function formatVaultDay(iso: string, language: string, now = Date.now()): string {
  const day = new Date(iso);
  if (Number.isNaN(day.getTime())) return '';
  const old = Math.abs(now - day.getTime()) > 365 * 86_400_000;
  const text = new Intl.DateTimeFormat(language, {
    month: 'long',
    day: 'numeric',
    ...(old ? { year: 'numeric' } : {}),
  }).format(day);
  return isZh(language) ? text.replace(/\d+/g, ' $& ').trim() : text;
}

export function formatVaultClock(iso: string, language: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return '';
  return new Intl.DateTimeFormat(language, {
    hour: 'numeric',
    minute: '2-digit',
    hour12: false,
  }).format(date);
}

/** Human-readable place name for a known provider_id, or null when unrecorded/unknown. */
export function vaultPasskeyPlaceName(
  providerId: VaultPasskeyProviderId | string | null | undefined,
  t: TFunction,
): string | null {
  switch (providerId) {
    case 'apple_passwords':
      return t('vaults.settings.passkey.providers.applePasswords');
    case '1password':
      return '1Password';
    case 'bitwarden':
      return 'Bitwarden';
    case 'dashlane':
      return 'Dashlane';
    case 'proton_pass':
      return 'Proton Pass';
    case 'keepassxc':
      return 'KeePassXC';
    case 'google_password_manager':
      return t('vaults.settings.passkey.providers.googlePasswordManager');
    case 'chrome_mac':
      return t('vaults.settings.passkey.providers.chromeLocal');
    case 'security_key':
      return t('vaults.settings.passkey.providers.securityKey');
    default:
      return null;
  }
}

/** Whether a key was created after places were recorded, yet the browser did not identify its store. */
export function isPasskeyPlaceUnidentified(key: Pick<VaultPasskeyKeySummary, 'provider_id' | 'is_legacy'>): boolean {
  return key.provider_id === 'unknown' || (!key.is_legacy && key.provider_id === null);
}

/** Whether any key in the pair lacks verified independent store identity. */
export function hasUnverifiedPasskeyIndependence(keys: readonly Pick<VaultPasskeyKeySummary, 'independence' | 'provider_id'>[]): boolean {
  return keys.some((key) => key.independence === 'unverified' || key.provider_id === null || key.provider_id === 'unknown');
}

function sharesDateOnlyName(
  key: Pick<VaultPasskeyKeySummary, 'id' | 'provider_id' | 'created_at'>,
  beside: Pick<VaultPasskeyKeySummary, 'id' | 'provider_id' | 'created_at'> | null | undefined,
  t: TFunction,
): boolean {
  if (!beside || beside.id === key.id) return false;
  return !vaultPasskeyPlaceName(key.provider_id, t)
    && !vaultPasskeyPlaceName(beside.provider_id, t)
    && isSameLocalDay(key.created_at, beside.created_at);
}

/**
 * What a passkey is called everywhere (ui/design: kit/vault-keys.ts):
 * the store name when known, else dynamically formatted from that key's own `created_at`
 * in the reader's locale, with `HH:MM` appended when both keys share the same day.
 */
export function formatVaultPasskeyName(
  key: VaultPasskeyKeySummary,
  t: TFunction,
  language: string,
  beside?: VaultPasskeyKeySummary | null,
  now = Date.now(),
): string {
  const place = vaultPasskeyPlaceName(key.provider_id, t);
  if (place) return place;
  const day = formatVaultDay(key.created_at, language, now);
  if (sharesDateOnlyName(key, beside, t)) {
    const time = formatVaultClock(key.created_at, language);
    return t('vaults.settings.passkey.nameFromDateTime', { day, time });
  }
  return t('vaults.settings.passkey.nameFromDate', { day });
}

/**
 * Quiet 4-lowercase-hex tag from the passkey's password-manager name, shown in Settings ONLY
 * when both keys are named by date and share the same local creation day (`sharesDateOnlyName`),
 * matching the exact condition that disambiguates them with `HH:MM`.
 */
export function formatVaultPasskeyNameTag(
  key: Pick<VaultPasskeyKeySummary, 'id' | 'provider_id' | 'created_at' | 'name_tag'>,
  t: TFunction,
  beside?: Pick<VaultPasskeyKeySummary, 'id' | 'provider_id' | 'created_at'> | null,
): string | null {
  if (typeof key.name_tag !== 'string') return null;
  const trimmed = key.name_tag.trim();
  if (!PASSKEY_NAME_TAG_RE.test(trimmed)) return null;
  if (!sharesDateOnlyName(key, beside, t)) return null;
  return trimmed.toLowerCase();
}

/** Passkey name formatted for inline prose: e.g. ` 1Password ` or `「12 月 27 日建的通行密钥」` in zh. */
export function formatVaultPasskeyInText(
  key: VaultPasskeyKeySummary,
  t: TFunction,
  language: string,
  beside?: VaultPasskeyKeySummary | null,
  now = Date.now(),
): string {
  const place = vaultPasskeyPlaceName(key.provider_id, t);
  const name = formatVaultPasskeyName(key, t, language, beside, now);
  if (!isZh(language)) return name;
  return place ? setIntoZh(place) : `「${name}」`;
}

/** Passkey name wrapped in quotes when naming a failing/referenced key at the start of a sentence. */
export function formatVaultPasskeyQuoted(
  key: VaultPasskeyKeySummary,
  t: TFunction,
  language: string,
  beside?: VaultPasskeyKeySummary | null,
  now = Date.now(),
): string {
  const name = formatVaultPasskeyName(key, t, language, beside, now);
  return isZh(language) ? `「${name}」` : `"${name}"`;
}

/**
 * Short label for compact button CTAs (e.g. phone buttons: `用 14:20 那把确认` / `Confirm with 14:20 passkey`).
 */
export function formatVaultPasskeyShort(
  key: VaultPasskeyKeySummary,
  t: TFunction,
  language: string,
  beside?: VaultPasskeyKeySummary | null,
  now = Date.now(),
): string {
  const place = vaultPasskeyPlaceName(key.provider_id, t);
  if (place) return isZh(language) ? setIntoZh(place) : place;
  if (sharesDateOnlyName(key, beside, t)) {
    const time = formatVaultClock(key.created_at, language);
    return isZh(language)
      ? ` ${time} 那把`
      : t('vaults.settings.passkey.shortFromTime', { time });
  }
  const day = formatVaultDay(key.created_at, language, now);
  return isZh(language)
    ? setIntoZh(`${day}那把`)
    : t('vaults.settings.passkey.shortFromDate', { day });
}

/** Whether this passkey has failed a real Protected open attempt (backend records `status: "drifted"` or `"dead"`). */
export function isPasskeyStopped(key: Pick<VaultPasskeyKeySummary, 'status'>): boolean {
  return key.status === 'dead' || key.status === 'drifted';
}

/** Whether a Standard-tier probe flagged potential drift before an actual Protected open failed. */
export function isPasskeyStandardDrifted(key: Pick<VaultPasskeyKeySummary, 'status'>): boolean {
  return key.status === 'standard_drifted';
}

/**
 * The single quiet fact line under a passkey's name in Settings (exact match to approved Show Page,
 * `kit/vault-keys.ts:keyFact`), or `null` when the name is already the creation date and the key
 * has never been verified.
 *
 * - Never displays `last_verified_at` (the last time it worked) as a failure date; reads `drifted_at`
 *   when present and omits the date gracefully when absent.
 * - Uses `验证过` / `Verified` because the server does not distinguish opening from verifying.
 */
export function formatVaultPasskeyFact(
  key: VaultPasskeyKeySummary,
  t: TFunction,
  language: string,
  now = Date.now(),
): string | null {
  if (isPasskeyStopped(key)) {
    if (key.drifted_at) {
      const today = isTodayLocal(key.drifted_at, now);
      return today
        ? t('vaults.settings.passkey.factDeadToday')
        : t('vaults.settings.passkey.factDeadOnDay', { day: formatVaultDay(key.drifted_at, language, now) });
    }
    return t('vaults.settings.passkey.factDeadUndated');
  }
  if (isPasskeyStandardDrifted(key)) {
    if (key.drifted_at) {
      const today = isTodayLocal(key.drifted_at, now);
      return today
        ? t('vaults.settings.passkey.factDriftedToday')
        : t('vaults.settings.passkey.factDriftedOnDay', { day: formatVaultDay(key.drifted_at, language, now) });
    }
    return t('vaults.settings.passkey.factDriftedUndated');
  }
  if (key.last_verified_at) {
    const elapsed = now - new Date(key.last_verified_at).getTime();
    if (Number.isFinite(elapsed) && elapsed >= 0 && elapsed < 5 * 60_000) {
      return t('vaults.settings.passkey.factVerifiedJustNow');
    }
    const today = isTodayLocal(key.last_verified_at, now);
    return today
      ? t('vaults.settings.passkey.factVerifiedToday')
      : t('vaults.settings.passkey.factVerifiedOnDay', { day: formatVaultDay(key.last_verified_at, language, now) });
  }
  // When the key's name is already its creation date (no known store), omit the redundant second line.
  if (!vaultPasskeyPlaceName(key.provider_id, t)) return null;
  const today = isTodayLocal(key.created_at, now);
  return today
    ? t('vaults.settings.passkey.factCreatedToday')
    : t('vaults.settings.passkey.factCreatedOnDay', { day: formatVaultDay(key.created_at, language, now) });
}

export type ParsedWrapMetaCopy = {
  credentialId: string | null;
  index: number;
};

/** Extract ordered passkey copy descriptors from a serialized `wrap_meta` JSON string. */
export function parseWrapMetaCopies(wrapMeta: string | null | undefined): ParsedWrapMetaCopy[] {
  if (!wrapMeta) return [];
  try {
    const parsed = JSON.parse(wrapMeta) as { copies?: unknown };
    if (!Array.isArray(parsed.copies)) return [];
    const result: ParsedWrapMetaCopy[] = [];
    parsed.copies.forEach((copy, index) => {
      if (!copy || typeof copy !== 'object') return;
      const entry = copy as { kind?: unknown; credential_id?: unknown };
      if (entry.kind !== 'passkey') return;
      const cred = typeof entry.credential_id === 'string' && entry.credential_id.length > 0
        ? entry.credential_id
        : null;
      result.push({ credentialId: cred, index });
    });
    return result;
  } catch {
    return [];
  }
}

function canonicalJson(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(',')}]`;
  if (value !== null && typeof value === 'object') {
    const entries = Object.entries(value as Record<string, unknown>).sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0));
    return `{${entries.map(([k, v]) => `${JSON.stringify(k)}:${canonicalJson(v)}`).join(',')}}`;
  }
  return JSON.stringify(value);
}

export type VaultKeyNoticeState =
  | { kind: 'one' }
  | { kind: 'stopped'; failed: VaultPasskeyKeySummary; other: VaultPasskeyKeySummary }
  | { kind: 'drifted'; failed: VaultPasskeyKeySummary; other: VaultPasskeyKeySummary };

export function deriveVaultKeyNoticeState(
  passkey: VaultPasskeyStatus | null | undefined,
  twoPasskeysEnabled = isTwoPasskeysManagementEnabled(),
): VaultKeyNoticeState | null {
  if (!passkey?.configured || !passkey.is_owner) return null;
  const keys = Array.isArray(passkey.keys) ? passkey.keys : [];
  if (keys.length >= 2) {
    const stopped = keys.find(isPasskeyStopped);
    if (stopped) {
      // Only offer "use <other> for now" when the sibling key is NOT also failed.
      const healthyOther = keys.find((key) => key.id !== stopped.id && !isPasskeyStopped(key));
      return healthyOther ? { kind: 'stopped', failed: stopped, other: healthyOther } : null;
    }
    const stdDrifted = keys.find(isPasskeyStandardDrifted);
    if (stdDrifted) {
      const healthyOther = keys.find((key) => key.id !== stdDrifted.id && !isPasskeyStandardDrifted(key));
      return healthyOther ? { kind: 'drifted', failed: stdDrifted, other: healthyOther } : null;
    }
    return null;
  }
  const keyCount = passkey.key_count ?? keys.length;
  if (twoPasskeysEnabled && keyCount === 1 && passkey.single_key_notice_dismissed === false) {
    return { kind: 'one' };
  }
  return null;
}

const vaultPasskeyStatusListeners = new Set<() => void>();

/** Subscribe to passkey drift/verified status updates so top-of-page notices refresh promptly. */
export function subscribeVaultPasskeyStatusChanged(listener: () => void): () => void {
  vaultPasskeyStatusListeners.add(listener);
  return () => {
    vaultPasskeyStatusListeners.delete(listener);
  };
}

export function notifyVaultPasskeyStatusChanged(): void {
  for (const listener of [...vaultPasskeyStatusListeners]) listener();
}

export interface CachedFailoverPasskeyInfo {
  providerId?: string;
  createdAt?: string | null;
  label?: string;
}

let cachedFailoverKeys: CachedFailoverPasskeyInfo[] | null = null;
let cachedFailoverKeySummaries: VaultPasskeyKeySummary[] | null = null;

/** Cache ordered passkey display metadata so sandbox approval/reveal/sign popups and error formatters can name the keys. */
export function setCachedProtectedPasskeyKeys(keys: VaultPasskeyKeySummary[] | null | undefined): void {
  if (!Array.isArray(keys) || keys.length < 2) {
    cachedFailoverKeys = null;
    cachedFailoverKeySummaries = null;
    return;
  }
  cachedFailoverKeySummaries = keys;
  cachedFailoverKeys = keys.map((key) => ({
    providerId: key.is_legacy ? undefined : (key.provider_id ?? undefined),
    createdAt: key.created_at,
  }));
}

export function getCachedProtectedPasskeyKeys(expectedCopyCount: number): CachedFailoverPasskeyInfo[] | undefined {
  if (!cachedFailoverKeys || expectedCopyCount < 2 || cachedFailoverKeys.length !== expectedCopyCount) {
    return undefined;
  }
  return cachedFailoverKeys;
}

/** Return the ordered key summaries ONLY when their length matches `expectedCopyCount` (length guard). */
export function getCachedProtectedPasskeyKeySummaries(
  expectedCopyCount: number,
): VaultPasskeyKeySummary[] | undefined {
  if (
    !cachedFailoverKeySummaries
    || expectedCopyCount < 2
    || cachedFailoverKeySummaries.length !== expectedCopyCount
  ) {
    return undefined;
  }
  return cachedFailoverKeySummaries;
}

export function clearCachedProtectedPasskeyKeys(): void {
  cachedFailoverKeys = null;
  cachedFailoverKeySummaries = null;
}

let activeProtectedWrapMeta: string | null = null;
let activeProtectedRootEpoch = 0;

/** Sync the active Protected Vault root identity from `useProtectedVault` so UI modules avoid importing runtime hooks directly. */
export function setActiveProtectedVaultRoot(wrapMeta: string | null, epoch: number): void {
  activeProtectedWrapMeta = wrapMeta;
  activeProtectedRootEpoch = epoch;
}

/** Ordered passkey copy descriptors for the currently known Protected Vault root. */
export function getProtectedVaultCopies(): ParsedWrapMetaCopy[] {
  return parseWrapMetaCopies(activeProtectedWrapMeta);
}

/** Current base Protected Vault root `wrap_meta` held by this tab, if known. */
export function getProtectedVaultWrapMeta(): string | null {
  return activeProtectedWrapMeta;
}

function canonicalBaseRoot(wrapMeta: string | null | undefined): string | null {
  if (!wrapMeta) return null;
  try {
    const parsed = JSON.parse(wrapMeta) as Record<string, unknown>;
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return null;
    const base: Record<string, unknown> = { ...parsed };
    for (const field of RECORD_ONLY_FIELDS) delete base[field];
    return canonicalJson(base);
  } catch {
    return wrapMeta;
  }
}

export function sameProtectedVaultRoot(a: string | null | undefined, b: string | null | undefined): boolean {
  if (!a || !b) return a === b;
  return canonicalBaseRoot(a) === canonicalBaseRoot(b);
}

/**
 * Verify that `attemptedWrapMeta` still matches BOTH this tab's local root AND the server's
 * uncached active VMK root before mapping a `copyIndex` onto `passkey.keys[]`. Prevents a delayed
 * report after a concurrent replace/revoke from addressing the wrong factor at the same index.
 */
export async function resolveBoundProtectedFactorId(
  api: Partial<Pick<ApiContextType, 'getVaultSettings' | 'getVaultVmk'>>,
  attemptedWrapMeta: string | null | undefined,
  copyIndex: number | undefined,
  expectedRootEpoch: number,
  allowSingleKeyFallback: boolean,
): Promise<string | null> {
  if (!attemptedWrapMeta || typeof api.getVaultSettings !== 'function') return null;
  if (activeProtectedRootEpoch !== expectedRootEpoch) return null;
  if (activeProtectedWrapMeta && !sameProtectedVaultRoot(activeProtectedWrapMeta, attemptedWrapMeta)) return null;

  const [settings, liveVmk] = await Promise.all([
    api.getVaultSettings(),
    typeof api.getVaultVmk === 'function'
      ? api.getVaultVmk({ cache: false }).catch(() => null)
      : Promise.resolve(null),
  ]);

  if (activeProtectedRootEpoch !== expectedRootEpoch) return null;
  if (activeProtectedWrapMeta && !sameProtectedVaultRoot(activeProtectedWrapMeta, attemptedWrapMeta)) return null;
  if (typeof api.getVaultVmk === 'function') {
    if (
      !liveVmk?.ok
      || !liveVmk.exists
      || !liveVmk.wrap_meta
      || !sameProtectedVaultRoot(liveVmk.wrap_meta, attemptedWrapMeta)
    ) {
      return null;
    }
  }

  const passkey = settings?.ok ? settings.passkey : undefined;
  if (!passkey?.is_owner || !Array.isArray(passkey.keys) || passkey.keys.length === 0) return null;
  const rootCopies = parseWrapMetaCopies(attemptedWrapMeta);
  // Length guard: only map `copyIndex` onto `passkey.keys[copyIndex]` when the server's ordered
  // active key list matches the attempted root's passkey copy count. A disabled/missing factor
  // would otherwise shift indices and blame or verify the wrong key!
  if (rootCopies.length === 0 || passkey.keys.length !== rootCopies.length) {
    return null;
  }
  setCachedProtectedPasskeyKeys(passkey.keys);
  if (typeof copyIndex === 'number' && copyIndex >= 0 && copyIndex < passkey.keys.length) {
    return passkey.keys[copyIndex].id;
  }
  if (allowSingleKeyFallback && passkey.keys.length === 1) {
    return passkey.keys[0].id;
  }
  return null;
}

/**
 * Best-effort Owner-only drift notice when a matched passkey copy fails with `passkey_prf_mismatch`.
 * Bound to `attemptedWrapMeta` so a concurrent replace/revoke cannot mark the surviving key drifted.
 */
export async function reportProtectedPasskeyDrifted(
  api: Partial<Pick<ApiContextType, 'getVaultSettings' | 'getVaultVmk' | 'recordVaultPasskeyDrifted'>>,
  copyIndex: number | undefined,
  attemptedWrapMeta: string | null = activeProtectedWrapMeta,
  expectedRootEpoch = activeProtectedRootEpoch,
): Promise<void> {
  if (typeof copyIndex !== 'number' || copyIndex < 0) return;
  if (typeof api.recordVaultPasskeyDrifted !== 'function') return;
  try {
    const factorId = await resolveBoundProtectedFactorId(api, attemptedWrapMeta, copyIndex, expectedRootEpoch, false);
    if (!factorId) return;
    await api.recordVaultPasskeyDrifted({ factor_id: factorId });
    notifyVaultPasskeyStatusChanged();
  } catch {
    // Best-effort drift reporting must never mask the user's unlock failover path.
  }
}

/**
 * Compute canonical `root_sha256` (64 lowercase hex) matching backend `vault_policy.identity_hash(base)`
 * for `POST /api/vault/passkey/verified` when clearing a pending revoke-rollback record.
 */
export async function computeVaultRootSha256(wrapMeta: string | null | undefined): Promise<string | null> {
  if (!wrapMeta || typeof crypto === 'undefined' || !crypto.subtle) return null;
  try {
    const parsed = JSON.parse(wrapMeta) as Record<string, unknown>;
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return null;
    const base: Record<string, unknown> = { ...parsed };
    for (const field of RECORD_ONLY_FIELDS) delete base[field];
    const encoded = new TextEncoder().encode(canonicalJson(base));
    const digest = await crypto.subtle.digest('SHA-256', encoded);
    return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, '0')).join('');
  } catch {
    return null;
  }
}
