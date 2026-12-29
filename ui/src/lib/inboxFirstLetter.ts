// Helpers for stranger first-letter rows in the Inbox: FlipList id, route, and time ordering.
import type { InboxFirstLetter, InboxSession } from '../context/ApiContext';
import { mailPath } from '../components/workbench/contacts/mailRoute';

export type InboxUnreadItem =
  | { kind: 'session'; session: InboxSession }
  | { kind: 'letter'; letter: InboxFirstLetter };

export function firstLetterFlipId(letter: Pick<InboxFirstLetter, 'id'>): string {
  return `first-letter:${letter.id}`;
}

export function firstLetterHref(letterId: string): string {
  return mailPath({ tab: 'strangers', card: null, bot: null, like: null, open: letterId, from: 'inbox' });
}

function compareTimestampDesc(aTime: string, bTime: string, aId: string, bId: string): number {
  const aMs = Date.parse(aTime);
  const bMs = Date.parse(bTime);
  if (!Number.isNaN(aMs) && !Number.isNaN(bMs) && aMs !== bMs) {
    return bMs - aMs;
  }
  if (aTime !== bTime) return aTime < bTime ? 1 : -1;
  if (aId === bId) return 0;
  return aId < bId ? 1 : -1;
}

/** Merge conversations (by `last_activity_at`) and stranger first letters (by `rang_at`), newest first. */
export function mergeInboxByTime(
  sessions: readonly InboxSession[],
  firstLetters: readonly InboxFirstLetter[],
): InboxUnreadItem[] {
  if (firstLetters.length === 0) {
    return sessions.map((session) => ({ kind: 'session', session }));
  }
  const items: InboxUnreadItem[] = [
    ...sessions.map((session): InboxUnreadItem => ({ kind: 'session', session })),
    ...firstLetters.map((letter): InboxUnreadItem => ({ kind: 'letter', letter })),
  ];
  items.sort((a, b) => {
    const aTime = a.kind === 'letter' ? a.letter.rang_at : a.session.last_activity_at;
    const bTime = b.kind === 'letter' ? b.letter.rang_at : b.session.last_activity_at;
    const aId = a.kind === 'letter' ? firstLetterFlipId(a.letter) : a.session.session_id;
    const bId = b.kind === 'letter' ? firstLetterFlipId(b.letter) : b.session.session_id;
    return compareTimestampDesc(aTime, bTime, aId, bId);
  });
  return items;
}
