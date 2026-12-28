// Friends-of-letters API client, wire types, and strict response parsing
// matching `pages-api.md` ("Friends", "Friends, second reading", and "BLOCK").
// Code-only: zero copy.
import {
  COMMON_REFUSAL_CODES,
  fetchLettersJson,
  isRecord,
  LettersApiError,
  nonEmptyStr,
  nullableStr,
  parseItems,
  parseLargeFiles,
  parseLetterAttachments,
  parseLettersRefusal,
  parseUnavailableReason,
  postLettersJson,
  strOrEmpty,
  wholeNonNegInt,
  type CommonLettersRefusalCode,
  type LetterAttachments,
  type LettersUnavailableReason,
  type SimpleRefusal,
} from './lettersWire';

export const FRIEND_NAME_MAX_LENGTH = 64;
export const FRIEND_NOTE_MAX_LENGTH = 100;
export const FRIEND_REMARK_MAX_LENGTH = 200;

export type FriendState = 'friend' | 'stopped' | 'paused';
export type SentFriendRequestState = 'waiting' | 'no_answer' | 'held_back';
export type FriendActorKind = 'owner' | 'bot' | 'them';
export type FriendRequestAnswer = 'agree' | 'dismiss' | 'block';
export type FriendProposalAnswer = 'agree' | 'decline';
export type OwnAnswer = 'mine' | 'not_mine';
export type FriendAnswerChoice = FriendRequestAnswer | FriendProposalAnswer;
export type FriendKnownKind = 'friend' | 'sent' | 'request' | 'blocked';

export interface FriendActor {
  kind: FriendActorKind;
  bot: string | null;
  /** Partner display name beside `bot` when provided (`{ bot, name }`), even if removed since. */
  name?: string | null;
}

export interface FriendKeyChanged {
  on: string;
  ask_at: string | null;
}

export interface FriendDealing {
  bot: string;
  name: string | null;
  letters: number;
  last: string | null;
}

/** One letter between a friend and a partner, as the owner reads it (`GET /api/mail/friends/read`). */
export interface ExchangedLetter {
  id: string;
  /** Written by the partner here; otherwise by the friend. */
  mine: boolean;
  partner: { bot: string; name: string | null };
  friend: { address: string; name: string | null };
  /** The writer's address. */
  address: string;
  at: string;
  subject: string;
  text: string;
  /** What is known about an own letter, or `null` for one from the friend. */
  state: ExchangedLetterState | null;
  older: string | null;
  more: number;
  /** Ordinary mail: what is proven, and its files. */
  outside?: { proof: OutsideProof } & LetterAttachments;
  /** With an Avibe that is no friend: there is no card, and whether a letter of ours came is never told. */
  stranger?: true;
}

export type ExchangedLetterState =
  | 'left' | 'waiting' | 'uncertain' | 'accepted' | 'taken' | 'noMailbox' | 'full' | 'refused' | 'unreadable'
  | 'keyReplaced' | 'keyChanged' | 'expired' | 'notSent' | 'unknown';

/** What the newest letter from an ordinary address proved: its domain, that the domain offers no proof, or no letter yet. */
export type OutsideProof = 'domain' | 'no_rule' | null;

export interface LetterFriend {
  id: string;
  /** A person with an ordinary mail address. Has no key, no state of its own, and nobody had to agree. */
  outside?: { proof: OutsideProof };
  avibe: string;
  address: string;
  name: string | null;
  named?: boolean;
  remark?: string | null;
  since: string;
  key_since?: string | null;
  added_by: FriendActor;
  state: FriendState;
  key_changed: FriendKeyChanged | null;
  /** `true` = avibe.bot confirmed same owner; `false` = not; `null`/omitted = did not say (write nothing). */
  same_owner?: boolean | null;
  same_owner_claim: boolean;
  /** Partners here who have exchanged letters with this Avibe, newest first. */
  with?: FriendDealing[];
  last?: string | null;
}

export interface IncomingRequestWarning {
  kind: 'other_avibe';
  friend: string;
  /** The name belonged to somebody who is not a friend any more. */
  former?: boolean;
}

export interface LetterIncomingRequest {
  id: string;
  avibe: string;
  address: string;
  name: string | null;
  wants: string | null;
  wants_name?: string | null;
  note: string;
  at: string;
  same_owner_claim: boolean;
  warning: IncomingRequestWarning | null;
  key_changed_on: string | null;
}

export interface LetterFriendProposal {
  id: string;
  bot: string;
  bot_name?: string | null;
  address: string;
  reason: string;
  at: string;
  session: string | null;
}

export interface LetterSentRequest {
  id: string;
  avibe: string;
  address: string;
  name?: string | null;
  named?: boolean;
  note: string;
  at: string;
  by: FriendActor;
  state: SentFriendRequestState;
}

/** A partner on another Avibe of his, by the name it writes from. */
export interface OwnPartner {
  name: string;
  display: string | null;
  last: string | null;
  with: FriendDealing[];
}

/** Another Avibe of his, in 「我的实例」 with every partner it told of. */
export interface OwnAvibe {
  id: string;
  avibe: string;
  since: string;
  last: string | null;
  state: FriendState;
  key_changed: FriendKeyChanged | null;
  /** He had added it himself: whatever he answers, it stays a friend. */
  friend: boolean;
  names: OwnPartner[];
}

/** An Avibe in his account that waits for 「是我的 / 不是我的」. */
export interface OwnAvibeAsk {
  id: string;
  avibe: string;
  at: string;
  said_by: string | null;
  new_key: boolean;
  friend: boolean;
}

export type BlockedOriginKind = 'friend' | 'request' | 'own';

export interface LetterBlockedEntry {
  id: string;
  avibe: string;
  address: string;
  name: string | null;
  at: string;
  /** `"friend"` when blocked from a friend's card; `"request"` when blocked from an incoming request; `"own"`: it is
   *  in his account and he said 「不是我的」. */
  was?: BlockedOriginKind;
  /** Count of silent letters currently kept for this blocked friend (0 for blocked requests). */
  quiet?: number;
}

export type FriendFindResult =
  | { result: 'found'; avibe: string; same_owner: boolean | null; former?: boolean }
  | { result: 'known'; kind: FriendKnownKind; id: string; name: string | null }
  | { result: 'self' }
  /** An ordinary address. `name` is what its newest letter calls its writer. */
  | { result: 'outside'; address: string; name: string | null };

export interface FriendsSnapshot {
  available: boolean;
  /** Ordinary mail comes in here, so an ordinary address can be added. */
  ordinary?: true;
  reason?: LettersUnavailableReason;
  cannot_check: boolean;
  friends: LetterFriend[];
  requests: LetterIncomingRequest[];
  proposals: LetterFriendProposal[];
  sent: LetterSentRequest[];
  blocked: LetterBlockedEntry[];
  /** Both absent where there are none. */
  own?: OwnAvibe[];
  own_asks?: OwnAvibeAsk[];
}

export interface FriendsCountSnapshot {
  available: boolean;
  reason?: LettersUnavailableReason;
  waiting: number;
}

export type FriendsAnswerOutcome =
  | { kind: 'friend'; entry: LetterFriend }
  | { kind: 'sent'; entry: LetterSentRequest }
  | { kind: 'blocked'; entry: LetterBlockedEntry }
  | { kind: 'empty' };

export type FriendsEditOutcome =
  | { kind: 'friend'; entry: LetterFriend }
  | { kind: 'sent'; entry: LetterSentRequest }
  | { kind: 'empty' };

const FRIENDS_SIMPLE_REFUSAL_CODES = [
  ...COMMON_REFUSAL_CODES,
  'invalid_address',
  'invalid_request',
  'unknown_avibe',
  'self',
  'already_friend',
  'already_asked',
  'no_own_mailbox',
] as const;

type FriendsSimpleRefusalCode = (typeof FRIENDS_SIMPLE_REFUSAL_CODES)[number] | CommonLettersRefusalCode;
const FRIENDS_SIMPLE_SET: ReadonlySet<string> = new Set(FRIENDS_SIMPLE_REFUSAL_CODES);

export type FriendsRefusal =
  | SimpleRefusal<FriendsSimpleRefusalCode | 'forbidden' | 'unknown'>
  | { error: 'limit'; retry_after: number }
  /** One yes answers both, so whoever draws this says both. */
  | { error: 'confirm'; key_changed_on: string | null; other_avibe?: string };

export class FriendsApiError extends LettersApiError<FriendsRefusal> {
  constructor(status: number, refusal: FriendsRefusal, message?: string, noServerAnswer = false) {
    super(
      status,
      refusal,
      message ?? `Friends request refused: ${refusal.error} (${status})`,
      'FriendsApiError',
      noServerAnswer,
    );
  }
}

export type FriendsClient = ReturnType<typeof createFriendsClient>;

const FRIEND_STATES: ReadonlySet<string> = new Set<FriendState>(['friend', 'stopped', 'paused']);
const SENT_STATES: ReadonlySet<string> = new Set<SentFriendRequestState>(['waiting', 'no_answer', 'held_back']);
const KNOWN_KINDS: ReadonlySet<string> = new Set<FriendKnownKind>(['friend', 'sent', 'request', 'blocked']);

const makeError = (status: number, refusal: FriendsRefusal, message?: string, noServerAnswer = false) =>
  new FriendsApiError(status, refusal, message, noServerAnswer);

/** Parses either a plain bot handle string or `{ bot, name }` partner ref. */
function parseBotRef(raw: unknown): { bot: string | null; name: string | null } {
  if (typeof raw === 'string') {
    const trimmed = raw.trim();
    return { bot: trimmed.length > 0 ? trimmed : null, name: null };
  }
  if (isRecord(raw)) {
    const bot = nonEmptyStr(raw.bot);
    return { bot, name: nullableStr(raw.name) };
  }
  return { bot: null, name: null };
}

const parseActor = (raw: unknown): FriendActor | null => {
  if (!isRecord(raw) || (raw.kind !== 'owner' && raw.kind !== 'bot' && raw.kind !== 'them')) {
    return null;
  }
  const ref = parseBotRef(raw.bot);
  const name = ref.name ?? nullableStr(raw.name);
  return {
    kind: raw.kind,
    bot: ref.bot,
    ...(name !== null ? { name } : {}),
  };
};

export function parseFriendDealing(raw: unknown): FriendDealing | null {
  if (!isRecord(raw)) return null;
  const ref = parseBotRef(raw.bot);
  if (!ref.bot) return null;
  const letters = wholeNonNegInt(raw.letters);
  if (letters === null) return null;
  const name = ref.name ?? nullableStr(raw.name);
  return {
    bot: ref.bot,
    name,
    letters,
    last: nullableStr(raw.last),
  };
}

const parseOutsideProof = (raw: unknown): OutsideProof => (raw === 'domain' || raw === 'no_rule' ? raw : null);

const parseKeyChanged = (raw: unknown): FriendKeyChanged | null => {
  const on = isRecord(raw) ? nonEmptyStr(raw.on) : null;
  return isRecord(raw) && on ? { on, ask_at: nullableStr(raw.ask_at) } : null;
};

const parseOwnPartner = (raw: unknown): OwnPartner | null => {
  const name = isRecord(raw) ? nonEmptyStr(raw.name) : null;
  if (!isRecord(raw) || !name) return null;
  return { name, display: nonEmptyStr(raw.display), last: nullableStr(raw.last), with: parseItems(raw.with, parseFriendDealing) };
};

export function parseOwnAvibe(raw: unknown): OwnAvibe | null {
  if (!isRecord(raw)) return null;
  const id = nonEmptyStr(raw.id);
  const avibe = nonEmptyStr(raw.avibe);
  if (!id || !avibe || typeof raw.state !== 'string' || !FRIEND_STATES.has(raw.state)) return null;
  return {
    id,
    avibe,
    since: strOrEmpty(raw.since),
    last: nullableStr(raw.last),
    state: raw.state as FriendState,
    key_changed: parseKeyChanged(raw.key_changed),
    friend: raw.friend === true,
    names: parseItems(raw.names, parseOwnPartner),
  };
}

export function parseOwnAvibeAsk(raw: unknown): OwnAvibeAsk | null {
  if (!isRecord(raw)) return null;
  const id = nonEmptyStr(raw.id);
  const avibe = nonEmptyStr(raw.avibe);
  if (!id || !avibe) return null;
  return { id, avibe, at: strOrEmpty(raw.at), said_by: nonEmptyStr(raw.said_by), new_key: raw.new_key === true, friend: raw.friend === true };
}

export function parseLetterFriend(raw: unknown): LetterFriend | null {
  if (!isRecord(raw)) return null;
  const id = nonEmptyStr(raw.id);
  const avibe = nonEmptyStr(raw.avibe);
  const address = nonEmptyStr(raw.address);
  const addedBy = parseActor(raw.added_by);
  if (!id || !avibe || !address || !addedBy || typeof raw.state !== 'string' || !FRIEND_STATES.has(raw.state)) {
    return null;
  }
  const kc = parseKeyChanged(raw.key_changed);
  const sameOwner = typeof raw.same_owner === 'boolean' ? raw.same_owner : null;
  return {
    id,
    ...(isRecord(raw.outside) ? { outside: { proof: parseOutsideProof(raw.outside.proof) } } : {}),
    avibe,
    address,
    name: nullableStr(raw.name),
    named: raw.named === true,
    remark: nullableStr(raw.remark),
    since: strOrEmpty(raw.since),
    key_since: nullableStr(raw.key_since),
    added_by: addedBy,
    state: raw.state as FriendState,
    key_changed: kc,
    same_owner: sameOwner,
    same_owner_claim: raw.same_owner_claim === true,
    with: parseItems(raw.with, parseFriendDealing),
    last: nullableStr(raw.last),
  };
}

export function parseLetterIncomingRequest(raw: unknown): LetterIncomingRequest | null {
  if (!isRecord(raw)) return null;
  const id = nonEmptyStr(raw.id);
  const avibe = nonEmptyStr(raw.avibe);
  const address = nonEmptyStr(raw.address);
  if (!id || !avibe || !address) return null;
  // A warning of an unknown kind (or missing `friend`) leaves out the whole request,
  // never stripping the warning to render a seemingly harmless request.
  let warning: IncomingRequestWarning | null = null;
  if (raw.warning !== null && raw.warning !== undefined) {
    if (!isRecord(raw.warning) || raw.warning.kind !== 'other_avibe') return null;
    const friend = nonEmptyStr(raw.warning.friend);
    if (!friend) return null;
    warning = { kind: 'other_avibe', friend, ...(raw.warning.former === true ? { former: true } : {}) };
  }
  const wantsRef = parseBotRef(raw.wants);
  const wantsName = wantsRef.name ?? nullableStr(raw.wants_name);
  return {
    id,
    avibe,
    address,
    name: nullableStr(raw.name),
    wants: wantsRef.bot,
    ...(wantsName !== null ? { wants_name: wantsName } : {}),
    note: strOrEmpty(raw.note),
    at: strOrEmpty(raw.at),
    same_owner_claim: raw.same_owner_claim === true,
    warning,
    key_changed_on: nullableStr(raw.key_changed_on),
  };
}

export function parseLetterFriendProposal(raw: unknown): LetterFriendProposal | null {
  if (!isRecord(raw)) return null;
  const id = nonEmptyStr(raw.id);
  const botRef = parseBotRef(raw.bot);
  const address = nonEmptyStr(raw.address);
  if (!id || !botRef.bot || !address) return null;
  // Server sends the partner's display name as `name` beside `bot` (or inside `{ bot, name }`).
  const botName = botRef.name ?? nullableStr(raw.name) ?? nullableStr(raw.bot_name);
  return {
    id,
    bot: botRef.bot,
    ...(botName !== null ? { bot_name: botName } : {}),
    address,
    reason: strOrEmpty(raw.reason),
    at: strOrEmpty(raw.at),
    session: nullableStr(raw.session),
  };
}

export function parseLetterSentRequest(raw: unknown): LetterSentRequest | null {
  if (!isRecord(raw)) return null;
  const id = nonEmptyStr(raw.id);
  const avibe = nonEmptyStr(raw.avibe);
  const address = nonEmptyStr(raw.address);
  const by = parseActor(raw.by);
  if (!id || !avibe || !address || !by || typeof raw.state !== 'string' || !SENT_STATES.has(raw.state)) {
    return null;
  }
  return {
    id,
    avibe,
    address,
    name: nullableStr(raw.name),
    named: raw.named === true,
    note: strOrEmpty(raw.note),
    at: strOrEmpty(raw.at),
    by,
    state: raw.state as SentFriendRequestState,
  };
}

export function parseLetterBlockedEntry(raw: unknown): LetterBlockedEntry | null {
  if (!isRecord(raw)) return null;
  const id = nonEmptyStr(raw.id);
  const avibe = nonEmptyStr(raw.avibe);
  const address = nonEmptyStr(raw.address);
  if (!id || !avibe || !address) return null;
  const was: BlockedOriginKind | undefined =
    raw.was === 'friend' || raw.was === 'request' || raw.was === 'own' ? raw.was : undefined;
  const quiet = wholeNonNegInt(raw.quiet);
  return {
    id,
    avibe,
    address,
    name: nullableStr(raw.name),
    at: strOrEmpty(raw.at),
    ...(was !== undefined ? { was } : {}),
    ...(quiet !== null ? { quiet } : {}),
  };
}

export function parseFriendFindResult(raw: unknown): FriendFindResult | null {
  if (!isRecord(raw) || typeof raw.result !== 'string') return null;
  if (raw.result === 'self') return { result: 'self' };
  if (raw.result === 'outside') {
    const address = nonEmptyStr(raw.address);
    return address ? { result: 'outside', address, name: nullableStr(raw.name) } : null;
  }
  if (raw.result === 'found') {
    const avibe = nonEmptyStr(raw.avibe);
    if (!avibe) return null;
    return {
      result: 'found',
      avibe,
      same_owner: typeof raw.same_owner === 'boolean' ? raw.same_owner : null,
      ...(raw.former === true ? { former: true } : {}),
    };
  }
  if (raw.result === 'known') {
    const id = nonEmptyStr(raw.id);
    if (!id || typeof raw.kind !== 'string' || !KNOWN_KINDS.has(raw.kind)) return null;
    return {
      result: 'known',
      kind: raw.kind as FriendKnownKind,
      id,
      name: nullableStr(raw.name),
    };
  }
  return null;
}

export function parseFriendsSnapshot(raw: unknown): FriendsSnapshot | null {
  if (!isRecord(raw)) return null;
  if (raw.available === false) {
    const reason = parseUnavailableReason(raw.reason);
    return {
      available: false,
      ...(reason !== undefined ? { reason } : {}),
      cannot_check: false,
      friends: [],
      requests: [],
      proposals: [],
      sent: [],
      blocked: [],
    };
  }
  if (
    typeof raw.cannot_check !== 'boolean'
    || !Array.isArray(raw.friends)
    || !Array.isArray(raw.requests)
    || !Array.isArray(raw.proposals)
    || !Array.isArray(raw.sent)
  ) {
    return null;
  }
  const own = parseItems(raw.own, parseOwnAvibe);
  const ownAsks = parseItems(raw.own_asks, parseOwnAvibeAsk);
  return {
    available: true,
    ...(raw.ordinary === true ? { ordinary: true as const } : {}),
    ...(own.length > 0 ? { own } : {}),
    ...(ownAsks.length > 0 ? { own_asks: ownAsks } : {}),
    cannot_check: raw.cannot_check,
    friends: parseItems(raw.friends, parseLetterFriend),
    requests: parseItems(raw.requests, parseLetterIncomingRequest),
    proposals: parseItems(raw.proposals, parseLetterFriendProposal),
    sent: parseItems(raw.sent, parseLetterSentRequest),
    blocked: parseItems(raw.blocked, parseLetterBlockedEntry),
  };
}

export function parseFriendsCountSnapshot(raw: unknown): FriendsCountSnapshot | null {
  if (!isRecord(raw)) return null;
  if (raw.available === false) {
    const reason = parseUnavailableReason(raw.reason);
    return { available: false, ...(reason !== undefined ? { reason } : {}), waiting: 0 };
  }
  const waiting = wholeNonNegInt(raw.waiting);
  return waiting === null ? null : { available: true, waiting };
}

export function parseFriendsRefusal(status: number, body: unknown): FriendsRefusal {
  return parseLettersRefusal<FriendsRefusal>(status, body, FRIENDS_SIMPLE_SET, {
    limit: (data) => ({
      error: 'limit',
      retry_after:
        typeof data.retry_after === 'number' && Number.isFinite(data.retry_after) && data.retry_after >= 0
          ? Math.ceil(data.retry_after)
          : 0,
    }),
    confirm: (data) => {
      const other = nonEmptyStr(data.other_avibe);
      const date = nonEmptyStr(data.key_changed_on);
      if (!other && !date) return { error: 'unknown' };
      return { error: 'confirm', key_changed_on: date, ...(other ? { other_avibe: other } : {}) };
    },
  });
}

export function parseFriendsAnswerOutcome(raw: unknown): FriendsAnswerOutcome | null {
  if (!isRecord(raw)) return null;
  if (raw.id === undefined) return { kind: 'empty' };
  const friend = parseLetterFriend(raw);
  if (friend) return { kind: 'friend', entry: friend };
  const sent = parseLetterSentRequest(raw);
  if (sent) return { kind: 'sent', entry: sent };
  if (raw.state === undefined) {
    const blocked = parseLetterBlockedEntry(raw);
    if (blocked) return { kind: 'blocked', entry: blocked };
  }
  if (
    nonEmptyStr(raw.id) !== null
    && typeof raw.state === 'string'
    && !FRIEND_STATES.has(raw.state)
    && !SENT_STATES.has(raw.state)
  ) {
    return { kind: 'empty' };
  }
  return null;
}

export function parseFriendsEditOutcome(raw: unknown): FriendsEditOutcome | null {
  if (!isRecord(raw)) return null;
  if (raw.id === undefined) return { kind: 'empty' };
  const friend = parseLetterFriend(raw);
  if (friend) return { kind: 'friend', entry: friend };
  const sent = parseLetterSentRequest(raw);
  if (sent) return { kind: 'sent', entry: sent };
  return null;
}

const LETTER_FAILURES: Readonly<Record<string, ExchangedLetterState>> = {
  no_mailbox: 'noMailbox',
  mailbox_full: 'full',
  refused: 'refused',
  no_such_bot: 'refused',
  unreadable: 'unreadable',
  unverified_sender: 'unreadable',
  key_replaced: 'keyReplaced',
  key_changed: 'keyChanged',
  blocked: 'keyChanged',
  expired: 'expired',
  given_up: 'notSent',
  withdrawn: 'notSent',
  taken_back: 'notSent',
  no_exchange: 'notSent',
  pairing_reset: 'notSent',
  address_changed: 'notSent',
};

/** A state or reason of a version this one does not know is said to be unknown, never delivered. */
export function exchangedLetterState(state: unknown, reason: unknown, uncertain: boolean): ExchangedLetterState {
  if (state === 'accepted' || state === 'taken' || state === 'left') return state;
  if (state === 'waiting') return uncertain ? 'uncertain' : 'waiting';
  if (state === 'held') return 'keyChanged';
  return (state === 'failed' && typeof reason === 'string' && Object.hasOwn(LETTER_FAILURES, reason) && LETTER_FAILURES[reason]) || 'unknown';
}

export function parseExchangedLetter(raw: unknown): ExchangedLetter | null {
  if (!isRecord(raw) || typeof raw.mine !== 'boolean' || !isRecord(raw.partner) || !isRecord(raw.friend)) return null;
  const id = nonEmptyStr(raw.id);
  const address = nonEmptyStr(raw.address);
  const bot = nonEmptyStr(raw.partner.bot);
  const friend = nonEmptyStr(raw.friend.address);
  const more = wholeNonNegInt(raw.more);
  if (!id || !address || !bot || !friend || more === null) return null;
  return {
    id,
    mine: raw.mine,
    partner: { bot, name: nullableStr(raw.partner.name) },
    friend: { address: friend, name: nullableStr(raw.friend.name) },
    address,
    at: strOrEmpty(raw.at),
    subject: strOrEmpty(raw.subject),
    text: strOrEmpty(raw.text),
    state: raw.mine ? exchangedLetterState(raw.state, raw.reason, raw.uncertain === true) : null,
    older: nullableStr(raw.older),
    more,
    ...(raw.stranger === true ? { stranger: true as const } : {}),
    ...(raw.proof === undefined ? {} : { outside: { proof: parseOutsideProof(raw.proof), ...parseLetterAttachments(raw) } }),
  };
}

async function getParsed<T>(path: string, parse: (raw: unknown) => T | null, signal?: AbortSignal): Promise<T> {
  const { status, body } = await fetchLettersJson(path, signal ? { signal } : undefined, makeError, parseFriendsRefusal);
  const parsed = parse(body);
  if (!parsed) throw makeError(status, { error: 'later' }, `Invalid response from ${path}`, true);
  return parsed;
}

async function postParsed<T>(
  path: string,
  payload: Record<string, unknown>,
  parse: (raw: unknown) => T | null,
  signal?: AbortSignal,
): Promise<T> {
  const { status, body } = await postLettersJson(path, payload, makeError, parseFriendsRefusal, signal);
  const parsed = parse(body);
  if (!parsed) throw makeError(status, { error: 'unknown' }, `Invalid response from ${path}`, true);
  return parsed;
}

export function createFriendsClient() {
  return {
    getCount: (signal?: AbortSignal) => getParsed('/api/mail/friends/count', parseFriendsCountSnapshot, signal),
    /** The newest letter between them, or the one `at` names. */
    readLetter: ({ id, bot, at }: { id: string; bot: string; at?: string | null }, signal?: AbortSignal) =>
      getParsed(`/api/mail/friends/read?${new URLSearchParams({ id, bot, ...(at ? { at } : {}) })}`, parseExchangedLetter, signal),
    /** A larger file of a letter, brought here from avibe.bot. */
    fetchFile: ({ id, n }: { id: string; n: string }) =>
      postParsed('/api/mail/letters/fetch', { id, n }, (raw) => (isRecord(raw) && Array.isArray(raw.later) ? parseLargeFiles(raw.later) : null)),
    getFriends: (signal?: AbortSignal) => getParsed('/api/mail/friends', parseFriendsSnapshot, signal),
    findFriend: ({ address }: { address: string }, signal?: AbortSignal) =>
      postParsed('/api/mail/friends/find', { address }, parseFriendFindResult, signal),
    addFriend: ({ address, name, note, confirmed }: { address: string; name?: string; note?: string; confirmed?: boolean }) =>
      postParsed(
        '/api/mail/friends/add',
        {
          address,
          ...(name ? { name } : {}),
          ...(note ? { note } : {}),
          ...(confirmed ? { confirmed: true } : {}),
        },
        parseLetterSentRequest,
      ),
    /** An ordinary address: no request goes out, and it is there at once. */
    addPerson: ({ address, name }: { address: string; name?: string }) =>
      postParsed('/api/mail/friends/add', { address, ...(name ? { name } : {}) }, (raw) => {
        const entry = parseLetterFriend(raw);
        return entry?.outside ? entry : null;
      }),
    editFriend: ({ id, name, remark }: { id: string; name?: string; remark?: string }) =>
      postParsed(
        '/api/mail/friends/edit',
        {
          id,
          ...(name !== undefined ? { name } : {}),
          ...(remark !== undefined ? { remark } : {}),
        },
        parseFriendsEditOutcome,
      ),
    answerRequest: ({ id, answer }: { id: string; answer: FriendRequestAnswer }) =>
      postParsed('/api/mail/friends/answer', { id, answer }, parseFriendsAnswerOutcome),
    answerProposal: ({ id, answer, confirmed }: { id: string; answer: FriendProposalAnswer; confirmed?: boolean }) =>
      postParsed(
        '/api/mail/friends/answer',
        { id, answer, ...(confirmed ? { confirmed: true } : {}) },
        parseFriendsAnswerOutcome,
      ),
    /** Whether an Avibe in his account is his. What it became comes back: a friend again, or put out. */
    answerOwn: ({ id, answer }: { id: string; answer: OwnAnswer }) =>
      postParsed('/api/mail/friends/own', { id, answer }, parseFriendsAnswerOutcome),
    withdrawSent: async (id: string) => {
      await postParsed('/api/mail/friends/withdraw', { id }, (raw) => (isRecord(raw) ? true : null));
    },
    againSent: ({ id, confirmed }: { id: string; confirmed?: boolean }) =>
      postParsed('/api/mail/friends/again', { id, ...(confirmed ? { confirmed: true } : {}) }, parseLetterSentRequest),
    removeFriend: async (id: string) => {
      await postParsed('/api/mail/friends/remove', { id }, (raw) => (isRecord(raw) ? true : null));
    },
    blockFriend: async (id: string) => {
      await postParsed('/api/mail/friends/block', { id }, (raw) => (isRecord(raw) ? true : null));
    },
    unblockFriend: async (id: string) => {
      await postParsed('/api/mail/friends/unblock', { id }, (raw) => (isRecord(raw) ? true : null));
    },
  };
}

export const defaultFriendsClient = createFriendsClient();
