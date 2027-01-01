// Pure view-model helpers for the Friends slice of 通讯录 (Contacts):
// friend sorting (newest `last`, then newest `since`), list rows, blocked rows,
// partner card dealings, action-specific refusal copy, local calendar date
// formatting, bidi/zero-width sanitization, and combined header state.
import type { TFunction } from 'i18next';

import {
  FRIEND_NAME_MAX_LENGTH,
  FRIEND_REMARK_MAX_LENGTH,
  type FriendActor,
  type FriendsRefusal,
  type LetterBlockedEntry,
  type LetterFriend,
  type OwnAvibe,
  type OwnPartner,
} from '@/components/workbench/letters/friendsApi';
import type { OutsideFacts, QuietSenderReason } from '@/components/workbench/letters/quietMailApi';

import { AVIBE_MAIL_SUFFIX } from '@/components/workbench/letters/partnerMailboxApi';
import { nameHue, type BotAvatar } from '@/lib/bots';

import {
  formatRelativeTimestamp,
  normalizeSingleLine,
} from './contactsModel';

export type FriendListRowTone = 'default' | 'warning' | 'failed';

export type FriendListRowModel = {
  id: string;
  address?: string;
  avatar?: BotAvatar | null;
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
  aside?: string;
  line: string;
};

/** A partner on another Avibe of his, in 「我的实例」: one row for each name of each such Avibe. */
export type OwnListRowModel = {
  /** Unique in the list, and what `selectedOutsideKey` names when its card is open. */
  key: string;
  address?: string;
  avatar?: BotAvatar | null;
  /** How he calls it, or its own name. */
  title: string;
  /** The Avibe it lives on. */
  avibe: string;
  line?: string | null;
  tone?: FriendListRowTone;
};

export type PartnerDealingRowModel = {
  /** Of 「我的实例」 the key of its row (`readOwnKey`). */
  friendId: string;
  name: string;
  address: string;
  avatar?: BotAvatar | null;
  mono: boolean;
  letters: number;
  last: string | null;
  line: string;
};

export type FriendsRefusalContext =
  | 'find'
  | 'add'
  | 'edit'
  | 'agree'
  | 'decline'
  | 'block'
  | 'unblock'
  | 'remove';

// Strip Unicode bidi overrides/isolates/marks and zero-width characters from stranger text.
const UNSAFE_DISPLAY_CHARS_RE = /[\u061C\u180E\u200B-\u200F\u202A-\u202E\u2060\u2066-\u2069\uFEFF]/g;
// Visually empty filler characters (Hangul Filler U+3164/U+115F/U+1160/U+FFA0, Braille Blank U+2800)
// stripped from names ONLY (never from letter body text) so blank-looking names count as none.
const VISUALLY_EMPTY_NAME_CHARS_RE = /[\u115F\u1160\u2800\u3164\uFFA0]/g;
// Strip quotation marks from stranger-provided names so they cannot close surrounding 「…」 / “…” frames.
const STRANGER_NAME_QUOTES_RE = /[「」『』“”„"]/g;
const BARE_DATE_RE = /^(\d{4})-(\d{2})-(\d{2})$/;
const JUST_ADDED_WINDOW_MS = 10 * 60_000;
// `useMinute()` floors `now` to the current minute, so a just-created timestamp may sit up to 60 s ahead.
const MINUTE_CLOCK_SLACK_MS = 60_000;

/** Remove direction marks and zero-width characters before rendering stranger-provided text. */
export function sanitizeDisplayText(raw: string): string {
  return raw.replace(UNSAFE_DISPLAY_CHARS_RE, '');
}

/** Sanitize a stranger-provided display name: strip bidi/zero-width marks, visually empty fillers, and framing quotes. */
export function sanitizeStrangerName(raw: string): string {
  return sanitizeDisplayText(raw)
    .replace(VISUALLY_EMPTY_NAME_CHARS_RE, '')
    .replace(STRANGER_NAME_QUOTES_RE, '');
}

/** Canonicalize a contact or sender address for stable hue derivation:
 *  trimmed, lowercase, `+tag` stripped from the local part, and `.avibe.email`
 *  stripped so `name@avibe` and `name@avibe.avibe.email` yield the same colour. */
export function canonicalContactAddress(address: string): string {
  const trimmed = address.trim().toLowerCase();
  const at = trimmed.lastIndexOf('@');
  if (at < 0) {
    return trimmed.endsWith(AVIBE_MAIL_SUFFIX)
      ? trimmed.slice(0, -AVIBE_MAIL_SUFFIX.length)
      : trimmed;
  }
  const rawLocal = trimmed.slice(0, at);
  const plus = rawLocal.indexOf('+');
  const local = plus > 0 ? rawLocal.slice(0, plus) : rawLocal;
  const rawHost = trimmed.slice(at + 1);
  const host = rawHost.endsWith(AVIBE_MAIL_SUFFIX)
    ? rawHost.slice(0, -AVIBE_MAIL_SUFFIX.length)
    : rawHost;
  return `${local}@${host}`;
}

export function contactAddressHue(address: string): number {
  return nameHue(canonicalContactAddress(address));
}

/** First grapheme uppercase for a friend/request monogram tile. */
export function monogramInitial(text: string): string {
  const trimmed = sanitizeStrangerName(text).trim();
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

/** What he calls it, else what it calls itself, made safe to show. Empty: it has only its address. */
export const cleanFriendName = ({ name, named }: Pick<LetterFriend, 'name' | 'named'>): string =>
  name ? (named ? sanitizeDisplayText(name) : sanitizeStrangerName(name)).trim() : '';

export const shownFriendName = (friend: LetterFriend): string => cleanFriendName(friend) || friend.address;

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

/**
 * Whole local calendar days remaining until a kept letter's deletion moment.
 * Prefers the exact UTC ISO `gone_at` (converted to the reader's local calendar day) and
 * falls back to bare calendar date `gone_on`.
 */
export function daysUntilExpiry(
  goneAt: string | null | undefined,
  goneOn: string | null | undefined,
  now: number,
): number | null {
  if (goneAt) {
    const parsed = new Date(goneAt.trim());
    if (!Number.isNaN(parsed.getTime())) {
      const targetDay = new Date(parsed.getFullYear(), parsed.getMonth(), parsed.getDate());
      const today = new Date(now);
      const startOfToday = new Date(today.getFullYear(), today.getMonth(), today.getDate());
      const diffDays = Math.round((targetDay.getTime() - startOfToday.getTime()) / 86_400_000);
      return diffDays > 0 ? diffDays : null;
    }
  }
  return daysUntilLocalDate(goneOn, now);
}

/**
 * Whole calendar days remaining until a bare `YYYY-MM-DD` expiry date in the reader's local zone,
 * or `null` when the date cannot be parsed or is already today/past.
 */
export function daysUntilLocalDate(dateStr: string | null | undefined, now: number): number | null {
  if (!dateStr) return null;
  const match = BARE_DATE_RE.exec(dateStr.trim());
  if (!match) return null;
  const year = Number(match[1]);
  const month = Number(match[2]);
  const day = Number(match[3]);
  const target = new Date(year, month - 1, day);
  if (target.getFullYear() !== year || target.getMonth() !== month - 1 || target.getDate() !== day) {
    return null;
  }
  const today = new Date(now);
  const startOfToday = new Date(today.getFullYear(), today.getMonth(), today.getDate());
  const diffDays = Math.round((target.getTime() - startOfToday.getTime()) / 86_400_000);
  return diffDays > 0 ? diffDays : null;
}

/** Format an ISO UTC timestamp or bare calendar date (`YYYY-MM-DD`) in the reader's local zone.
 * A bare calendar date is interpreted as a local calendar day (never UTC midnight).
 * Includes the year when the date is in a different calendar year from `now`.
 */
export function formatShortLocalDate(
  iso: string | null | undefined,
  language: string,
  now?: number,
): string | null {
  if (!iso) return null;
  const trimmed = iso.trim();
  if (!trimmed) return null;

  let parsed: Date;
  const bareMatch = BARE_DATE_RE.exec(trimmed);
  if (bareMatch) {
    const year = Number(bareMatch[1]);
    const month = Number(bareMatch[2]);
    const day = Number(bareMatch[3]);
    parsed = new Date(year, month - 1, day);
    if (
      parsed.getFullYear() !== year
      || parsed.getMonth() !== month - 1
      || parsed.getDate() !== day
    ) {
      return null;
    }
  } else {
    parsed = new Date(trimmed);
    if (Number.isNaN(parsed.getTime())) return null;
  }

  const referenceYear = new Date(now ?? Date.now()).getFullYear();
  const includeYear = parsed.getFullYear() !== referenceYear;
  if (language.startsWith('zh')) {
    // As the other pages write it: spaces around the numbers.
    const day = `${parsed.getMonth() + 1} 月 ${parsed.getDate()} 日`;
    return includeYear ? `${parsed.getFullYear()} 年 ${day}` : day;
  }
  try {
    return new Intl.DateTimeFormat('en-US', {
      ...(includeYear ? { year: 'numeric' } : {}),
      month: 'short',
      day: 'numeric',
    }).format(parsed);
  } catch {
    return includeYear
      ? `${parsed.getFullYear()}-${String(parsed.getMonth() + 1).padStart(2, '0')}-${String(parsed.getDate()).padStart(2, '0')}`
      : `${parsed.getMonth() + 1}/${parsed.getDate()}`;
  }
}

/** Resolve a partner's display name, preferring `{ bot, name }` from the server even if the partner was removed. */
export function resolvePartnerDisplayName(
  handle: string | null | undefined,
  serverName: string | null | undefined,
  resolveBotName: (handle: string) => string,
): string {
  // The roster's name first: it is the one the list shows, also for the main
  // partner, whose unnamed row the server can only call by its handle. Empty
  // for a partner that is not in the list any more.
  const fromRoster = handle ? resolveBotName(handle) : '';
  if (fromRoster) return fromRoster;
  const fromServer = serverName ? sanitizeDisplayText(serverName).trim() : '';
  return fromServer || handle || '';
}

export function resolveActorPartnerName(
  actor: FriendActor,
  resolveBotName: (handle: string) => string,
): string {
  return resolvePartnerDisplayName(actor.bot, actor.name, resolveBotName);
}

/** The line under the Contacts title: only while something waits for his answer, otherwise none. */
export function resolveContactsHeaderState(waiting: number | null, lettersEnabled: boolean, t: TFunction): string | undefined {
  if (!lettersEnabled || !waiting || !Number.isFinite(waiting)) return undefined;
  return t('contacts.header.waiting', { count: waiting });
}

export function buildOutsideFriendRow(
  friend: LetterFriend,
  t: TFunction,
  now: number,
  resolveBotName: (handle: string) => string,
  isOwner = true,
): FriendListRowModel {
  const cleanedName = friend.name
    ? normalizeSingleLine(friend.named ? friend.name : sanitizeStrangerName(friend.name))
    : '';
  const title = cleanedName || friend.address;
  const mono = !cleanedName;
  // 「我的另一台」/「所有者的另一台」 ONLY for `same_owner: true` (`null` writes nothing about ownership).
  // An ordinary address stands there whole: its domain alone names a provider, not a person.
  const aside = friend.outside && cleanedName ? friend.address :
    friend.same_owner === true
      ? t(isOwner ? 'contacts.mailFriends.myOtherAvibe' : 'contacts.mailFriends.ownerOtherAvibe')
      : cleanedName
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
      const sinceMs = parseEpochMs(friend.since);
      const justAdded =
        sinceMs !== Number.NEGATIVE_INFINITY
        && sinceMs - now <= MINUTE_CLOCK_SLACK_MS
        && now - sinceMs <= JUST_ADDED_WINDOW_MS;
      const sinceRel = justAdded
        ? formatRelativeTimestamp(friend.since, t, Math.max(now, sinceMs))
        : null;
      line = sinceRel
        ? t('contacts.mailFriends.row.justAdded', { time: sinceRel })
        : t('contacts.mailFriends.row.noDealings');
    }
  }

  return {
    id: friend.id,
    address: friend.address,
    avatar: friend.avatar,
    title,
    mono,
    aside,
    line,
    tone,
  };
}

export const buildFriendRows = (
  friends: readonly LetterFriend[],
  t: TFunction,
  now: number,
  resolveBotName: (handle: string) => string,
  isOwner = true,
): FriendListRowModel[] => sortFriendsForList(friends).map((friend) => buildOutsideFriendRow(friend, t, now, resolveBotName, isOwner));

/** One partner of 「我的实例」: its Avibe's number and the name it writes from. */
export const ownKey = (id: string, name: string): string => `${id}:${name}`;
export function readOwnKey(key: string): { id: string; name: string | null } {
  const at = key.indexOf(':');
  return at < 0 ? { id: key, name: null } : { id: key.slice(0, at), name: key.slice(at + 1) || null };
}

/**
 * A partner on another Avibe of his, as the friends' card and rows take one. Without `name`, or with one that Avibe no
 * longer tells of: its first. An Avibe that has told no names yet stands under its own.
 */
/** Where one line has to tell it from everybody: his name for it, else its own with its Avibe's, for many a main partner has the same one. As the
 *  server says it in 「邮件」 (`mail_own.called`). Null: it has none, and its address stands. */
export const ownPartnerLabel = (own: OwnAvibe, partner: OwnPartner | null | undefined): string | null =>
  partner?.called || (partner?.display && sanitizeStrangerName(partner.display).trim() ? `${sanitizeStrangerName(partner.display).trim()} · ${own.avibe}` : null);

export type ContactMentionEntry = {
  kind: 'mail';
  address: string;
  /** The name he gave it, else its own (for own Avibes: `display · avibe`), else the address. */
  display_name: string;
  /** False when unnamed (`display_name === address`), so the picker does not print the address twice. */
  has_name: boolean;
};

/**
 * Contacts offered in the `@` picker of partner chats: active Avibe friends,
 * partners of his own other Avibes, and ordinary email addresses in Contacts.
 * Ordered newest `last` then newest `since`, deduplicated strictly by address.
 */
export function buildContactMentionEntries(
  friends: readonly LetterFriend[],
  own: readonly OwnAvibe[],
): ContactMentionEntry[] {
  type Ranked = { entry: ContactMentionEntry; last: string | null; since: string };
  const ranked: Ranked[] = [];
  for (const avibe of own) {
    for (const partner of avibe.names) {
      const address = `${partner.name}@${avibe.avibe}`;
      if (!address.includes('@') || /[>\s]/.test(address)) continue;
      const label = ownPartnerLabel(avibe, partner);
      ranked.push({
        entry: {
          kind: 'mail',
          address,
          display_name: label || address,
          has_name: Boolean(label),
        },
        last: partner.last ?? null,
        since: avibe.since,
      });
    }
  }
  for (const friend of friends) {
    const address = friend.address.trim();
    if (!address || !address.includes('@') || /[>\s]/.test(address)) continue;
    const rawName = friend.name
      ? normalizeSingleLine(friend.named ? friend.name : sanitizeDisplayText(friend.name))
      : '';
    ranked.push({
      entry: {
        kind: 'mail',
        address,
        display_name: rawName || address,
        has_name: Boolean(rawName),
      },
      last: friend.last ?? null,
      since: friend.since,
    });
  }
  ranked.sort((a, b) => {
    const lastDiff = compareEpochDesc(a.last, b.last);
    if (lastDiff !== 0) return lastDiff;
    return compareEpochDesc(a.since, b.since);
  });
  const seen = new Set<string>();
  const out: ContactMentionEntry[] = [];
  for (const { entry } of ranked) {
    const key = entry.address.toLowerCase();
    if (seen.has(key)) continue;
    seen.add(key);
    out.push(entry);
  }
  return out;
}

export function ownPartnerAsFriend(own: OwnAvibe, name: string | null): LetterFriend {
  const partner = own.names.find((item) => item.name === name) ?? own.names[0];
  return {
    id: own.id,
    avibe: own.avibe,
    address: partner ? `${partner.name}@${own.avibe}` : own.avibe,
    name: partner?.called ?? partner?.display ?? null,
    avatar: partner?.avatar,
    named: Boolean(partner?.called),
    remark: partner?.remark ?? null,
    since: own.since,
    added_by: { kind: 'owner', bot: null },
    state: own.state,
    key_changed: own.key_changed,
    same_owner: true,
    same_owner_claim: false,
    with: partner?.with ?? [],
    last: partner?.last ?? null,
  };
}

/** Each partner of his other Avibes, whoever wrote last first. */
const ownPartners = (own: readonly OwnAvibe[]): { key: string; friend: LetterFriend }[] =>
  sortFriendsForList(
    own.flatMap((avibe) =>
      (avibe.names.length > 0 ? avibe.names.map((item) => item.name) : ['']).map((name) => ({
        ...ownPartnerAsFriend(avibe, name),
        id: ownKey(avibe.id, name),
      })),
    ),
  ).map((friend) => ({ key: friend.id, friend }));

export function buildOwnRows(
  own: readonly OwnAvibe[],
  t: TFunction,
  now: number,
  resolveBotName: (handle: string) => string,
): OwnListRowModel[] {
  return ownPartners(own).map(({ key, friend }) => {
    // Nobody became friends here: without letters the row says that there are none yet.
    const row = buildOutsideFriendRow({ ...friend, since: '' }, t, now, resolveBotName);
    // Its Avibe stands beside it, so without a name of its own it is the name it writes from, not the whole address.
    const { name } = readOwnKey(key);
    return { key, address: friend.address, avatar: friend.avatar, title: row.mono && name ? name : row.title, avibe: name ? friend.avibe : '', line: row.line, tone: row.tone };
  });
}

/**
 * Blocked entries: a blocked stranger (`was !== 'friend'`) stands strictly under its verified address
 * (`deals@bulk`), never under a self-claimed name; a blocked friend shows its sanitized name or address.
 */
export function buildBlockedRows(
  blocked: readonly LetterBlockedEntry[],
  t: TFunction,
): BlockedListRowModel[] {
  return blocked.map((entry) => {
    const friendName =
      entry.was === 'friend' && entry.name ? normalizeSingleLine(sanitizeStrangerName(entry.name)) : '';
    return {
      id: entry.id,
      // 「不是我的」 was said of a whole Avibe, not of one of its partners.
      title: friendName || (entry.was === 'own' ? entry.avibe : entry.address),
      mono: !friendName,
      aside: friendName ? entry.avibe : undefined,
      line: t('contacts.mailFriends.blocked.rowLine'),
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
  own: readonly OwnAvibe[] = [],
): PartnerDealingRowModel[] {
  const rows: PartnerDealingRowModel[] = [];
  for (const friend of [...friends, ...ownPartners(own).map((item) => item.friend)]) {
    const dealings = friend.with;
    if (!dealings || dealings.length === 0) continue;
    const match = dealings.find((d) => d.bot === partnerHandle);
    if (!match || match.letters <= 0) continue;
    const trimmedName = friend.name
      ? normalizeSingleLine(friend.named ? friend.name : sanitizeDisplayText(friend.name))
      : '';
    const rel = formatRelativeTimestamp(match.last, t, now);
    // A friend without a name already has its address as the title.
    const keys = trimmedName
      ? (['contacts.card.dealingLineWithTime', 'contacts.card.dealingLine'] as const)
      : (['contacts.mailFriends.card.dealingLettersWithTime', 'contacts.mailFriends.card.dealingLetters'] as const);
    const values = { address: friend.address, count: match.letters };
    const line = rel ? t(keys[0], { ...values, time: rel }) : t(keys[1], values);
    rows.push({
      friendId: friend.id,
      name: trimmedName || friend.address,
      address: friend.address,
      avatar: friend.avatar,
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

function fallbackFailureForContext(context: FriendsRefusalContext, t: TFunction): string {
  switch (context) {
    case 'find':
      return t('contacts.mailFriends.add.findLater');
    case 'add':
      return t('contacts.mailFriends.refusal.failedAdd');
    case 'edit':
      return t('contacts.mailFriends.refusal.failedEdit');
    case 'remove':
      return t('contacts.mailFriends.refusal.failedRemove');
    case 'block':
      return t('contacts.mailFriends.refusal.failedBlock');
    case 'unblock':
      return t('contacts.mailFriends.refusal.failedUnblock');
    case 'agree':
    case 'decline':
    default:
      return t('contacts.mailFriends.refusal.failedGeneric');
  }
}

/** Up to three by name, more of them as the first two and how many. */
function fewNames(names: readonly string[], t: TFunction): string {
  const shown = names.map((name) => sanitizeDisplayText(name).trim());
  const joined = (some: string[]) => some.join(t('contacts.mailFriends.add.othersJoin'));
  return shown.length <= 3 ? joined(shown) : t('contacts.mailFriends.add.othersMore', { names: joined(shown.slice(0, 2)), count: shown.length, more: shown.length - 2 });
}

/** Map a server refusal code from `/api/mail/friends/*` to action-appropriate localized copy. */
export function formatFriendsRefusal(
  refusal: FriendsRefusal,
  t: TFunction,
  options?: { context?: FriendsRefusalContext; timedOut?: boolean; avibe?: string },
): string {
  const context = options?.context ?? 'add';
  if (options?.timedOut && context !== 'find') {
    return t('contacts.mailFriends.refusal.timedOut');
  }
  switch (refusal.error) {
    case 'invalid_address':
      return context === 'find'
        ? t('contacts.mailFriends.add.findInvalidFormat')
        : t('contacts.mailFriends.refusal.invalidAddress');
    case 'unknown_avibe':
      return options?.avibe
        ? t('contacts.mailFriends.add.findNotFound', { avibe: options.avibe })
        : t('contacts.mailFriends.refusal.unknownAvibe');
    case 'self':
      return t('contacts.mailFriends.refusal.self');
    case 'already_friend':
      return t('contacts.mailFriends.refusal.alreadyFriend');
    case 'no_own_mailbox':
      return t('contacts.mailFriends.refusal.noOwnMailbox');
    case 'limit': {
      const mins = Math.max(1, Math.ceil(refusal.retry_after / 60));
      if (context === 'find') {
        return refusal.retry_after > 0
          ? t('contacts.mailFriends.refusal.findLimitWithWait', { minutes: mins })
          : t('contacts.mailFriends.refusal.findLimit');
      }
      return refusal.retry_after > 0
        ? t('contacts.mailFriends.refusal.limitWithWait', { minutes: mins })
        : t('contacts.mailFriends.refusal.limit');
    }
    case 'confirm':
      return [
        refusal.other_avibe && t('contacts.mailFriends.add.formerAvibe', { avibe: refusal.other_avibe }),
        refusal.key_changed_on && t('contacts.mailFriends.add.confirmKeyChanged'),
        refusal.others?.length && t('contacts.mailFriends.add.confirmOthers', { names: fewNames(refusal.others, t) }),
      ].filter(Boolean).join('\n');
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
      return fallbackFailureForContext(context, t);
  }
}

/** Judged, and possibly wrongly: the owner can say 「不是垃圾」. */
export const isJudgedJunk = (reason: QuietSenderReason) =>
  reason === 'spam' || reason === 'advertising' || reason === 'scam';

/** Why a sender lies in one of the two boxes, as one short line. */
export function senderReasonKey(reason: QuietSenderReason, outside?: OutsideFacts) {
  switch (reason) {
    case 'no_name': return 'contacts.mailFriends.quiet.reasonNoName' as const;
    case 'blocked': return 'contacts.mailFriends.quiet.reasonBlocked' as const;
    case 'virus': return 'contacts.mailFriends.quiet.reasonVirus' as const;
    case 'spam': return 'contacts.mailFriends.quiet.reasonSpam' as const;
    case 'advertising': return 'contacts.mailFriends.quiet.reasonAdvertising' as const;
    case 'scam': return 'contacts.mailFriends.quiet.reasonScam' as const;
    case 'outside': return outside?.proven
        ? 'contacts.mailFriends.strangers.outside.reason.proven' as const
        : 'contacts.mailFriends.strangers.outside.reason.unproven' as const;
    case 'outside_posing': return 'contacts.mailFriends.strangers.outside.reason.posing' as const;
    case 'outside_unchecked': return 'contacts.mailFriends.strangers.outside.reason.unchecked' as const;
    case 'outside_waits': return 'contacts.mailFriends.strangers.outside.reason.waits' as const;
    default: return `contacts.mailFriends.strangers.reason.${reason}` as const;
  }
}

/** What is known about one ordinary mail in either box. */
export function outsideFactsKey(letter: { reason: QuietSenderReason; address: string; outside?: OutsideFacts }) {
  switch (letter.reason) {
    case 'virus': return 'contacts.mailFriends.quiet.letter.factsVirus' as const;
    case 'spam': return 'contacts.mailFriends.quiet.letter.factsSpam' as const;
    case 'advertising': return 'contacts.mailFriends.quiet.letter.factsAdvertising' as const;
    case 'scam': return 'contacts.mailFriends.quiet.letter.factsScam' as const;
    case 'blocked': return 'contacts.mailFriends.quiet.letter.factsBlockedOutside' as const;
    case 'no_name': return 'contacts.mailFriends.quiet.letter.factsNoName' as const;
    case 'outside_posing': return 'contacts.mailFriends.strangers.outside.facts.posing' as const;
    case 'outside_unchecked': return 'contacts.mailFriends.strangers.outside.facts.unchecked' as const;
    case 'outside_waits': return 'contacts.mailFriends.strangers.outside.facts.waits' as const;
    default:
      if (letter.address === NO_SENDER) return 'contacts.mailFriends.strangers.outside.facts.nobody' as const;
      return letter.outside?.proven
        ? 'contacts.mailFriends.strangers.outside.facts.proven' as const
        : 'contacts.mailFriends.strangers.outside.facts.unproven' as const;
  }
}

/** Stands where a mail named no sender that can be used (`core/mail_outside.py` NOBODY). */
export const NO_SENDER = 'unknown@unknown.invalid';

/** A block on somebody at another Avibe takes the whole of it, unless somebody else of it stands in Contacts. */
const othersThere = ({ address, avibe }: { address: string; avibe: string }, friends: readonly { address: string; avibe: string; outside?: unknown }[]) =>
  friends.filter((item) => !item.outside && item.avibe === avibe && item.address !== address).map((item) => item.address);
export const blocksWholeAvibe = (...args: Parameters<typeof othersThere>) => othersThere(...args).length === 0;

/** What a block takes. Where somebody else of that Avibe stands in Contacts it is this one address, and he reads who stays; else it is the
 *  whole Avibe, for whoever runs it writes under the next name. `target`: how the page calls him, with his address. */
export function blockQuestion(
  t: TFunction,
  language: string,
  { address, avibe, target = address }: { address: string; avibe: string; target?: string },
  friends: readonly { address: string; avibe: string; outside?: unknown }[],
): string {
  const others = othersThere({ address, avibe }, friends);
  return others.length
    ? t('contacts.mailFriends.block.oneAddress', { target, others: new Intl.ListFormat(language, { style: 'narrow', type: 'conjunction' }).format(others) })
    : t('contacts.mailFriends.block.wholeAvibe', { avibe });
}
