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

/** Where a loaded topic stands: its place, and how many rows reach down to it. */
function standsAt(topicList: TopicList, id: string): { place: TopicPlace; count: number } | null {
  for (const place of [null, ...(topicList.projects ?? []).map((project) => project.id)]) {
    const index = topicList.group(place).rows?.findIndex((row) => row.id === id) ?? -1;
    if (index >= 0) return { place, count: index + 1 };
  }
  return null;
}

/**
 * 「加载更多」 at the end of a place, as the list of Projects has always had it: a tap brings the next
 * eight in place and the list stays where it is.
 */
export function useTopicPaging(
  topicList: TopicList,
  hold: TopicListHoldController,
  initial: MobileProjectsVisibleCounts = {},
  /** The chat he has open: never below the end of its place, once its row is here. */
  openTopicId: string | null = null,
) {
  const [counts, setCounts] = useState(initial);
  // What a tap still waits for. A place painted from the last visit, or just being read, is read from its
  // beginning first, which brings no further rows: then its next page is asked for once more. After a
  // failed read it is his tap again.
  const wanted = useRef(new Map<string, { place: TopicPlace; count: number; again: boolean }>());

  const limitOf = useCallback(
    (place: TopicPlace) => counts[keyOf(place)] ?? (place === null ? ROOT_FIRST : MOBILE_SESSION_PAGE_SIZE),
    [counts],
  );

  // The list goes down to the chat he has open, and stays that long when he opens another.
  const openAt = openTopicId ? standsAt(topicList, openTopicId) : null;
  if (openAt && limitOf(openAt.place) < openAt.count) {
    setCounts((current) => ({ ...current, [keyOf(openAt.place)]: openAt.count }));
  }

  const loadMore = useCallback((place: TopicPlace) => {
    const group = topicList.group(place);
    const loaded = group.rows?.length ?? 0;
    const count = revealMoreVisibleCount(Math.min(limitOf(place), loaded));
    setCounts((current) => ({ ...current, [keyOf(place)]: count }));
    hold.commitLoadMore(place);
    if (loaded >= count || !group.hasMore) return;
    wanted.current.set(keyOf(place), { place, count, again: group.loading });
    topicList.loadMore(place);
  }, [hold, limitOf, topicList]);

  useEffect(() => {
    for (const [key, want] of wanted.current) {
      const group = topicList.group(want.place);
      if (group.loadingMore) continue;
      if (group.loading) {
        if (!want.again) wanted.current.set(key, { ...want, again: true });
        continue;
      }
      if (want.again && group.hasMore && !group.error && (group.rows?.length ?? 0) < want.count) {
        wanted.current.set(key, { ...want, again: false });
        topicList.loadMore(want.place);
      } else {
        wanted.current.delete(key);
      }
    }
  });

  /** Folded: opened again, the place starts with its first rows. */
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
