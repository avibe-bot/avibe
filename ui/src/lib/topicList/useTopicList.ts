import { createContext, useContext, useEffect } from 'react';

import type { TopicGroup, TopicList } from './types';

const NOT_LOADED: TopicGroup = {
  rows: null,
  total: 0,
  hasMore: false,
  loading: false,
  loadingMore: false,
  error: false,
};

/** What there is before the list has begun, and while the switch is off: nothing,
 *  and never "loaded and empty". */
export const NO_TOPIC_LIST: TopicList = {
  projects: null,
  projectsLoaded: false,
  projectsError: null,
  group: () => NOT_LOADED,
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

export const TopicListContext = createContext<TopicListStore>(NO_TOPIC_LIST);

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
