import { useCallback, useEffect, useRef, useState } from 'react';

import {
  clearProjectVisibleCount,
  MOBILE_SESSION_PAGE_SIZE,
  revealMoreVisibleCount,
  type MobileProjectsVisibleCounts,
} from '@/lib/mobileProjectsListMemory';
import type { TopicListHoldController } from '@/lib/topicList/heldOrder';
import { keyOf } from '@/lib/topicList/state';
import type { TopicList, TopicPlace } from '@/lib/topicList/types';

/** How many topics without a Project stand there at first; a Project shows a page of them. */
const ROOT_FIRST = 5;

/**
 * 「加载更多」 at the end of a place, as the list of Projects has always had it: a tap brings the next
 * eight in place, the list stays where it is, and a Project folded and opened again starts anew.
 */
export function useTopicPaging(
  topicList: TopicList,
  hold: TopicListHoldController,
  initial: MobileProjectsVisibleCounts = {},
) {
  const [counts, setCounts] = useState(initial);
  // What a tap still waits for. A place painted from the last visit is read anew first, which brings no
  // further rows, so the next page is asked for once more; after a failed read it is his tap again.
  const wanted = useRef(new Map<string, { place: TopicPlace; count: number; again: boolean }>());

  const limitOf = useCallback(
    (place: TopicPlace) => counts[keyOf(place)] ?? (place === null ? ROOT_FIRST : MOBILE_SESSION_PAGE_SIZE),
    [counts],
  );

  const loadMore = useCallback((place: TopicPlace) => {
    const group = topicList.group(place);
    const loaded = group.rows?.length ?? 0;
    const count = revealMoreVisibleCount(Math.min(limitOf(place), loaded));
    setCounts((current) => ({ ...current, [keyOf(place)]: count }));
    hold.commitLoadMore(place);
    if (loaded >= count || !group.hasMore) return;
    wanted.current.set(keyOf(place), { place, count, again: true });
    topicList.loadMore(place);
  }, [hold, limitOf, topicList]);

  useEffect(() => {
    for (const [key, want] of wanted.current) {
      const group = topicList.group(want.place);
      if (group.loading || group.loadingMore) continue;
      if (want.again && group.hasMore && !group.error && (group.rows?.length ?? 0) < want.count) {
        wanted.current.set(key, { ...want, again: false });
        topicList.loadMore(want.place);
      } else {
        wanted.current.delete(key);
      }
    }
  });

  const forget = useCallback((projectId: string) => {
    wanted.current.delete(projectId);
    setCounts((current) => clearProjectVisibleCount(current, projectId));
  }, []);

  /** One place as the held tree takes it: its rows, how many of them stand there, and whether there are more. */
  const slice = (place: TopicPlace, open = true) => {
    const group = topicList.group(place);
    const rows = open ? group.rows : [];
    const limit = limitOf(place);
    return {
      rows,
      limit,
      total: group.total,
      hasMore: group.hasMore,
      loadingMore: group.loadingMore,
      showAll: open && !!rows?.length && (rows.length > limit || group.hasMore),
    };
  };

  return { counts, loadMore, forget, slice };
}
