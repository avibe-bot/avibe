import type * as React from 'react';

import type { WorkbenchSession } from '@/context/ApiContext';
import type { TopicPlace } from '@/lib/topicList/types';
import { useTopicList } from '@/lib/topicList/useTopicList';
import { TopicMoveDialog } from './TopicMoveDialog';

export interface ChatTopicMoveHostProps {
  session: WorkbenchSession;
  onClose: () => void;
  onMoved: (sessionId: string, to: TopicPlace) => void;
}

/**
 * Mounted by ChatPage when the user has write access and the session can be moved.
 * chose "Move to…" from the chat header's ⋯ menu. Keeping `useTopicList()` here
 * ensures zero topic-list activation when the feature switch is off or idle.
 */
export const ChatTopicMoveHost: React.FC<ChatTopicMoveHostProps> = ({
  session,
  onClose,
  onMoved,
}) => {
  const { projects, projectsError, reload, move } = useTopicList({ active: true });

  return (
    <TopicMoveDialog
      open
      sessionId={session.id}
      currentPlace={session.project_id}
      projects={projects}
      projectsError={projectsError}
      onReloadProjects={() => reload(null)}
      move={move}
      onClose={onClose}
      onMoved={onMoved}
    />
  );
};
