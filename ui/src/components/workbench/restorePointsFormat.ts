// Pure formatting and error-mapping helpers for Vibey restore points (Chat surface).
// Renders structured default labels from kind + created_at + label_params in the
// reader's language and local time zone (docs/plans/vibey-restore-points.md).
import type {
  RestorePointEntry,
  RestorePointKind,
  RestorePointTargetDescriptor,
} from './restorePointsApi';

type Translate = (key: string, opts?: Record<string, unknown>) => string;

const KNOWN_ERROR_CODES = new Set([
  'limit',
  'feature_off',
  'busy',
  'stale_head',
  'unavailable',
  'archived',
  'not_found',
  'not_vibey',
  'not_owner',
  'invalid_payload',
]);

export function mapRestorePointError(code: string | null | undefined, t: Translate): string {
  if (code && KNOWN_ERROR_CODES.has(code)) {
    return t(`chat.restorePoints.errors.${code}`);
  }
  return t('chat.restorePoints.errors.unavailable');
}

function startOfLocalDay(date: Date): number {
  return new Date(date.getFullYear(), date.getMonth(), date.getDate()).getTime();
}

function formatClock(date: Date): string {
  const hh = String(date.getHours()).padStart(2, '0');
  const mm = String(date.getMinutes()).padStart(2, '0');
  return `${hh}:${mm}`;
}

/**
 * Relative day + clock formatting matching Avibe's UI style:
 *   zh: "今天 01:52", "昨天 23:10", "周四 18:20", "11/28 18:20"
 *   en: "Today 01:52", "Yesterday 23:10", "Thu 18:20", "Nov 28, 18:20"
 */
export function formatRestorePointTime(
  iso: string,
  locale: string,
  t: Translate,
  nowMs: number = Date.now(),
): string {
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return iso;
  const now = new Date(nowMs);
  const diffDays = Math.round((startOfLocalDay(now) - startOfLocalDay(parsed)) / 86_400_000);
  const clock = formatClock(parsed);
  if (diffDays === 0) {
    return t('chat.restorePoints.timeToday', { time: clock });
  }
  if (diffDays === 1) {
    return t('chat.restorePoints.timeYesterday', { time: clock });
  }
  const resolvedLocale = locale.startsWith('zh') ? 'zh-CN' : 'en-US';
  if (diffDays > 1 && diffDays < 7) {
    try {
      const weekday = new Intl.DateTimeFormat(resolvedLocale, { weekday: 'short' }).format(parsed);
      return `${weekday} ${clock}`;
    } catch {
      // Fall through to month/day below.
    }
  }
  try {
    const sameYear = parsed.getFullYear() === now.getFullYear();
    const datePart = new Intl.DateTimeFormat(resolvedLocale, {
      ...(sameYear ? {} : { year: 'numeric' }),
      month: locale.startsWith('zh') ? '2-digit' : 'short',
      day: locale.startsWith('zh') ? '2-digit' : 'numeric',
    }).format(parsed);
    return locale.startsWith('zh') ? `${datePart} ${clock}` : `${datePart}, ${clock}`;
  } catch {
    return `${parsed.toISOString().slice(0, 10)} ${clock}`;
  }
}

function formatDescriptorLabel(
  descriptor: RestorePointTargetDescriptor,
  nestedTarget: RestorePointTargetDescriptor | null | undefined,
  locale: string,
  t: Translate,
  nowMs: number,
): string {
  if (descriptor.label && descriptor.label.trim()) {
    return descriptor.label.trim();
  }
  const time = formatRestorePointTime(descriptor.created_at, locale, t, nowMs);
  return formatStructuredKindLabel(descriptor.kind, time, nestedTarget, null, locale, t, nowMs);
}

function formatStructuredKindLabel(
  kind: RestorePointKind,
  time: string,
  target: RestorePointTargetDescriptor | null | undefined,
  nestedTarget: RestorePointTargetDescriptor | null | undefined,
  locale: string,
  t: Translate,
  nowMs: number,
): string {
  if (kind === 'manual') {
    return t('chat.restorePoints.defaultLabelManual', { time });
  }
  if (kind === 'auto_before_edit') {
    return t('chat.restorePoints.defaultLabelBeforeEdit', { time });
  }
  if (target) {
    // One level of nested automatic descriptor is expanded; deeper names abbreviate by time.
    const targetLabel = formatDescriptorLabel(target, nestedTarget, locale, t, nowMs);
    return t('chat.restorePoints.defaultLabelBeforeReturn', { label: targetLabel, time });
  }
  return t('chat.restorePoints.defaultLabelBeforeReturnFallback', { time });
}

export function formatRestorePointLabel(
  point: Pick<RestorePointEntry, 'kind' | 'label' | 'label_params' | 'created_at'>,
  locale: string,
  t: Translate,
  nowMs: number = Date.now(),
): string {
  if (point.label && point.label.trim()) {
    return point.label.trim();
  }
  const time = formatRestorePointTime(point.created_at, locale, t, nowMs);
  return formatStructuredKindLabel(
    point.kind,
    time,
    point.label_params?.target ?? null,
    point.label_params?.target_params ?? null,
    locale,
    t,
    nowMs,
  );
}

/**
 * Row title without the timestamp (the timeline meta line already renders `time · tokens`).
 * Named points return the person's label; unnamed points use the short structured kind name
 * (`手动`, `改写前`, `回到「…」前`, `回到前`).
 */
export function formatRestorePointRowName(
  point: Pick<RestorePointEntry, 'kind' | 'label' | 'label_params' | 'created_at'>,
  locale: string,
  t: Translate,
  nowMs: number = Date.now(),
): string {
  if (point.label && point.label.trim()) {
    return point.label.trim();
  }
  if (point.kind === 'manual') {
    return t('chat.restorePoints.rowLabelManual');
  }
  if (point.kind === 'auto_before_edit') {
    return t('chat.restorePoints.rowLabelBeforeEdit');
  }
  const target = point.label_params?.target ?? null;
  if (target) {
    const targetLabel = formatDescriptorLabel(
      target,
      point.label_params?.target_params ?? null,
      locale,
      t,
      nowMs,
    );
    return t('chat.restorePoints.rowLabelBeforeReturn', { label: targetLabel });
  }
  return t('chat.restorePoints.rowLabelBeforeReturnFallback');
}

export function formatRestorePointTokens(tokens: number, locale: string, t: Translate): string {
  const safe = Math.max(0, Math.round(tokens));
  if (locale.startsWith('zh')) {
    if (safe >= 10_000) {
      return t('chat.restorePoints.tokensLarge', { count: (safe / 10_000).toFixed(1) });
    }
    if (safe >= 1_000) {
      return t('chat.restorePoints.tokensK', { count: (safe / 1_000).toFixed(1) });
    }
    return t('chat.restorePoints.tokensExact', { count: safe });
  }
  if (safe >= 10_000) {
    return t('chat.restorePoints.tokensLarge', { count: Math.round(safe / 1_000).toString() });
  }
  if (safe >= 1_000) {
    return t('chat.restorePoints.tokensK', { count: (safe / 1_000).toFixed(1) });
  }
  return t('chat.restorePoints.tokensExact', { count: safe });
}

function formatEstimateUsd(costUsd: number): string {
  if (costUsd <= 0) return '$0.00';
  if (costUsd < 0.01) return '<$0.01';
  return `$${costUsd.toFixed(2)}`;
}

export function formatRestorePointCostLine(
  tokens: number,
  costUsd: number | null,
  locale: string,
  t: Translate,
): string {
  const tokenText = formatRestorePointTokens(tokens, locale, t);
  if (costUsd !== null && Number.isFinite(costUsd)) {
    return t('chat.restorePoints.costWithPrice', {
      tokens: tokenText,
      cost: formatEstimateUsd(costUsd),
    });
  }
  return t('chat.restorePoints.costTokensOnly', { tokens: tokenText });
}
