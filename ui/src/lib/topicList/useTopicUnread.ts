import { createContext, useContext } from 'react';

import type { TopicUnread } from './types';

export const NOTHING_UNREAD: TopicUnread = {
  of: () => 0,
  total: () => 0,
  beyond: () => 0,
  all: () => 0,
};

// Counted once for the whole page and handed down, so a row reads a number and
// never adds one up.
export const TopicUnreadContext = createContext<TopicUnread>(NOTHING_UNREAD);

/** The unread numbers of the one list. Nothing else counts them. */
export function useTopicUnread(): TopicUnread {
  return useContext(TopicUnreadContext);
}
