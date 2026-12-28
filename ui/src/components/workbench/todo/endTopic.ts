import type { EndTopicContent } from '../../../lib/apiClient/types';

/** Read `content.end_topic` when a partner message proposes ending a topic.
 *  The sentence always comes from `end_topic.why`, never from `message.text`. */
export function parseEndTopicContent(
  content: Record<string, unknown> | null | undefined,
): EndTopicContent | null {
  if (!content || typeof content !== 'object') return null;
  const raw = (content as { end_topic?: unknown }).end_topic;
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  const record = raw as Record<string, unknown>;
  const why = typeof record.why === 'string' ? record.why : '';
  const ended = typeof record.ended === 'boolean' ? record.ended : undefined;
  const at = typeof record.at === 'string' && record.at ? record.at : undefined;
  return {
    why,
    ...(ended !== undefined ? { ended } : {}),
    ...(at !== undefined ? { at } : {}),
  };
}

/** The two stored button labels from `content.quick_replies`: index 0 ends the topic, index 1 goes on. */
export function endTopicChoices(
  content: Record<string, unknown> | null | undefined,
): [string, string] | null {
  if (!content || typeof content !== 'object') return null;
  const raw = (content as { quick_replies?: unknown }).quick_replies;
  if (!Array.isArray(raw) || raw.length < 2) return null;
  const [yes, no] = raw;
  if (typeof yes !== 'string' || !yes.trim() || typeof no !== 'string' || !no.trim()) return null;
  return [yes, no];
}
