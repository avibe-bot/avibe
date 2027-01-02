import type { TFunction } from 'i18next';

import { canCarryQuotaNotice } from './chatMessageTypes';

const EN_MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'] as const;
const HAS_TZ_RE = /(?:Z|[+-]\d{2}:?\d{2})$/i;

type QuotaNoticeCandidate = {
  type: string;
  author: string;
  source?: string | null;
  metadata?: Record<string, unknown> | null;
  content?: unknown;
};

type QuotaNoticePayload = {
  source: string;
  waiting: boolean;
  resetAt: string | null;
  /** Not its quota: the provider could not be reached. */
  away: boolean;
};

function readQuotaNotice(message: QuotaNoticeCandidate): QuotaNoticePayload | null {
  if (!canCarryQuotaNotice(message)) return null;
  const content = message.content;
  if (!content || typeof content !== 'object') return null;
  const raw = content as {
    quota_notice?: { source?: unknown; waiting?: unknown; reset_at?: unknown; away?: unknown };
    quota_continuation?: { state?: unknown; source?: unknown; reset_at?: unknown; away?: unknown };
  };
  const notice = raw.quota_notice;
  if (notice && typeof notice === 'object' && typeof notice.source === 'string' && notice.source) {
    return {
      source: notice.source,
      waiting: notice.waiting === true,
      resetAt: typeof notice.reset_at === 'string' ? notice.reset_at : null,
      away: notice.away === true,
    };
  }
  const continuation = raw.quota_continuation;
  if (
    continuation
    && typeof continuation === 'object'
    && continuation.state === 'pending'
    && typeof continuation.source === 'string'
    && continuation.source
  ) {
    return {
      source: continuation.source,
      waiting: true,
      resetAt: typeof continuation.reset_at === 'string' ? continuation.reset_at : null,
      away: continuation.away === true,
    };
  }
  return null;
}

/** The cut of a chat that waits for a provider that is away. He may try at any time, so its notice keeps Retry. */
export function providerAwayCut(message: QuotaNoticeCandidate): string | null {
  const wait = canCarryQuotaNotice(message)
    ? (message.content as { quota_continuation?: Record<string, unknown> } | null)?.quota_continuation
    : undefined;
  return wait?.state === 'pending' && wait.away === true && typeof wait.cut_turn_id === 'string' ? wait.cut_turn_id : null;
}

function parseFutureLocalReset(resetAt: string | null): Date | null {
  if (!resetAt || !HAS_TZ_RE.test(resetAt)) return null;
  const parsed = new Date(resetAt);
  const ts = parsed.getTime();
  if (Number.isNaN(ts) || ts <= Date.now()) return null;
  return parsed;
}

/** True when `message` carries a structured quota notice rendered in place of stored text. */
export function hasQuotaNotice(message: QuotaNoticeCandidate): boolean {
  return readQuotaNotice(message) !== null;
}

/**
 * Render a quota failure notice in the device's local timezone from ``reset_at``.
 * Returns ``null`` for non-quota notices and legacy stored lines that carry no
 * structured quota notice payload, leaving their stored text untouched.
 */
export function formatQuotaNoticeBody(
  message: QuotaNoticeCandidate,
  t: TFunction,
  language: string,
  { timed = true }: { timed?: boolean } = {},
): string | null {
  const payload = readQuotaNotice(message);
  if (!payload) return null;
  // In a topic nothing goes on by itself unless the row says so, and there is no Retry beside it.
  if (message.type === 'error' && !payload.waiting) {
    return t('chat.quotaNotice.writeAgain', { line: quotaLine(payload, t, language, timed) });
  }
  return quotaLine(payload, t, language, timed);
}

function quotaLine(payload: QuotaNoticePayload, t: TFunction, language: string, timed: boolean): string {
  if (payload.away) {
    return t(payload.waiting ? 'chat.quotaNotice.awayWaiting' : 'chat.quotaNotice.away', { source: payload.source });
  }
  const reset = timed ? parseFutureLocalReset(payload.resetAt) : null;
  if (!reset) {
    return t(payload.waiting ? 'chat.quotaNotice.waiting' : 'chat.quotaNotice.plain', {
      source: payload.source,
    });
  }
  const isZh = (language || '').toLowerCase().startsWith('zh');
  const pad = (n: number) => String(n).padStart(2, '0');
  const month = isZh ? String(reset.getMonth() + 1) : EN_MONTHS[reset.getMonth()];
  const day = reset.getDate();
  const time = `${pad(reset.getHours())}:${pad(reset.getMinutes())}`;
  return t(payload.waiting ? 'chat.quotaNotice.waitingReset' : 'chat.quotaNotice.plainReset', {
    source: payload.source,
    month,
    day,
    time,
  });
}
