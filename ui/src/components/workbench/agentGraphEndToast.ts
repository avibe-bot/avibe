import type { TranslationKey } from '@/i18n/types';

/** Translation key for a successful `/api/running-agents/end` response. */
export function endRunningAgentSuccessToastKey(result: { quota_wait_remains?: boolean }): TranslationKey {
  return result.quota_wait_remains ? 'agents.running.endedQuotaWaitToast' : 'agents.running.endedToast';
}

/**
 * Translation key for a failed Stop / Disconnect / Kill attempt.
 * Once the end request was sent, the outcome cannot be confirmed; only a failure
 * before sending (reading the running-agents list) can truthfully say it didn't stop.
 */
export function endRunningAgentFailureToastKey(requestSent: boolean): TranslationKey {
  return requestSent
    ? 'agents.running.stopUnconfirmedToast'
    : 'agents.running.endFailedToast';
}
