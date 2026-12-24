import type { TranslationKey } from '@/i18n/types';

/** Translation key for a successful `/api/running-agents/end` response. */
export function endRunningAgentSuccessToastKey(result: { quota_wait_remains?: boolean }): TranslationKey {
  return result.quota_wait_remains ? 'agents.running.endedQuotaWaitToast' : 'agents.running.endedToast';
}

/** Translation key for a failed `/api/running-agents/end` attempt; never surfaces raw codes. */
export function endRunningAgentFailureToastKey(code?: string | null): TranslationKey {
  return code === 'stop_failed'
    ? 'agents.running.stopUnconfirmedToast'
    : 'agents.running.endFailedToast';
}
