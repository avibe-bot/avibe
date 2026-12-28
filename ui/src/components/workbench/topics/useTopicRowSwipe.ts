import { useState, type RefObject } from 'react';

import { useHoldTopicList } from '@/lib/topicList/heldOrder';
import type { TopicRowData } from '@/lib/topicList/types';

import { useCardSwipe } from '../useCardSwipe';
import type { SessionLeaveAction } from '../useEndTopic';
import type { TopicSwipeButton } from './TopicSwipeAction';
import { topicMark, type TopicMark } from './useMarkTopic';

/**
 * A topic row under a finger, the same on the phone and in the iPad's sidebar: pulled to the right it uncovers
 * 「结束」 / 「归档」, pulled to the left marking it read or unread. A side the reader has no right to does not move.
 */
export function useTopicRowSwipe({
  topic,
  unread,
  width,
  leaveAction,
  onLeave,
  onMark,
  rowRef,
}: {
  topic: TopicRowData;
  unread: number;
  width: number;
  leaveAction: SessionLeaveAction;
  onLeave?: (topic: TopicRowData) => void;
  onMark?: (topic: TopicRowData, mark: TopicMark) => void;
  /** What a person presses to open the topic: it takes the focus from a button that is covered again. */
  rowRef: RefObject<HTMLElement | null>;
}) {
  const mark = onMark ? topicMark(topic, unread) : null;
  // The button says what was tapped until the row is pulled again, not its opposite while it slides away.
  const [tapped, setTapped] = useState<TopicMark | null>(null);
  const swipe = useCardSwipe({
    start: leaveAction ? { mode: 'open', width } : null,
    end: mark ? { mode: 'open', width } : null,
  });
  if (swipe.dragging && tapped) setTapped(null);
  useHoldTopicList(swipe.open || swipe.dragging);

  const trigger = (action: TopicSwipeButton) => {
    if (!swipe.isOpenNow()) return;
    swipe.close();
    rowRef.current?.focus({ preventScroll: true });
    if (action === 'end' || action === 'archive') {
      onLeave?.(topic);
      return;
    }
    setTapped(action);
    onMark?.(topic, action);
  };

  return { swipe, start: leaveAction, end: mark && (tapped ?? mark), trigger };
}
