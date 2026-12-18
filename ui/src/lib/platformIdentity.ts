import type { PlatformConnectedAccount } from '@/context/ApiContext';

const MAX_ACCOUNT_LABEL_LENGTH = 80;
const WHITESPACE_CONTROL = /[\r\n\t]+/g;
const CONTROL_OR_FORMAT = /[\p{Cc}\p{Cf}]/gu;

/**
 * Normalize untrusted platform account labels into bounded, single-line plain text.
 * React escapes rendered text nodes; this strips control/bidi/format characters
 * and caps length defensively.
 */
export function sanitizeAccountLabel(value: unknown, maxLength = MAX_ACCOUNT_LABEL_LENGTH): string {
  if (typeof value !== 'string') return '';
  const cleaned = value
    .replace(WHITESPACE_CONTROL, ' ')
    .replace(CONTROL_OR_FORMAT, '')
    .replace(/\s+/g, ' ')
    .trim();
  if (!cleaned) return '';
  const chars = Array.from(cleaned);
  return chars.length > maxLength ? chars.slice(0, maxLength).join('').trim() : cleaned;
}

export interface PlatformIdentitySegments {
  first: string;
  second?: string;
}

/**
 * Format a platform's runtime connected-account payload into display segments:
 * - Slack: workspace · bot
 * - Discord: bot username / bot name
 * - Telegram: @username · bot
 * - Lark/Feishu: app/workspace · bot (or single verified name)
 * - WeChat: paired account name when present
 */
export function formatPlatformIdentity(
  platform: string,
  account?: PlatformConnectedAccount | null,
): PlatformIdentitySegments | null {
  if (!account) return null;

  const workspace = sanitizeAccountLabel(account.workspace_name);
  const botName = sanitizeAccountLabel(account.bot_name);
  const botUsername = sanitizeAccountLabel(account.bot_username);

  let first: string;
  let second = '';

  if (platform === 'slack') {
    first = workspace;
    second = botName;
  } else if (platform === 'discord') {
    first = botUsername || botName;
  } else if (platform === 'telegram') {
    const bareHandle = botUsername.replace(/^@+/, '').trim();
    first = bareHandle ? `@${bareHandle}` : '';
    second = botName;
  } else if (platform === 'lark' || platform === 'feishu') {
    first = workspace;
    second = botName && botName !== workspace ? botName : '';
  } else if (platform === 'wechat') {
    first = botName || botUsername || workspace;
  } else {
    first = workspace;
    const candidate = botName || botUsername;
    second = candidate && candidate !== workspace ? candidate : '';
  }

  if (first && second) return { first, second };
  if (first) return { first };
  if (second) return { first: second };
  return null;
}

/**
 * Extract bounded plain-text [team, user] labels from `/api/slack/auth_test`
 * (which returns `{ ok: true, response: { team, user, ... } }`).
 */
export function formatSlackValidationIdentity(authResult: unknown): string[] {
  if (!authResult || typeof authResult !== 'object') return [];
  const record = authResult as Record<string, unknown>;
  const payload =
    record.response && typeof record.response === 'object'
      ? (record.response as Record<string, unknown>)
      : record;
  const team = sanitizeAccountLabel(payload.team);
  const user = sanitizeAccountLabel(payload.user);
  return [team, user].filter(Boolean);
}
