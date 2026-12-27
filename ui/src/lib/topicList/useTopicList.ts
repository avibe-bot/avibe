import { createContext, useContext, useEffect } from 'react';

import type { TopicGroup, TopicList, TopicPlace } from './types';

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
  search: async () => [],
};

export type TopicListStore = TopicList & {
  /** Refcounted: the list is read while something renders it, and only then. */
  activate?: () => () => void;
  /** Refcounted: this Project's topics are on screen although it is closed in the
   *  list, so they are read and kept current like an open one's. */
  show?: (projectId: string) => () => void;
};

export const TopicListContext = createContext<TopicListStore>(NO_TOPIC_LIST);

/** Read the one list. Rendering it is what loads it; pass ``active: false`` from
 *  a surface that is mounted for good and shows the list only while it is open.
 *  A surface that shows one place by itself (the page of all its topics) names it as
 *  ``place``: the list keeps that place current even while its Project is closed. */
export function useTopicList(options?: { active?: boolean; place?: TopicPlace }): TopicList {
  const list = useContext(TopicListContext);
  const active = options?.active ?? true;
  const place = options?.place ?? null;
  const { activate, show } = list;
  useEffect(() => {
    // The root is always shown.
    if (!active || place === null || !show) return;
    return show(place);
  }, [active, place, show]);
  useEffect(() => {
    if (!active || !activate) return;
    return activate();
  }, [active, activate]);
  return list;
}
