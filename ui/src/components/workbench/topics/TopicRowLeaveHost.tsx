import { useEffect, useRef } from 'react';

import { useWorkbenchProjectsActions } from '@/context/WorkbenchProjectsContext';
import { useCommitOwnTopicAction, useHoldTopicList } from '@/lib/topicList/heldOrder';
import type { TopicRowData } from '@/lib/topicList/types';
import { useLatestRef } from '@/lib/useLatestRef';

import { ArchiveSessionDialog } from '../ArchiveSessionDialog';
import { isSessionRestorableAfterArchive } from '../sessionArchived';
import { topicRowLeaveAction, useEndTopic } from '../useEndTopic';

export interface TopicRowLeaveHostProps {
  /** Topic whose revealed swipe button was tapped, or `null` when idle. */
  topic: TopicRowData | null;
  /** Called once the leave action finishes or the archive dialog closes. */
  onDone: (topicId: string) => void;
  /** Called after an end or archive write commits (for example, SidebarTopics leaves the active chat). */
  onArchived?: (topic: TopicRowData) => void;
}

/**
 * List-level host for swipe-triggered 「结束」 / 「归档」 actions.
 * Mounts once per list (zero subscriptions per row and zero API/Toast hooks while idle),
 * holds the topic list while ending or while the Archive confirmation dialog is open,
 * and commits only the acted-on topic back into held order once the write succeeds.
 */
export function TopicRowLeaveHost({
  topic,
  onDone,
  onArchived,
}: TopicRowLeaveHostProps) {
  const action = topicRowLeaveAction(topic);
  useHoldTopicList(action !== null);

  useEffect(() => {
    if (topic !== null && action === null) {
      onDone(topic.id);
    }
  }, [action, onDone, topic]);

  if (!topic || !action) return null;
  if (action === 'end') {
    return <TopicSwipeEndRunner key={topic.id} topic={topic} onDone={onDone} onArchived={onArchived} />;
  }
  return <TopicSwipeArchiveRunner key={topic.id} topic={topic} onDone={onDone} onArchived={onArchived} />;
}

function TopicSwipeEndRunner({
  topic,
  onDone,
  onArchived,
}: {
  topic: TopicRowData;
  onDone: (topicId: string) => void;
  onArchived?: (topic: TopicRowData) => void;
}) {
  const { endTopic } = useEndTopic();
  const commitOwnAction = useCommitOwnTopicAction();
  const startedRef = useRef(false);
  const endTopicRef = useLatestRef(endTopic);
  const commitOwnActionRef = useLatestRef(commitOwnAction);
  const onDoneRef = useLatestRef(onDone);
  const onArchivedRef = useLatestRef(onArchived);

  useEffect(() => {
    if (startedRef.current) return;
    startedRef.current = true;
    void endTopicRef
      .current(topic.project_id, topic.id, () => {
        commitOwnActionRef.current({ topic: topic.id });
        onArchivedRef.current?.(topic);
      })
      .finally(() => {
        onDoneRef.current(topic.id);
      });
  }, [commitOwnActionRef, endTopicRef, onArchivedRef, onDoneRef, topic]);

  return null;
}

function TopicSwipeArchiveRunner({
  topic,
  onDone,
  onArchived,
}: {
  topic: TopicRowData;
  onDone: (topicId: string) => void;
  onArchived?: (topic: TopicRowData) => void;
}) {
  const { archiveSession } = useWorkbenchProjectsActions();
  const commitOwnAction = useCommitOwnTopicAction();
  const onDoneRef = useLatestRef(onDone);
  const onArchivedRef = useLatestRef(onArchived);

  return (
    <ArchiveSessionDialog
      sessionId={topic.id}
      sessionTitle={topic.title}
      restorable={isSessionRestorableAfterArchive(topic)}
      open
      onOpenChange={(next) => {
        if (!next) onDoneRef.current(topic.id);
      }}
      onConfirm={async () => {
        await archiveSession(topic.project_id, topic.id);
        commitOwnAction({ topic: topic.id });
        onArchivedRef.current?.(topic);
      }}
    />
  );
}
