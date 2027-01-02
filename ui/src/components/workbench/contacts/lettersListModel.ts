// What the list of letters (`LettersListView`) and an open letter both read: today's words for how far a letter
// of ours got, and what stands in a row where a title stands.
import type { ExchangedLetterState } from '@/components/workbench/letters/friendsApi';

import { sanitizeDisplayText } from './friendsModel';

export const EXCHANGED_STATE_KEYS = {
  left: 'contacts.mailFriends.exchanged.left',
  notAdded: 'contacts.mailFriends.exchanged.notAdded',
  waiting: 'contacts.mailFriends.exchanged.waiting',
  uncertain: 'contacts.mailFriends.exchanged.uncertain',
  accepted: 'contacts.mailFriends.exchanged.accepted',
  taken: 'contacts.mailFriends.exchanged.taken',
  noMailbox: 'contacts.mailFriends.exchanged.noMailbox',
  full: 'contacts.mailFriends.exchanged.full',
  refused: 'contacts.mailFriends.exchanged.refused',
  unreadable: 'contacts.mailFriends.exchanged.unreadable',
  keyReplaced: 'contacts.mailFriends.exchanged.keyReplaced',
  keyChanged: 'contacts.mailFriends.exchanged.keyChanged',
  expired: 'contacts.mailFriends.exchanged.expired',
  avibeGone: 'contacts.mailFriends.exchanged.avibeGone',
  notSent: 'contacts.mailFriends.exchanged.notSent',
  unknown: 'contacts.mailFriends.exchanged.unknown',
} as const satisfies Record<ExchangedLetterState, string>;

/** It did not arrive, and will not by itself. */
export const NOT_DELIVERED: ReadonlySet<ExchangedLetterState> = new Set<ExchangedLetterState>([
  'noMailbox', 'full', 'refused', 'unreadable', 'keyReplaced', 'keyChanged', 'expired', 'avibeGone', 'notSent',
]);
/** Not known yet, or still on its way. */
export const ON_ITS_WAY: ReadonlySet<ExchangedLetterState> = new Set<ExchangedLetterState>(['waiting', 'uncertain', 'unknown']);

export const LETTERS_TAB_KEYS = {
  all: 'contacts.mail.tabs.all',
  strangers: 'contacts.mail.tabs.strangers',
  junk: 'contacts.mail.tabs.junk',
} as const;

const oneLine = (raw: string) => sanitizeDisplayText(raw).replace(/\s+/g, ' ').trim();

/** What stands where a title stands, and what follows it. A letter without a title shows its first sentence
 *  there, and only the words after that sentence follow. */
export function letterHead(row: { title: string; first: string }): { head: string; rest: string } {
  const title = oneLine(row.title);
  const first = oneLine(row.first);
  if (title) return { head: title, rest: first };
  const end = first.search(/[。！？!?]|\.(?=\s|$)/);
  if (end < 0 || end >= first.length - 1) return { head: first, rest: '' };
  return { head: first.slice(0, end + 1), rest: first.slice(end + 1).trim() };
}
