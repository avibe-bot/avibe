import { useEffect, useMemo } from 'react';
import { useMatch } from 'react-router-dom';

import type { InboxSession } from '../../context/ApiContext';
import { useBots } from '../../context/BotsContext';
import {
  maxPrefetchCandidatesForOrigin,
  prefetchChatSnapshots,
  type ChatPrefetchCandidate,
} from '../../lib/chatPrefetch';

type PrefetchInboxRow = Pick<InboxSession, 'session_id'> & Partial<Pick<InboxSession, 'last_activity_at'>>;

/** While a surface shows the Inbox feed, offer its known conversations for
 *  gentle idle-time warming (see lib/chatPrefetch), with the main Bot's
 *  conversation pinned first and all other visible partners/Bots included.
 *  The caller passes the feed (and optional unread map) it already holds, so
 *  this creates no feed demand of its own; ``ready`` is false while that
 *  surface is inactive or a feed read is out. Each request is authorized by
 *  the server, so a row the live feed would drop costs one refused read at most. */
export function useChatPrefetch(
  sessions: readonly PrefetchInboxRow[],
  ready: boolean,
  unreadBySession?: Record<string, number>,
): void {
  const limit = maxPrefetchCandidatesForOrigin();
  const { bots, mainBot, mainBotUnavailable } = useBots();
  const pinned = mainBotUnavailable ? null : (mainBot?.session_id ?? null);
  const open = useMatch('/chat/:sessionId')?.params.sessionId ?? null;

  const inboxCandidatesKey = useMemo(
    () => sessions
      .slice(0, limit)
      .map((row) => `${row.session_id}\t${row.last_activity_at ?? ''}`)
      .join('\n'),
    [sessions, limit],
  );
  const unreadIdsKey = useMemo(
    () => (unreadBySession
      ? Object.entries(unreadBySession)
        .filter(([, count]) => (count || 0) > 0)
        .map(([sessionId]) => sessionId)
        .join('\n')
      : ''),
    [unreadBySession],
  );
  const botIdsKey = useMemo(
    () => (bots ?? [])
      .map((bot) => bot.session_id)
      .filter((id): id is string => Boolean(id) && id !== pinned)
      .join('\n'),
    [bots, pinned],
  );

  useEffect(() => {
    if (!ready || (!inboxCandidatesKey && !unreadIdsKey && !botIdsKey && !pinned)) return;
    const candidates: ChatPrefetchCandidate[] = [];
    const seen = new Set<string>();
    if (inboxCandidatesKey) {
      for (const line of inboxCandidatesKey.split('\n')) {
        const [sessionId, lastActivityAt] = line.split('\t');
        if (!sessionId || seen.has(sessionId)) continue;
        seen.add(sessionId);
        candidates.push({ sessionId, lastActivityAt: lastActivityAt || null });
      }
    }
    if (unreadIdsKey) {
      for (const sessionId of unreadIdsKey.split('\n')) {
        if (!sessionId || seen.has(sessionId) || candidates.length >= limit) continue;
        seen.add(sessionId);
        candidates.push({ sessionId, lastActivityAt: null });
      }
    }
    const otherBots = botIdsKey ? botIdsKey.split('\n') : [];
    prefetchChatSnapshots(candidates, {
      pinned,
      open,
      ...(otherBots.length > 0 ? { bots: otherBots } : {}),
    });
  }, [inboxCandidatesKey, unreadIdsKey, botIdsKey, ready, pinned, open, limit]);
}
