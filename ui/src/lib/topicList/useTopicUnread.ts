import type { TopicUnread } from './types';

const NOTHING_UNREAD: TopicUnread = {
  of: () => 0,
  total: () => 0,
  beyond: () => 0,
  all: () => 0,
};

/** The unread numbers of the one list. Nothing else counts them. */
export function useTopicUnread(): TopicUnread {
  return NOTHING_UNREAD;
}
