import type * as React from 'react';

import type { WorkbenchSession } from '@/context/ApiContext';
import type { TopicPlace } from '@/lib/topicList/types';
import { useTopicList } from '@/lib/topicList/useTopicList';
import { isSessionReadOnly } from '../sessionArchived';
import { TopicMoveDialog } from './TopicMoveDialog';

/**
 * Whether an open chat in ChatPage belongs to the one list of topics and can be moved:
 * excludes Bot main conversations, read-only / archived / system chats, background chats,
 * and IM-platform chats (which the server rejects with 409 not_in_list).
 */
export function isMovableTopicSession(session: WorkbenchSession | null, botSession: boolean): boolean {
  if (!session || botSession || isSessionReadOnly(session)) return false;
  if (session.visibility === 'background') return false;
  if (session.scope_id && !session.scope_id.startsWith('avibe::')) return false;
  return true;
}

export interface ChatTopicMoveHostProps {
  session: WorkbenchSession;
  onClose: () => void;
  onMoved: (sessionId: string, to: TopicPlace) => void;
}

/**
 * Mounted by ChatPage ONLY when `useTopicListEnabled()` is true and the user
 * chose "Move to…" from the chat header's ⋯ menu. Keeping `useTopicList()` here
 * ensures zero topic-list activation when the feature switch is off or idle.
 */
export const ChatTopicMoveHost: React.FC<ChatTopicMoveHostProps> = ({
  session,
  onClose,
  onMoved,
}) => {
  const { projects, move } = useTopicList({ active: true });

  return (
    <TopicMoveDialog
      open
      sessionId={session.id}
      currentPlace={session.project_id}
      projects={projects ?? []}
      move={move}
      onClose={onClose}
      onMoved={onMoved}
    />
  );
};
