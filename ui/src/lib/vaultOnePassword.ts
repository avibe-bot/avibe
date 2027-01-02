import type { TFunction } from 'i18next';

import type { VaultSecret, VaultSourceSummary } from '@/context/ApiContext';

export const OP_SERVICE_ACCOUNT_CREATE_URL =
  'https://start.1password.com/developer-tools/infrastructure-secrets/serviceaccount/';
export const OP_SERVICE_ACCOUNT_DIRECTORY_URL =
  'https://start.1password.com/developer-tools/directory';

export type OnePasswordAccountState =
  | 'ok'
  | 'unreachable'
  | 'limit'
  | 'refused'
  | 'cannot-open'
  | 'error';

export function isOnePasswordSecret(secret: Pick<VaultSecret, 'source'> | null | undefined): boolean {
  return secret?.source === 'op-reference';
}

export function accountStateFromCode(code: string | null | undefined): OnePasswordAccountState {
  if (!code) return 'ok';
  switch (code) {
    case 'unreachable':
      return 'unreachable';
    case 'limit':
      return 'limit';
    case 'token_refused':
    case 'revoked':
      return 'refused';
    case 'cannot_open':
      return 'cannot-open';
    default:
      return 'error';
  }
}

export function isTokenRefusedCode(code: string | null | undefined): boolean {
  return code === 'token_refused' || code === 'revoked';
}

/** Format `retry_after_secs` as local clock time (e.g. `明天 08:13` / `08:13 tomorrow`). */
export function formatRetryUntil(
  retryAfterSecs: number | undefined,
  t: TFunction,
  nowMs: number = Date.now(),
): string | null {
  if (retryAfterSecs == null || !Number.isFinite(retryAfterSecs) || retryAfterSecs <= 0) {
    return null;
  }
  const now = new Date(nowMs);
  const target = new Date(nowMs + retryAfterSecs * 1000);
  const pad = (n: number) => String(n).padStart(2, '0');
  const time = `${pad(target.getHours())}:${pad(target.getMinutes())}`;

  const sameDay =
    target.getFullYear() === now.getFullYear() &&
    target.getMonth() === now.getMonth() &&
    target.getDate() === now.getDate();
  if (sameDay) return time;

  const tomorrow = new Date(now.getFullYear(), now.getMonth(), now.getDate() + 1);
  const isTomorrow =
    target.getFullYear() === tomorrow.getFullYear() &&
    target.getMonth() === tomorrow.getMonth() &&
    target.getDate() === tomorrow.getDate();
  if (isTomorrow) return t('vaults.onepassword.tomorrowTime', { time });

  return `${pad(target.getMonth() + 1)}-${pad(target.getDate())} ${time}`;
}

/**
 * Disambiguate vault titles across connected 1Password accounts.
 * A second account with a vault of the same name renders as `<title> · 2`.
 */
export function displayVaultTitles(sources: readonly VaultSourceSummary[]): Map<string, string> {
  const seen = new Map<string, number>();
  const labels = new Map<string, string>();
  for (const source of sources) {
    for (const vault of source.vaults) {
      const count = (seen.get(vault.title) ?? 0) + 1;
      seen.set(vault.title, count);
      const label = count === 1 ? vault.title : `${vault.title} · ${count}`;
      labels.set(`${source.source_id}:${vault.id}`, label);
    }
  }
  return labels;
}

/** Format multiple vault names for the disconnect confirmation sentence. */
export function formatVaultList(vaults: readonly string[], language: string): string {
  const isZh = language.toLowerCase().startsWith('zh');
  if (isZh) {
    const quoted = vaults.map((name) => `「${name}」`);
    if (quoted.length <= 1) return quoted[0] ?? '';
    if (quoted.length === 2) return `${quoted[0]}和${quoted[1]}`;
    return `${quoted.slice(0, -1).join('、')}和${quoted[quoted.length - 1]}`;
  }
  const quoted = vaults.map((name) => `“${name}”`);
  if (quoted.length <= 1) return quoted[0] ?? '';
  if (quoted.length === 2) return `${quoted[0]} and ${quoted[1]}`;
  return `${quoted.slice(0, -1).join(', ')} and ${quoted[quoted.length - 1]}`;
}

/**
 * Same host validation as `vault-secret-form.tsx` / `_host_allowed` in `vibe/cli.py`:
 * bare hostname, leading-dot subdomain entry, or IPv6 literal without brackets/port/scheme/path.
 */
export function normalizeVaultAllowedHost(raw: string): string | null {
  const host = raw.trim().toLowerCase();
  if (!host) return null;
  if (host.includes(':')) {
    try {
      return new URL(`http://[${host}]/`).hostname ? host : null;
    } catch {
      return null;
    }
  }
  const core = host.startsWith('.') ? host.slice(1) : host;
  const label = '[a-z0-9](?:[a-z0-9-]*[a-z0-9])?';
  return new RegExp(`^${label}(?:\\.${label})*$`).test(core) ? host : null;
}

const ACCOUNT_ERROR_KEYS = {
  helper_unavailable: 'vaults.onepassword.errors.helper_unavailable',
  agent_required: 'vaults.onepassword.errors.agent_required',
  too_many_vaults: 'vaults.onepassword.errors.too_many_vaults',
  too_large: 'vaults.onepassword.errors.too_large',
  list_too_large: 'vaults.onepassword.errors.list_too_large',
  not_found: 'vaults.onepassword.errors.not_found',
  wrong_kind: 'vaults.onepassword.errors.wrong_kind',
  failed: 'vaults.onepassword.errors.failed',
} as const;

type KnownOnePasswordErrorCode = keyof typeof ACCOUNT_ERROR_KEYS;

function isKnownOnePasswordErrorCode(code: string): code is KnownOnePasswordErrorCode {
  return Object.prototype.hasOwnProperty.call(ACCOUNT_ERROR_KEYS, code);
}

/**
 * Translate a persisted account-level `last_code` from `GET /api/vault/secrets`
 * (which carries only the code, not a localized message). Never displays a raw identifier.
 */
export function onePasswordAccountErrorMessage(
  t: TFunction,
  code: string | null | undefined,
): string {
  if (code && isKnownOnePasswordErrorCode(code)) {
    return t(ACCOUNT_ERROR_KEYS[code]);
  }
  if (code === 'avault_authorization_required') {
    return t('errors.avault_authorization_required', {
      defaultValue: t('vaults.onepassword.errors.failed'),
    });
  }
  return t('vaults.onepassword.errors.failed');
}

export type OnePasswordOriginSummary = {
  title: string;
  vaultTitle: string;
};

type MemberFieldWithOrigin = {
  name?: string;
  onepassword?: { title?: unknown; vault_title?: unknown } | null;
};

/**
 * Extract untrusted 1Password entry title and vault title from an approval/request card's
 * `grant_options[].member_fields[]` entry matching `name`. Absent on local secrets.
 */
export function onePasswordMemberOrigin(
  grantOptions: ReadonlyArray<{ member_fields?: ReadonlyArray<MemberFieldWithOrigin> }> | undefined,
  name: string | null | undefined,
): OnePasswordOriginSummary | null {
  if (!name || !grantOptions?.length) return null;
  for (const opt of grantOptions) {
    const match = opt.member_fields?.find((member) => member.name === name);
    const op = match?.onepassword;
    if (
      op &&
      typeof op.title === 'string' &&
      op.title.trim() !== '' &&
      typeof op.vault_title === 'string' &&
      op.vault_title.trim() !== ''
    ) {
      return { title: op.title, vaultTitle: op.vault_title };
    }
  }
  return null;
}

/** Turn a backend 1Password error response into a user-facing line. */
export function onePasswordErrorMessage(
  t: TFunction,
  error: { code?: string | null; message?: string | null; retry_after_secs?: number } | null | undefined,
  nowMs: number = Date.now(),
): string {
  const code = error?.code ?? null;
  if (isTokenRefusedCode(code)) return t('vaults.onepassword.tokenRefused');
  if (code === 'unreachable') return t('vaults.onepassword.noticeUnreachable');
  if (code === 'limit') {
    const until = formatRetryUntil(error?.retry_after_secs, t, nowMs);
    return until
      ? t('vaults.onepassword.noticeLimit', { until })
      : t('vaults.onepassword.noticeLimitSoon');
  }
  if (code === 'vault_gone') return t('vaults.onepassword.vaultGone');
  if (code === 'cannot_open') return t('vaults.onepassword.noticeCannotOpen');
  if (error?.message && error.message.trim() && error.message.trim() !== code) {
    return error.message;
  }
  if (code) return onePasswordAccountErrorMessage(t, code);
  return t('vaults.onepassword.errors.failed');
}
