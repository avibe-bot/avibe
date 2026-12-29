import { useState, type MouseEvent, type RefObject } from 'react';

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
  /** What a person presses to open the topic: it takes the focus a covered button would hold. */
  rowRef: RefObject<HTMLElement | null>;
}) {
  const mark = onMark ? topicMark(topic, unread) : null;
  // The button says what was tapped until the row is pulled again, not its opposite while it slides away.
  const [tapped, setTapped] = useState<TopicMark | null>(null);
  const swipe = useCardSwipe({
    start: leaveAction ? { mode: 'open', width } : null,
    end: mark ? { mode: 'open', width } : null,
  });
  // `open` too: a flick can begin and end within one render.
  if ((swipe.dragging || swipe.open) && tapped) setTapped(null);
  useHoldTopicList(swipe.open || swipe.dragging);

  const focusRow = () => rowRef.current?.focus({ preventScroll: true });

  const trigger = (action: TopicSwipeButton, event: MouseEvent<HTMLButtonElement>) => {
    if (!swipe.isOpenNow()) return;
    swipe.close();
    if (action === 'end' || action === 'archive') {
      // End takes the row away at once: let go of the focus on the covered button before it leaves.
      // Archive opens a dialog that returns focus on Cancel (handled by `onCoveredFocus` -> `focusRow`).
      if (action === 'end') event.currentTarget.blur();
      onLeave?.(topic);
      return;
    }
    setTapped(action);
    onMark?.(topic, action);
    const button = event.currentTarget;
    // A finger leaves no focus behind. A keyboard or VoiceOver (detail 0) goes on from the row, once the new
    // number stands in it.
    if (event.detail > 0) button.blur();
    else requestAnimationFrame(() => {
      if (document.activeElement === button) focusRow();
    });
  };

  return { swipe, start: leaveAction, end: mark && (tapped ?? mark), trigger, focusRow };
}
