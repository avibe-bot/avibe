import { useCallback, useState } from 'react';
import type { useBots } from '../../context/BotsContext';
import { isDetailMessage } from '../../lib/chatMessageTypes';
import { timestampOrderTimeMs } from '../../lib/transcriptOrder';

/** What a page of history says of the rows it leaves out. */
export type Counted = { details_hidden?: boolean; last_detail_at?: string | null };

/** Who answers here: the partner whose main chat this is, or whom this topic is with, and whether its "Hide details"
 *  (docs/plans/bots.md D5) lets the conversation read like talking to a person: on, unless it was turned off. Until the
 *  partners are read, that is as the server counted the last window it sent (``served``). */
export function useConversationBot(
  { botForHandle, botForSession }: Pick<ReturnType<typeof useBots>, 'botForHandle' | 'botForSession'>,
  { sessionId, mainChat, topic, partner }: { sessionId: string | undefined; mainChat: boolean; topic: boolean; partner: string | null },
) {
  const [counted, setCounted] = useState<{ sessionId: string; hidden: boolean; lastDetailAt: string | null } | null>(null);
  const here = counted && counted.sessionId === sessionId ? counted : null;
  const noteServed = useCallback((id: string, page: Counted) => {
    if (page.details_hidden === undefined) return;
    setCounted({ sessionId: id, hidden: page.details_hidden, lastDetailAt: page.last_detail_at ?? null });
  }, []);
  /** One that comes live, or came while the stream was away, is not held either: only when it came. */
  const noteDetail = useCallback((message: { session_id: string | null; created_at: string; delivered_at?: string | null }) => {
    const at = message.delivered_at || message.created_at;
    setCounted((prev) => (prev?.sessionId === message.session_id && !(prev.lastDetailAt && timestampOrderTimeMs(prev.lastDetailAt) >= timestampOrderTimeMs(at))
      ? { ...prev, lastDetailAt: at } : prev));
  }, []);
  const bot = partner ? botForHandle(partner) : mainChat ? botForSession(sessionId) : undefined;
  return {
    bot, detailsHidden: (mainChat || topic) && (bot?.hide_details ?? here?.hidden ?? true),
    served: here?.hidden ?? null, lastDetailAt: here?.lastDetailAt ?? null, noteServed, noteDetail,
  };
}

/** Where the reader is: the first row on screen, or the nearest one that stays when details are left out. ``held``: it is
 *  the one on screen, so the transcript keeps it in its place. */
export function rowInView(
  scroller: HTMLElement | null, messages: readonly { id: string; type: string }[], detailsHidden: boolean,
): { id: string; held: boolean } | null {
  const top = scroller?.getBoundingClientRect().top ?? 0;
  const seen = [...(scroller?.querySelectorAll<HTMLElement>('[data-message-id]') ?? [])]
    .find((row) => row.getBoundingClientRect().bottom > top)?.dataset.messageId;
  const at = Math.max(0, messages.findIndex((message) => message.id === seen));
  const stays = (message: { type: string }) => !detailsHidden || !isDetailMessage(message);
  const id = (messages.slice(at).find(stays) ?? messages.slice(0, at).reverse().find(stays))?.id;
  return id ? { id, held: id === seen } : null;
}
