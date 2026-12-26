import { useCallback, useState } from 'react';
import type { useBots } from '../../context/BotsContext';

/** Who answers here: the partner whose main chat this is, or whom this topic is with, and whether its "Hide details"
 *  (docs/plans/bots.md D5) lets the conversation read like talking to a person: on, unless it was turned off. Until the
 *  partners are read, that is as the server counted the last window it sent (``served``). */
export function useConversationBot(
  { botForHandle, botForSession }: Pick<ReturnType<typeof useBots>, 'botForHandle' | 'botForSession'>,
  { sessionId, mainChat, topic, partner }: { sessionId: string | undefined; mainChat: boolean; topic: boolean; partner: string | null },
) {
  const [counted, setCounted] = useState<{ sessionId: string; hidden: boolean } | null>(null);
  const served = counted && counted.sessionId === sessionId ? counted.hidden : null;
  const noteServed = useCallback((id: string, hidden: boolean | undefined) => {
    if (hidden !== undefined) setCounted({ sessionId: id, hidden });
  }, []);
  const bot = partner ? botForHandle(partner) : mainChat ? botForSession(sessionId) : undefined;
  return { bot, detailsHidden: (mainChat || topic) && (bot?.hide_details ?? served ?? true), served, noteServed };
}
