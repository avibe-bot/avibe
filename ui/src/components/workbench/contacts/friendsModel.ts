// Pure view-model helpers for the Friends slice of 通讯录 (Contacts):
// friend sorting (newest `last`, then newest `since`), list rows, sent request rows,
// blocked rows, partner card dealings, refusal copy, date formatting, and combined header state.
import type { TFunction } from 'i18next';

import type { HarnessWaitsCounts } from '@/lib/apiClient/types';
import {
  FRIEND_NAME_MAX_LENGTH,
  FRIEND_NOTE_MAX_LENGTH,
  FRIEND_REMARK_MAX_LENGTH,
  type FriendActor,
  type FriendsRefusal,
  type LetterBlockedEntry,
  type LetterFriend,
  type LetterSentRequest,
} from '@/components/workbench/letters/friendsApi';

import {
  formatRelativeTimestamp,
  normalizeSingleLine,
  resolveContactsHeaderState,
} from './contactsModel';

export type FriendListRowTone = 'default' | 'warning' | 'failed';

export type FriendListRowModel = {
  kind: 'friend' | 'sent';
  id: string;
  title: string;
  mono: boolean;
  aside?: string;
  line: string;
  tone: FriendListRowTone;
};

export type BlockedListRowModel = {
  id: string;
  title: string;
  mono: boolean;
  line: string;
};

export type PartnerDealingRowModel = {
  friendId: string;
  name: string;
  address: string;
  mono: boolean;
  letters: number;
  last: string | null;
  line: string;
};

/** First grapheme uppercase for a friend/request monogram tile. */
export function monogramInitial(text: string): string {
  const trimmed = text.trim();
  if (!trimmed) return '?';
  return Array.from(trimmed)[0]?.toUpperCase() ?? '?';
}

/** Sanitize a single-line plain-text input: replace whitespace controls with space, drop other controls, cap length. */
export function sanitizeSingleLineInput(raw: string, maxLength: number): string {
  const withoutControl = Array.from(raw)
    .map((ch) => {
      const code = ch.codePointAt(0) ?? 0;
      if (ch === '\n' || ch === '\r' || ch === '\t') return ' ';
      return code <= 0x1f || code === 0x7f ? '' : ch;
    })
    .join('');
  return Array.from(withoutControl).slice(0, maxLength).join('');
}

export const sanitizeFriendNameInput = (raw: string): string =>
  sanitizeSingleLineInput(raw, FRIEND_NAME_MAX_LENGTH);

export const sanitizeFriendNoteInput = (raw: string): string =>
  sanitizeSingleLineInput(raw, FRIEND_NOTE_MAX_LENGTH);

export const sanitizeFriendRemarkInput = (raw: string): string =>
  sanitizeSingleLineInput(raw, FRIEND_REMARK_MAX_LENGTH);

function parseEpochMs(iso: string | null | undefined): number {
  if (!iso) return Number.NEGATIVE_INFINITY;
  const ms = Date.parse(iso);
  return Number.isNaN(ms) ? Number.NEGATIVE_INFINITY : ms;
}

function compareEpochDesc(a: string | null | undefined, b: string | null | undefined): number {
  const aMs = parseEpochMs(a);
  const bMs = parseEpochMs(b);
  if (aMs === bMs) return 0;
  return bMs > aMs ? 1 : -1;
}

/** Order of the friends list (`pages-api.md` second reading): newest `last` first, then newest `since`. */
export function sortFriendsForList(friends: readonly LetterFriend[]): LetterFriend[] {
  return [...friends].sort((a, b) => {
    const lastDiff = compareEpochDesc(a.last, b.last);
    if (lastDiff !== 0) return lastDiff;
    return compareEpochDesc(a.since, b.since);
  });
}

/** Format an ISO UTC timestamp or YYYY-MM-DD date in the reader's local zone as a concise month-day string. */
export function formatShortLocalDate(iso: string | null | undefined, language: string): string | null {
  if (!iso) return null;
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return null;
  try {
    return new Intl.DateTimeFormat(language.startsWith('zh') ? 'zh-CN' : 'en-US', {
      month: 'short',
      day: 'numeric',
    }).format(parsed);
  } catch {
    return parsed.toISOString().slice(0, 10);
  }
}

/** Resolve a partner's display name, preferring `{ bot, name }` from the server even if the partner was removed. */
export function resolvePartnerDisplayName(
  handle: string | null | undefined,
  serverName: string | null | undefined,
  resolveBotName: (handle: string) => string,
): string {
  const fromServer = serverName?.trim();
  if (fromServer) return fromServer;
  if (!handle) return '';
  return resolveBotName(handle);
}

export function resolveActorPartnerName(
  actor: FriendActor,
  resolveBotName: (handle: string) => string,
): string {
  return resolvePartnerDisplayName(actor.bot, actor.name, resolveBotName);
}

/**
 * Combined Contacts subtitle when `letters` is enabled:
 * joins failing timers (`problem > 0`) and waiting friend requests (`waitingRequests > 0`),
 * or shows 「没有新的事。」 / "Nothing new." once at least one readable source answered with 0,
 * or returns `undefined` when nothing readable has answered cleanly.
 */
export function resolveContactsHeaderStateWithFriends(input: {
  waitsCounts: HarnessWaitsCounts | null | undefined;
  canReadWaits: boolean;
  waitsStale?: boolean;
  lettersEnabled: boolean;
  waitingRequests: number | null;
  t: TFunction;
}): string | undefined {
  const { waitsCounts, canReadWaits, waitsStale, lettersEnabled, waitingRequests, t } = input;
  if (!lettersEnabled) {
    return resolveContactsHeaderState(waitsCounts, canReadWaits, t, { stale: waitsStale });
  }

  const problemKnown =
    canReadWaits && !waitsStale && typeof waitsCounts?.problem === 'number' && Number.isFinite(waitsCounts.problem);
  const problem = problemKnown ? waitsCounts!.problem! : null;
  const requestsKnown = typeof waitingRequests === 'number' && Number.isFinite(waitingRequests);
  const requests = requestsKnown ? waitingRequests : null;

  const parts: string[] = [];
  if (problem !== null && problem > 0) {
    parts.push(t('contacts.header.problemWaits', { count: problem }));
  }
  if (requests !== null && requests > 0) {
    parts.push(t('contacts.header.waitingRequests', { count: requests }));
  }

  if (parts.length === 2) {
    return t('contacts.header.bothParts', { first: parts[0], second: parts[1] });
  }
  if (parts.length === 1) {
    return parts[0];
  }
  if (problemKnown || requestsKnown) {
    return t('contacts.header.nothingNew');
  }
  return undefined;
}

export function buildOutsideFriendRow(
  friend: LetterFriend,
  t: TFunction,
  now: number,
  resolveBotName: (handle: string) => string,
): FriendListRowModel {
  const trimmedName = friend.name ? normalizeSingleLine(friend.name) : '';
  const title = trimmedName || friend.address;
  const mono = !trimmedName;
  // 「我的另一台」 ONLY for `same_owner: true` (`null` writes nothing about ownership).
  const aside =
    friend.same_owner === true
      ? t('contacts.mailFriends.myOtherAvibe')
      : trimmedName
        ? friend.avibe
        : undefined;

  let line: string;
  let tone: FriendListRowTone = 'default';
  if (friend.state === 'stopped') {
    line = t('contacts.mailFriends.row.stopped');
    tone = 'warning';
  } else if (friend.state === 'paused') {
    line = t('contacts.mailFriends.row.paused');
  } else {
    const dealings = friend.with && friend.with.length > 0
      ? [...friend.with].sort((a, b) => compareEpochDesc(a.last, b.last))
      : [];
    const latest = dealings[0];
    if (latest) {
      const partnerName = resolvePartnerDisplayName(latest.bot, latest.name, resolveBotName);
      const rel = formatRelativeTimestamp(latest.last, t, now);
      line = rel
        ? t('contacts.mailFriends.row.dealingWithTime', { partner: partnerName, time: rel })
        : t('contacts.mailFriends.row.dealing', { partner: partnerName });
    } else {
      line = t('contacts.mailFriends.row.noDealings');
    }
  }

  return {
    kind: 'friend',
    id: friend.id,
    title,
    mono,
    aside,
    line,
    tone,
  };
}

export function buildSentRequestRow(
  sent: LetterSentRequest,
  t: TFunction,
): FriendListRowModel {
  const trimmedName = sent.name ? normalizeSingleLine(sent.name) : '';
  const title = trimmedName || sent.address;
  const mono = !trimmedName;
  const aside = trimmedName ? sent.avibe : undefined;

  let line: string;
  let tone: FriendListRowTone = 'default';
  if (sent.state === 'no_answer') {
    line = t('contacts.mailFriends.row.sentNoAnswer');
  } else if (sent.state === 'held_back') {
    line = t('contacts.mailFriends.row.sentHeldBack');
    tone = 'failed';
  } else {
    line = t('contacts.mailFriends.row.sentWaiting');
  }

  return {
    kind: 'sent',
    id: sent.id,
    title,
    mono,
    aside,
    line,
    tone,
  };
}

export function buildFriendAndSentRows(
  friends: readonly LetterFriend[],
  sent: readonly LetterSentRequest[],
  t: TFunction,
  now: number,
  resolveBotName: (handle: string) => string,
): FriendListRowModel[] {
  return [
    ...sortFriendsForList(friends).map((friend) => buildOutsideFriendRow(friend, t, now, resolveBotName)),
    ...sent.map((item) => buildSentRequestRow(item, t)),
  ];
}

export function buildBlockedRows(
  blocked: readonly LetterBlockedEntry[],
  t: TFunction,
  language: string,
): BlockedListRowModel[] {
  return blocked.map((entry) => {
    const trimmedName = entry.name ? normalizeSingleLine(entry.name) : '';
    const date = formatShortLocalDate(entry.at, language);
    return {
      id: entry.id,
      title: trimmedName || entry.address,
      mono: !trimmedName,
      line: date
        ? t('contacts.mailFriends.blocked.rowLine', { date })
        : t('contacts.mailFriends.blocked.rowLinePlain'),
    };
  });
}

/**
 * Turn `friends[].with` around for a partner's card (`在和谁来往`):
 * outside friends that have exchanged letters with `partnerHandle`, newest `last` first.
 */
export function buildPartnerDealings(
  partnerHandle: string,
  friends: readonly LetterFriend[],
  t: TFunction,
  now: number,
): PartnerDealingRowModel[] {
  const rows: PartnerDealingRowModel[] = [];
  for (const friend of friends) {
    const dealings = friend.with;
    if (!dealings || dealings.length === 0) continue;
    const match = dealings.find((d) => d.bot === partnerHandle);
    if (!match || match.letters <= 0) continue;
    const trimmedName = friend.name ? normalizeSingleLine(friend.name) : '';
    const rel = formatRelativeTimestamp(match.last, t, now);
    const line = rel
      ? t('contacts.card.dealingLineWithTime', {
          address: friend.address,
          count: match.letters,
          time: rel,
        })
      : t('contacts.card.dealingLine', {
          address: friend.address,
          count: match.letters,
        });
    rows.push({
      friendId: friend.id,
      name: trimmedName || friend.address,
      address: friend.address,
      mono: !trimmedName,
      letters: match.letters,
      last: match.last,
      line,
    });
  }
  return rows.sort((a, b) => compareEpochDesc(a.last, b.last));
}

/** Extract the Avibe name after `@` from an address like `ops@harbor`. */
export function extractAvibeFromAddress(address: string): string {
  const trimmed = address.trim();
  const at = trimmed.lastIndexOf('@');
  if (at >= 0 && at < trimmed.length - 1) return trimmed.slice(at + 1);
  return trimmed;
}

/** Map a server refusal code from `/api/mail/friends/*` to user-facing localized copy. */
export function formatFriendsRefusal(
  refusal: FriendsRefusal,
  t: TFunction,
  _language?: string,
): string {
  switch (refusal.error) {
    case 'invalid_address':
      return t('contacts.mailFriends.refusal.invalidAddress');
    case 'unknown_avibe':
      return t('contacts.mailFriends.refusal.unknownAvibe');
    case 'self':
      return t('contacts.mailFriends.refusal.self');
    case 'already_friend':
      return t('contacts.mailFriends.refusal.alreadyFriend');
    case 'already_asked':
      return t('contacts.mailFriends.refusal.alreadyAsked');
    case 'no_own_mailbox':
      return t('contacts.mailFriends.refusal.noOwnMailbox');
    case 'limit': {
      const mins = Math.max(1, Math.ceil(refusal.retry_after / 60));
      return refusal.retry_after > 0
        ? t('contacts.mailFriends.refusal.limitWithWait', { minutes: mins })
        : t('contacts.mailFriends.refusal.limit');
    }
    case 'confirm':
      return t('contacts.mailFriends.add.confirmKeyChanged');
    case 'changed':
      return t('contacts.mailFriends.refusal.changed');
    case 'not_paired':
      return t('letters.mailbox.open.unpaired');
    case 'pair_again':
      return t('letters.mailbox.open.pairAgain');
    case 'not_offered':
      return t('letters.mailbox.open.notOffered');
    case 'invalid_request':
    case 'later':
    case 'forbidden':
    case 'unknown':
    default:
      return t('contacts.mailFriends.refusal.failed');
  }
}
