import type { WorkbenchSession } from '@/context/ApiContext';
import type { TopicRowData } from '@/lib/topicList/types';
import { isSessionReadOnly } from '../sessionArchived';
import { topicMark } from './useMarkTopic';

/**
 * Whether opening a row menu for `topic` will have at least one actionable entry.
 * Callers can check this before opening, and `TopicRowMenu` also enforces it so an
 * empty menu can never hold the list or push a sheet history entry.
 */
export function hasTopicRowMenuActions(topic: TopicRowData | null): boolean {
  if (!topic || isSessionReadOnly(topic)) return false;
  return Boolean(topic.capabilities.can_move || topic.capabilities.can_edit || topicMark(topic, 0));
}

/**
 * Whether an open chat in ChatPage belongs to the one list of topics and can be moved:
 * excludes Bot main conversations, read-only / archived / system chats, background chats,
 * and IM-platform chats (which the server rejects with 409 not_in_list).
 */
export function isMovableTopicSession(session: WorkbenchSession | null, botSession: boolean): boolean {
  if (!session || botSession || isSessionReadOnly(session)) return false;
  if (session.visibility === 'background') return false;
  if (session.scope_id && !session.scope_id.startsWith('avibe::')) return false;
  return true;
}
