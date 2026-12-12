// Pure formatting and error-mapping helpers for Information cocoon simple mode
// and rewrite log views (kept separate from component files for React Fast Refresh).
import type {
  RewriteLogOutcome,
  RewriteLogReason,
  SourceFilterSimpleTool,
} from './sourceFilterApi';

const KNOWN_ERROR_CODES = new Set([
  'invalid_source_filter_mode',
  'invalid_source_filter_simple',
  'invalid_source_filter_tools',
  'invalid_source_filter_model',
  'invalid_source_filter_effort',
  'invalid_source_filter_prompt',
  'invalid_source_filter_on_failure',
  'invalid_parameter',
  'source_filter_log_unavailable',
]);

export function mapSourceFilterError(
  code: string | null,
  t: (key: string, opts?: Record<string, unknown>) => string,
): string | null {
  if (!code) return null;
  if (KNOWN_ERROR_CODES.has(code)) {
    return t(`settings.experimental.sourceFilter.errors.${code}`);
  }
  return t('settings.experimental.sourceFilter.saveFailed');
}

export function toolDisplayLabel(
  tool: SourceFilterSimpleTool | string,
  t: (key: string, opts?: Record<string, unknown>) => string,
): string {
  return t(`settings.experimental.sourceFilter.simple.toolNames.${tool}`, { defaultValue: tool });
}

export function formatRewriteReason(
  outcome: RewriteLogOutcome,
  reason: RewriteLogReason | null,
  t: (key: string, opts?: Record<string, unknown>) => string,
): string {
  const bucket = outcome === 'failed_passed' ? 'failedPassedReason' : 'failedBlockedReason';
  const key = reason ?? 'default';
  return t(`settings.experimental.sourceFilter.log.${bucket}.${key}`, {
    defaultValue: t(`settings.experimental.sourceFilter.log.${bucket}.default`),
  });
}

export function formatRewriteNextStep(
  reason: RewriteLogReason | null,
  t: (key: string, opts?: Record<string, unknown>) => string,
): string | null {
  if (reason === 'invalid_reply' || reason === 'refused') {
    return t('settings.experimental.sourceFilter.log.failedNextStep.prompt');
  }
  if (reason === 'timeout' || reason === 'unavailable' || reason === 'request_failed') {
    return t('settings.experimental.sourceFilter.log.failedNextStep.model');
  }
  return null;
}

export function formatEffortLabel(
  effort: string | null,
  t: (key: string, opts?: Record<string, unknown>) => string,
): string | null {
  if (!effort) return null;
  return t(`chat.picker.effortOptions.${effort}`, { defaultValue: effort });
}

export function formatElapsedSeconds(
  elapsedMs: number,
  t: (key: string, opts?: Record<string, unknown>) => string,
  style: 'short' | 'long' = 'short',
): string {
  const seconds = Math.max(0, elapsedMs / 1000).toFixed(1);
  return t(
    style === 'long'
      ? 'settings.experimental.sourceFilter.log.elapsedSeconds'
      : 'settings.experimental.sourceFilter.log.elapsedShort',
    { seconds },
  );
}

export function formatLogTimestamp(iso: string, language: string): string {
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return iso;
  try {
    return new Intl.DateTimeFormat(language.startsWith('zh') ? 'zh-CN' : 'en-US', {
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      hour12: false,
    }).format(parsed);
  } catch {
    return parsed.toISOString().slice(0, 16).replace('T', ' ');
  }
}
