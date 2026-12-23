import { useSyncExternalStore } from 'react';

import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';

import { isTopicListRefused, subscribeTopicListSwitch } from './switchStore';

/**
 * Whether the one list of topics is on for this browser: the optional
 * `topic_list` flag of `/api/session`, known before the first frame. Absent
 * means off, and off draws, asks and says exactly what it does without it.
 */
export function useTopicListEnabled(): boolean {
  const told = useInstanceAuthorization().topicList === true;
  // The server refused it since: it went off while this page was open.
  const refused = useSyncExternalStore(subscribeTopicListSwitch, isTopicListRefused, () => false);
  return told && !refused;
}
