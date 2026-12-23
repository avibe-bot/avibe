import { createContext, useContext, useEffect } from 'react';

import type { TopicGroup, TopicList } from './types';

const EMPTY_GROUP: TopicGroup = {
  rows: [],
  total: 0,
  hasMore: false,
  loading: false,
  loadingMore: false,
  error: false,
};

/** What a page without the store reads: a list with nothing in it. */
const EMPTY_TOPIC_LIST: TopicList = {
  projects: [],
  projectsLoaded: true,
  projectsError: null,
  group: () => EMPTY_GROUP,
  isOpen: () => false,
  toggle: () => undefined,
  loadMore: () => undefined,
  reload: () => undefined,
  move: async () => 'failed',
};

export type TopicListStore = TopicList & {
  /** Refcounted: the list is read while something renders it, and only then. */
  activate?: () => () => void;
};

export const TopicListContext = createContext<TopicListStore>(EMPTY_TOPIC_LIST);

/** Read the one list. Rendering it is what loads it; pass ``active: false`` from
 *  a surface that is mounted for good and shows the list only while it is open. */
export function useTopicList(options?: { active?: boolean }): TopicList {
  const list = useContext(TopicListContext);
  const active = options?.active ?? true;
  const { activate } = list;
  useEffect(() => {
    if (!active || !activate) return;
    return activate();
  }, [active, activate]);
  return list;
}
