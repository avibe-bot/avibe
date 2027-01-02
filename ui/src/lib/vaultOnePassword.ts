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

/**
 * Format `retry_after_secs` as local clock time (e.g. `明天 08:13` / `08:13 tomorrow`).
 * The target instant is anchored to `baseMs` (when the response arrived) so it never drifts,
 * while same-day vs tomorrow is evaluated against the page's current clock `nowMs`.
 */
export function formatRetryUntil(
  retryAfterSecs: number | undefined,
  t: TFunction,
  nowMs: number = Date.now(),
  baseMs: number = nowMs,
): string | null {
  if (retryAfterSecs == null || !Number.isFinite(retryAfterSecs) || retryAfterSecs <= 0) {
    return null;
  }
  const targetMs = baseMs + retryAfterSecs * 1000;
  if (targetMs <= nowMs) return null;

  const now = new Date(nowMs);
  const target = new Date(targetMs);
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
 * Disambiguate vault titles across connected 1Password accounts (and within a single token).
 * A second vault of the same name renders as `<title> · 2`.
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

export type OnePasswordErrorShape = {
  code?: string | null;
  retry_after_secs?: number;
};

/** Extract ONLY structured code & retry_after_secs from a response or thrown error. Never reads Error.message. */
export function extractOnePasswordError(err: unknown): OnePasswordErrorShape {
  if (typeof err !== 'object' || err === null) return {};
  const payload =
    'payload' in err && typeof err.payload === 'object' && err.payload !== null
      ? (err.payload as Record<string, unknown>)
      : (err as Record<string, unknown>);
  const code =
    typeof payload.code === 'string'
      ? payload.code
      : 'code' in err && typeof (err as { code?: unknown }).code === 'string'
        ? (err as { code: string }).code
        : undefined;
  const retry = typeof payload.retry_after_secs === 'number' ? payload.retry_after_secs : undefined;
  return { code, retry_after_secs: retry };
}

/**
 * A. Account banner above a token's groups: never shows a single-entry sentence ("这个条目")
 * above whole groups, and never displays a raw error code identifier.
 */
export function onePasswordAccountErrorMessage(
  t: TFunction,
  code: string | null | undefined,
): string {
  if (code === 'too_large') return t('vaults.onepassword.errors.list_too_large');
  if (code === 'pipe_untrusted') return t('vaults.onepassword.errors.pipe_untrusted');
  if (code === 'session_unavailable') return t('vaults.onepassword.errors.session_unavailable');
  if (code === 'helper_unavailable') return t('vaults.onepassword.errors.helper_unavailable');
  if (code === 'agent_required') return t('vaults.onepassword.errors.agent_required');
  if (code === 'avault_authorization_required') {
    return t('errors.avault_authorization_required', {
      defaultValue: t('vaults.onepassword.noticeFailed'),
    });
  }
  return t('vaults.onepassword.noticeFailed');
}

/**
 * C. Opened entry (`POST /api/vault/sources/item`): maps codes to entry-scoped sentences.
 * Never displays the paste-token sentence or any raw Error.message.
 */
export function onePasswordEntryErrorMessage(
  t: TFunction,
  error: OnePasswordErrorShape | null | undefined,
  nowMs: number = Date.now(),
): string {
  switch (error?.code) {
    case 'token_refused':
    case 'revoked':
      return t('vaults.onepassword.noticeRefused');
    case 'cannot_open':
      return t('vaults.onepassword.noticeCannotOpen');
    case 'unreachable':
      return t('vaults.onepassword.entryUnreachable');
    case 'limit': {
      const until = formatRetryUntil(error?.retry_after_secs, t, nowMs);
      return until
        ? t('vaults.onepassword.noticeLimit', { until })
        : t('vaults.onepassword.noticeLimitSoon');
    }
    case 'member_limit':
      return t('vaults.onepassword.errors.member_limit');
    case 'not_found':
      return t('vaults.onepassword.errors.not_found');
    case 'too_large':
      return t('vaults.onepassword.errors.too_large');
    case 'busy':
      return t('vaults.onepassword.errors.busy');
    case 'memory_limit':
      return t('vaults.onepassword.errors.memory_limit');
    case 'helper_unavailable':
      return t('vaults.onepassword.errors.helper_unavailable');
    case 'agent_required':
      return t('vaults.onepassword.errors.agent_required');
    case 'pipe_untrusted':
      return t('vaults.onepassword.errors.pipe_untrusted');
    case 'session_unavailable':
      return t('vaults.onepassword.errors.session_unavailable');
    case 'vault_gone':
      return t('vaults.onepassword.vaultGone');
    case 'wrong_kind':
      return t('vaults.onepassword.errors.wrong_kind');
    default:
      return t('vaults.onepassword.errors.failed');
  }
}

/**
 * D. Connect & 换令牌 dialog (`POST /api/vault/sources/{challenge,connect}`):
 * maps codes to connect-scoped sentences. Every unknown code, empty reply, or thrown Error
 * (including fingerprint mismatch or network failure) becomes `connectFailed`.
 */
export function onePasswordConnectErrorMessage(
  t: TFunction,
  error: OnePasswordErrorShape | null | undefined,
  nowMs: number = Date.now(),
): string {
  switch (error?.code) {
    case 'token_refused':
    case 'revoked':
      return t('vaults.onepassword.tokenRefused');
    case 'too_many_vaults':
      return t('vaults.onepassword.errors.too_many_vaults');
    case 'too_large':
      return t('vaults.onepassword.errors.list_too_large');
    case 'limit': {
      const until = formatRetryUntil(error?.retry_after_secs, t, nowMs);
      return until
        ? t('vaults.onepassword.noticeLimit', { until })
        : t('vaults.onepassword.noticeLimitSoon');
    }
    case 'busy':
      return t('vaults.onepassword.errors.busy');
    case 'helper_unavailable':
      return t('vaults.onepassword.errors.helper_unavailable');
    case 'agent_required':
      return t('vaults.onepassword.errors.agent_required');
    case 'pipe_untrusted':
      return t('vaults.onepassword.errors.pipe_untrusted');
    case 'session_unavailable':
      return t('vaults.onepassword.errors.session_unavailable');
    case 'unreachable':
      return t('vaults.onepassword.connectUnreachable');
    default:
      return t('vaults.onepassword.connectFailed');
  }
}

export const MAX_OP_APPROVAL_TITLE_CHARS = 120;

export type OnePasswordOriginSummary = {
  title: string;
  vaultTitle: string;
};

/**
 * Cap an untrusted 1Password entry title to at most 120 code points for approval/request cards.
 * Backend performs title cleaning once; the page only isolates with `<bdi>` and cuts length.
 */
export function clipOnePasswordApprovalTitle(title: string): string {
  const chars = Array.from(title);
  if (chars.length <= MAX_OP_APPROVAL_TITLE_CHARS) return title;
  return `${chars.slice(0, MAX_OP_APPROVAL_TITLE_CHARS).join('')}…`;
}

type MemberFieldWithOrigin = {
  name?: string;
  onepassword?: { title?: unknown; vault_title?: unknown; vault_display_title?: unknown } | null;
};

/**
 * Extract untrusted 1Password entry title and vault display label from an approval/request card's
 * `grant_options[].member_fields[]` entry matching `name`. Prefers backend-disambiguated
 * `vault_display_title` (e.g. `Avibe · 2`) when present, falling back to `vault_title`.
 * Absent on local secrets.
 */
export function onePasswordMemberOrigin(
  grantOptions: ReadonlyArray<{ member_fields?: ReadonlyArray<MemberFieldWithOrigin> }> | undefined,
  name: string | null | undefined,
): OnePasswordOriginSummary | null {
  if (!name || !grantOptions?.length) return null;
  for (const opt of grantOptions) {
    const match = opt.member_fields?.find((member) => member.name === name);
    const op = match?.onepassword;
    const vaultTitle =
      typeof op?.vault_display_title === 'string' && op.vault_display_title.trim() !== ''
        ? op.vault_display_title
        : typeof op?.vault_title === 'string' && op.vault_title.trim() !== ''
          ? op.vault_title
          : '';
    if (op && typeof op.title === 'string' && op.title.trim() !== '' && vaultTitle !== '') {
      return { title: op.title, vaultTitle };
    }
  }
  return null;
}
