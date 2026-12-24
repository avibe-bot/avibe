// Friends-of-letters API client, wire types, and strict response parsing
// matching `pages-api.md` ("Friends") to the letter. Code-only: zero copy.
import {
  COMMON_REFUSAL_CODES,
  fetchLettersJson,
  isRecord,
  LettersApiError,
  nonEmptyStr,
  nullableStr,
  parseItems,
  parseLettersRefusal,
  parseUnavailableReason,
  postLettersJson,
  strOrEmpty,
  wholeNonNegInt,
  type CommonLettersRefusalCode,
  type LettersUnavailableReason,
  type SimpleRefusal,
} from './lettersWire';

export const FRIEND_NOTE_MAX_LENGTH = 100;

export type FriendState = 'friend' | 'stopped' | 'paused';
export type SentFriendRequestState = 'waiting' | 'no_answer' | 'held_back';
export type FriendActorKind = 'owner' | 'bot';
export type FriendRequestAnswer = 'agree' | 'dismiss';
export type FriendProposalAnswer = 'agree' | 'decline';
export type FriendAnswerChoice = FriendRequestAnswer | FriendProposalAnswer;

export interface FriendActor {
  kind: FriendActorKind;
  bot: string | null;
}

export interface FriendKeyChanged {
  on: string;
  ask_at: string | null;
}

export interface LetterFriend {
  id: string;
  avibe: string;
  address: string;
  name: string | null;
  since: string;
  added_by: FriendActor;
  state: FriendState;
  key_changed: FriendKeyChanged | null;
  same_owner_claim: boolean;
}

export interface IncomingRequestWarning {
  kind: 'other_avibe';
  friend: string;
}

export interface LetterIncomingRequest {
  id: string;
  avibe: string;
  address: string;
  name: string | null;
  wants: string | null;
  note: string;
  at: string;
  same_owner_claim: boolean;
  warning: IncomingRequestWarning | null;
  key_changed_on: string | null;
}

export interface LetterFriendProposal {
  id: string;
  bot: string;
  address: string;
  reason: string;
  at: string;
  session: string | null;
}

export interface LetterSentRequest {
  id: string;
  avibe: string;
  address: string;
  note: string;
  at: string;
  by: FriendActor;
  state: SentFriendRequestState;
}

export interface FriendsSnapshot {
  available: boolean;
  reason?: LettersUnavailableReason;
  cannot_check: boolean;
  friends: LetterFriend[];
  requests: LetterIncomingRequest[];
  proposals: LetterFriendProposal[];
  sent: LetterSentRequest[];
}

export interface FriendsCountSnapshot {
  available: boolean;
  reason?: LettersUnavailableReason;
  waiting: number;
}

export type FriendsAnswerOutcome =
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
  | { error: 'confirm'; key_changed_on: string };

export class FriendsApiError extends LettersApiError<FriendsRefusal> {
  constructor(status: number, refusal: FriendsRefusal, message?: string) {
    super(status, refusal, message ?? `Friends request refused: ${refusal.error} (${status})`, 'FriendsApiError');
  }
}

export type FriendsClient = ReturnType<typeof createFriendsClient>;

const FRIEND_STATES: ReadonlySet<string> = new Set<FriendState>(['friend', 'stopped', 'paused']);
const SENT_STATES: ReadonlySet<string> = new Set<SentFriendRequestState>(['waiting', 'no_answer', 'held_back']);

const makeError = (status: number, refusal: FriendsRefusal, message?: string) =>
  new FriendsApiError(status, refusal, message);

const parseActor = (raw: unknown): FriendActor | null =>
  isRecord(raw) && (raw.kind === 'owner' || raw.kind === 'bot')
    ? { kind: raw.kind, bot: nullableStr(raw.bot) }
    : null;

export function parseLetterFriend(raw: unknown): LetterFriend | null {
  if (!isRecord(raw)) return null;
  const id = nonEmptyStr(raw.id);
  const avibe = nonEmptyStr(raw.avibe);
  const address = nonEmptyStr(raw.address);
  const addedBy = parseActor(raw.added_by);
  if (!id || !avibe || !address || !addedBy || typeof raw.state !== 'string' || !FRIEND_STATES.has(raw.state)) {
    return null;
  }
  const kc = isRecord(raw.key_changed) && nonEmptyStr(raw.key_changed.on)
    ? { on: nonEmptyStr(raw.key_changed.on)!, ask_at: nullableStr(raw.key_changed.ask_at) }
    : null;
  return {
    id,
    avibe,
    address,
    name: nullableStr(raw.name),
    since: strOrEmpty(raw.since),
    added_by: addedBy,
    state: raw.state as FriendState,
    key_changed: kc,
    same_owner_claim: raw.same_owner_claim === true,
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
    warning = { kind: 'other_avibe', friend };
  }
  return {
    id,
    avibe,
    address,
    name: nullableStr(raw.name),
    wants: nullableStr(raw.wants),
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
  const bot = nonEmptyStr(raw.bot);
  const address = nonEmptyStr(raw.address);
  if (!id || !bot || !address) return null;
  return {
    id,
    bot,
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
    note: strOrEmpty(raw.note),
    at: strOrEmpty(raw.at),
    by,
    state: raw.state as SentFriendRequestState,
  };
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
  return {
    available: true,
    cannot_check: raw.cannot_check,
    friends: parseItems(raw.friends, parseLetterFriend),
    requests: parseItems(raw.requests, parseLetterIncomingRequest),
    proposals: parseItems(raw.proposals, parseLetterFriendProposal),
    sent: parseItems(raw.sent, parseLetterSentRequest),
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
      const date = nonEmptyStr(data.key_changed_on);
      return date ? { error: 'confirm', key_changed_on: date } : { error: 'unknown' };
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

async function getParsed<T>(path: string, parse: (raw: unknown) => T | null, signal?: AbortSignal): Promise<T> {
  const { status, body } = await fetchLettersJson(path, signal ? { signal } : undefined, makeError, parseFriendsRefusal);
  const parsed = parse(body);
  if (!parsed) throw makeError(status, { error: 'later' }, `Invalid response from ${path}`);
  return parsed;
}

async function postParsed<T>(
  path: string,
  payload: Record<string, unknown>,
  parse: (raw: unknown) => T | null,
): Promise<T> {
  const { status, body } = await postLettersJson(path, payload, makeError, parseFriendsRefusal);
  const parsed = parse(body);
  if (!parsed) throw makeError(status, { error: 'unknown' }, `Invalid response from ${path}`);
  return parsed;
}

export function createFriendsClient() {
  return {
    getCount: (signal?: AbortSignal) => getParsed('/api/mail/friends/count', parseFriendsCountSnapshot, signal),
    getFriends: (signal?: AbortSignal) => getParsed('/api/mail/friends', parseFriendsSnapshot, signal),
    addFriend: ({ address, note, confirmed }: { address: string; note?: string; confirmed?: boolean }) =>
      postParsed(
        '/api/mail/friends/add',
        { address, ...(note ? { note } : {}), ...(confirmed ? { confirmed: true } : {}) },
        parseLetterSentRequest,
      ),
    answerRequest: ({ id, answer }: { id: string; answer: FriendRequestAnswer }) =>
      postParsed('/api/mail/friends/answer', { id, answer }, parseFriendsAnswerOutcome),
    answerProposal: ({ id, answer, confirmed }: { id: string; answer: FriendProposalAnswer; confirmed?: boolean }) =>
      postParsed(
        '/api/mail/friends/answer',
        { id, answer, ...(confirmed ? { confirmed: true } : {}) },
        parseFriendsAnswerOutcome,
      ),
    withdrawSent: async (id: string) => {
      await postParsed('/api/mail/friends/withdraw', { id }, (raw) => (isRecord(raw) ? true : null));
    },
    againSent: ({ id, confirmed }: { id: string; confirmed?: boolean }) =>
      postParsed('/api/mail/friends/again', { id, ...(confirmed ? { confirmed: true } : {}) }, parseLetterSentRequest),
    removeFriend: async (id: string) => {
      await postParsed('/api/mail/friends/remove', { id }, (raw) => (isRecord(raw) ? true : null));
    },
  };
}

export const defaultFriendsClient = createFriendsClient();
