import { useCallback } from 'react';

import { useWorkbenchInbox } from '@/context/WorkbenchInboxContext';
import type { TopicRowData } from '@/lib/topicList/types';

import { isSessionReadOnly } from '../sessionArchived';

/** What marking a topic makes it. */
export type TopicMark = 'read' | 'unread';

/** What a tap would mark this topic, or null where the reader may not write in it, or where no word stands in it
 *  yet: there is nothing to be unread, and the server refuses it. */
export function topicMark(topic: TopicRowData, unread: number): TopicMark | null {
  if (!topic.capabilities.can_chat || isSessionReadOnly(topic)) return null;
  if (unread > 0) return 'read';
  return topic.sentence ? 'unread' : null;
}

/** Marks a topic read or unread with the Inbox's own write, so the two lists never disagree. */
export function useMarkTopic() {
  const { markRead, markUnread } = useWorkbenchInbox({ feed: false, unreadSessionId: null });
  return useCallback(
    (topic: TopicRowData, mark: TopicMark) => {
      void (mark === 'read' ? markRead(topic.id) : markUnread?.(topic.id));
    },
    [markRead, markUnread],
  );
}
