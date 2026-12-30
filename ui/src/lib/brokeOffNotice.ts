import type { WorkbenchMessage } from '../context/ApiContext';

import { isBackendFailureNotice, pendingQuotaContinuationId } from './chatMessageTypes';
import { hasQuotaNotice } from './quotaNotice';
import { workspaceNoticeSource } from './workspaceNoticeSource';

const LEADING_BROKE_OFF_CROSS_RE = /^\u274C\uFE0F?\s*/;

/**
 * True when a notify pill reports that this chat's own work broke off on an error
 * (drawn with the "Interrupted" / 「中断了」 label rather than "Notify" / 「通知」).
 * Shared by `ChatMessageRow` and `chatFind` so display and in-chat Find stay aligned.
 */
export function isBrokeOffNotice(message: WorkbenchMessage): boolean {
  return isBackendFailureNotice(message)
    && typeof message.metadata?.turn_id === 'string'
    && message.metadata?.replayed !== true
    && message.metadata?.detached !== true
    && workspaceNoticeSource(message) === null
    && pendingQuotaContinuationId(message) === null
    && !hasQuotaNotice(message);
}

/**
 * Drop a single leading ❌ (with or without U+FE0F) and trailing spaces from the
 * drawn body of a `brokeOff` notice, where the bell and 「中断了」 label already say
 * the same thing. Any ❌ further inside the text stays untouched.
 */
export function stripBrokeOffLeadingCross(text: string): string {
  return text.replace(LEADING_BROKE_OFF_CROSS_RE, '');
}
