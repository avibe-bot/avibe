import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';

/**
 * Whether the one list of topics is on for this browser: the optional
 * `topic_list` flag of `/api/session`, known before the first frame. Absent
 * means off, and off draws, asks and says exactly what it does without it.
 */
export function useTopicListEnabled(): boolean {
  return useInstanceAuthorization().topicList === true;
}
