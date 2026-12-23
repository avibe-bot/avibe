import type { WorkbenchMessage, WorkbenchSession } from '@/context/ApiContext';

/**
 * Hand-off payload passed via router state from NewTopicPage to ChatPage right
 * after the first message POST succeeds, so ChatPage paints the created session
 * and first user message on its very first commit with zero empty-page flash.
 */
export interface NewTopicRouteSeed {
  session: WorkbenchSession;
  message: WorkbenchMessage | null;
}

export function readNewTopicRouteSeed(
  locationState: unknown,
  sessionId: string,
): NewTopicRouteSeed | null {
  if (typeof locationState !== 'object' || locationState === null) return null;
  const seed = (locationState as { topicSeed?: unknown }).topicSeed;
  if (typeof seed !== 'object' || seed === null) return null;
  const { session, message } = seed as { session?: unknown; message?: unknown };
  if (
    typeof session !== 'object'
    || session === null
    || (session as { id?: unknown }).id !== sessionId
  ) {
    return null;
  }
  const validMessage =
    typeof message === 'object'
    && message !== null
    && typeof (message as { id?: unknown }).id === 'string'
      ? (message as WorkbenchMessage)
      : null;
  return {
    session: session as WorkbenchSession,
    message: validMessage,
  };
}
