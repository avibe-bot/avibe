import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { useApi, type WorkbenchSession } from '../../context/ApiContext';
import { useToast } from '../../context/ToastContext';
import { useWorkbenchProjectsActions } from '../../context/WorkbenchProjectsContext';
import type { TopicRowData } from '../../lib/topicList/types';
import { isSessionReadOnly } from './sessionArchived';

export type SessionLeaveAction = 'end' | 'archive' | null;

/**
 * Which action removes `session` from the live list:
 * - `'end'` for a writable partner topic (`visibility === 'topic'`), which leaves immediately with Undo;
 * - `'archive'` for a writable ordinary chat, which asks via ArchiveSessionDialog;
 * - `null` when read-only, a Bot's main conversation, or lacking write/lifecycle rights.
 *
 * Shared by `useSessionActions` (row menu & chat header) and topic row swipe so they can never diverge.
 */
export function sessionLeaveAction(
  session: WorkbenchSession | null,
  options: { writable?: boolean; lifecycleWritable?: boolean; botSession?: boolean } = {},
): SessionLeaveAction {
  const { writable = true, lifecycleWritable = writable, botSession = false } = options;
  if (!writable || !lifecycleWritable || botSession || !session || isSessionReadOnly(session)) {
    return null;
  }
  return session.visibility === 'topic' ? 'end' : 'archive';
}

/** Same leave-list predicate for a topic list row (matching `TopicRowMenu`'s capability gates). */
export function topicRowLeaveAction(
  topic: TopicRowData | null,
  options: { canManageMetadata?: boolean } = {},
): SessionLeaveAction {
  if (!topic || options.canManageMetadata === false) return null;
  return sessionLeaveAction(topic, {
    writable: topic.capabilities.can_edit,
    lifecycleWritable: topic.capabilities.can_edit && topic.capabilities.can_chat,
  });
}

/**
 * Shared 「结束话题」 (End topic) write path used by both `useSessionActions` (menu / shortcut)
 * and topic row swipe: archives the partner topic immediately and shows 「话题已结束」 with 「撤销」.
 * Guards against concurrent duplicate calls per session id.
 */
export function useEndTopic() {
  const { t } = useTranslation();
  const api = useApi();
  const { showToast } = useToast();
  const { archiveSession } = useWorkbenchProjectsActions();
  const inFlightRef = useRef(new Set<string>());
  const mountedRef = useRef(true);
  const [endingId, setEndingId] = useState<string | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const endTopic = useCallback(
    async (
      projectId: string | null,
      sessionId: string,
      onEnded?: (endedSessionId: string) => void,
    ): Promise<boolean> => {
      if (!sessionId || inFlightRef.current.has(sessionId)) return false;
      inFlightRef.current.add(sessionId);
      if (mountedRef.current) setEndingId(sessionId);
      try {
        const archived = await archiveSession(projectId, sessionId);
        const archivedMeta = archived?.metadata?.archived;
        const undoToken =
          archivedMeta && typeof archivedMeta === 'object' && typeof (archivedMeta as { token?: unknown }).token === 'string'
            ? (archivedMeta as { token: string }).token
            : undefined;
        showToast(t('topics.ended'), 'success', {
          label: t('common.undo'),
          onClick: () =>
            void api.restoreSession(sessionId, undoToken ? { undo: true, undoToken } : { undo: true }).catch((err: { code?: string }) =>
              showToast(
                t(
                  err?.code === 'project_archived'
                    ? 'chat.archived.projectArchivedUnnamed'
                    : 'chat.archived.restoreFailed',
                ),
                'error',
              ),
            ),
        });
        onEnded?.(sessionId);
        return true;
      } catch {
        // apiFetch already surfaced the error toast.
        return false;
      } finally {
        inFlightRef.current.delete(sessionId);
        if (mountedRef.current) {
          setEndingId((current) => (current === sessionId ? null : current));
        }
      }
    },
    [api, archiveSession, showToast, t],
  );

  return { endTopic, endingId };
}
