// Friends-of-letters API client, wire types, and strict response parsing
// matching `pages-api.md` ("Friends") to the letter.
// Code-only layer: zero user-facing sentences — every failure returns a closed refusal code.
import { apiFetch } from '@/lib/apiFetch';

import {
  isRecord,
  parseUnavailableReason,
  readJsonOrNull,
  type LettersUnavailableReason,
} from './lettersRefresh';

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
  /** Always null in slice A; string when supplied later. */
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
  /** Self-claimed display name from the sender (unverified), or null. */
  name: string | null;
  /** Partner handle on this Avibe that the sender asked for, or null. */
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

export type FriendsRefusal =
  | { error: 'invalid_address' }
  | { error: 'unknown_avibe' }
  | { error: 'self' }
  | { error: 'already_friend' }
  | { error: 'already_asked' }
  | { error: 'limit'; retry_after: number }
  | { error: 'no_own_mailbox' }
  | { error: 'confirm'; key_changed_on: string }
  | { error: 'changed' }
  | { error: 'not_paired' }
  | { error: 'not_offered' }
  | { error: 'pair_again' }
  | { error: 'later' }
  | { error: 'forbidden' }
  | { error: 'unknown' };

export class FriendsApiError extends Error {
  readonly status: number;
  readonly refusal: FriendsRefusal;

  constructor(status: number, refusal: FriendsRefusal, message?: string) {
    super(message ?? `Friends request refused: ${refusal.error} (${status})`);
    this.name = 'FriendsApiError';
    this.status = status;
    this.refusal = refusal;
  }
}

export interface FriendsClient {
  getCount: (signal?: AbortSignal) => Promise<FriendsCountSnapshot>;
  getFriends: (signal?: AbortSignal) => Promise<FriendsSnapshot>;
  addFriend: (input: {
    address: string;
    note?: string;
    confirmed?: boolean;
  }) => Promise<LetterSentRequest>;
  answerRequest: (input: {
    id: string;
    answer: FriendRequestAnswer;
  }) => Promise<FriendsAnswerOutcome>;
  answerProposal: (input: {
    id: string;
    answer: FriendProposalAnswer;
    confirmed?: boolean;
  }) => Promise<FriendsAnswerOutcome>;
  withdrawSent: (id: string) => Promise<void>;
  againSent: (input: { id: string; confirmed?: boolean }) => Promise<LetterSentRequest>;
  removeFriend: (id: string) => Promise<void>;
}

function nonEmptyString(value: unknown): string | null {
  if (typeof value !== 'string') return null;
  const trimmed = value.trim();
  return trimmed.length > 0 ? trimmed : null;
}

function nullableString(value: unknown): string | null {
  if (typeof value !== 'string') return null;
  return value.length > 0 ? value : null;
}

function wholeNonNegativeInt(value: unknown): number | null {
  if (typeof value !== 'number' || !Number.isInteger(value) || value < 0) return null;
  return value;
}

function parseRetryAfterSeconds(value: unknown): number {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) return 0;
  return Math.ceil(value);
}

function parseActor(raw: unknown): FriendActor | null {
  if (!isRecord(raw)) return null;
  if (raw.kind !== 'owner' && raw.kind !== 'bot') return null;
  const bot = nullableString(raw.bot);
  return { kind: raw.kind, bot };
}

function parseFriendState(value: unknown): FriendState | null {
  if (value === 'friend' || value === 'stopped' || value === 'paused') return value;
  return null;
}

function parseSentState(value: unknown): SentFriendRequestState | null {
  if (value === 'waiting' || value === 'no_answer' || value === 'held_back') return value;
  return null;
}

function parseKeyChanged(raw: unknown): FriendKeyChanged | null {
  if (raw === null || raw === undefined) return null;
  if (!isRecord(raw)) return null;
  const on = nonEmptyString(raw.on);
  if (!on) return null;
  return {
    on,
    ask_at: nullableString(raw.ask_at),
  };
}

function parseWarning(raw: unknown): IncomingRequestWarning | null {
  if (raw === null || raw === undefined) return null;
  if (!isRecord(raw)) return null;
  // Unknown warning kinds are ignored cleanly (drawn as nothing).
  if (raw.kind !== 'other_avibe') return null;
  const friend = nonEmptyString(raw.friend);
  if (!friend) return null;
  return { kind: 'other_avibe', friend };
}

/** Parses one `friends[]` entry; returns `null` if required fields are missing or `state` is unknown. */
export function parseLetterFriend(raw: unknown): LetterFriend | null {
  if (!isRecord(raw)) return null;
  const id = nonEmptyString(raw.id);
  const avibe = nonEmptyString(raw.avibe);
  const address = nonEmptyString(raw.address);
  const state = parseFriendState(raw.state);
  const addedBy = parseActor(raw.added_by);
  if (!id || !avibe || !address || !state || !addedBy) return null;
  return {
    id,
    avibe,
    address,
    name: nullableString(raw.name),
    since: typeof raw.since === 'string' ? raw.since : '',
    added_by: addedBy,
    state,
    key_changed: parseKeyChanged(raw.key_changed),
    same_owner_claim: raw.same_owner_claim === true,
  };
}

/** Parses one `requests[]` entry; returns `null` if required fields are missing. */
export function parseLetterIncomingRequest(raw: unknown): LetterIncomingRequest | null {
  if (!isRecord(raw)) return null;
  const id = nonEmptyString(raw.id);
  const avibe = nonEmptyString(raw.avibe);
  const address = nonEmptyString(raw.address);
  if (!id || !avibe || !address) return null;
  return {
    id,
    avibe,
    address,
    name: nullableString(raw.name),
    wants: nullableString(raw.wants),
    note: typeof raw.note === 'string' ? raw.note : '',
    at: typeof raw.at === 'string' ? raw.at : '',
    same_owner_claim: raw.same_owner_claim === true,
    warning: parseWarning(raw.warning),
    key_changed_on: nullableString(raw.key_changed_on),
  };
}

/** Parses one `proposals[]` entry; returns `null` if required fields are missing. */
export function parseLetterFriendProposal(raw: unknown): LetterFriendProposal | null {
  if (!isRecord(raw)) return null;
  const id = nonEmptyString(raw.id);
  const bot = nonEmptyString(raw.bot);
  const address = nonEmptyString(raw.address);
  if (!id || !bot || !address) return null;
  return {
    id,
    bot,
    address,
    reason: typeof raw.reason === 'string' ? raw.reason : '',
    at: typeof raw.at === 'string' ? raw.at : '',
    session: nullableString(raw.session),
  };
}

/** Parses one `sent[]` entry; returns `null` if required fields are missing or `state` is unknown. */
export function parseLetterSentRequest(raw: unknown): LetterSentRequest | null {
  if (!isRecord(raw)) return null;
  const id = nonEmptyString(raw.id);
  const avibe = nonEmptyString(raw.avibe);
  const address = nonEmptyString(raw.address);
  const by = parseActor(raw.by);
  const state = parseSentState(raw.state);
  if (!id || !avibe || !address || !by || !state) return null;
  return {
    id,
    avibe,
    address,
    note: typeof raw.note === 'string' ? raw.note : '',
    at: typeof raw.at === 'string' ? raw.at : '',
    by,
    state,
  };
}

/**
 * Parses `GET /api/mail/friends`. Returns `null` for malformed/broken 200 bodies so callers
 * treat them as failed reads rather than emptying loaded state.
 */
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

  // A valid available snapshot must carry `cannot_check` and all four arrays.
  if (
    typeof raw.cannot_check !== 'boolean'
    || !Array.isArray(raw.friends)
    || !Array.isArray(raw.requests)
    || !Array.isArray(raw.proposals)
    || !Array.isArray(raw.sent)
  ) {
    return null;
  }

  const friends: LetterFriend[] = [];
  for (const item of raw.friends) {
    const parsed = parseLetterFriend(item);
    if (parsed) friends.push(parsed);
  }
  const requests: LetterIncomingRequest[] = [];
  for (const item of raw.requests) {
    const parsed = parseLetterIncomingRequest(item);
    if (parsed) requests.push(parsed);
  }
  const proposals: LetterFriendProposal[] = [];
  for (const item of raw.proposals) {
    const parsed = parseLetterFriendProposal(item);
    if (parsed) proposals.push(parsed);
  }
  const sent: LetterSentRequest[] = [];
  for (const item of raw.sent) {
    const parsed = parseLetterSentRequest(item);
    if (parsed) sent.push(parsed);
  }

  return {
    available: true,
    cannot_check: raw.cannot_check === true,
    friends,
    requests,
    proposals,
    sent,
  };
}

/**
 * Parses `GET /api/mail/friends/count`. Returns `null` for malformed/broken 200 bodies.
 */
export function parseFriendsCountSnapshot(raw: unknown): FriendsCountSnapshot | null {
  if (!isRecord(raw)) return null;
  if (raw.available === false) {
    const reason = parseUnavailableReason(raw.reason);
    return {
      available: false,
      ...(reason !== undefined ? { reason } : {}),
      waiting: 0,
    };
  }
  const waiting = wholeNonNegativeInt(raw.waiting);
  if (waiting === null) return null;
  return {
    available: true,
    waiting,
  };
}

export function parseFriendsRefusal(status: number, body: unknown): FriendsRefusal {
  if (status === 403) return { error: 'forbidden' };
  if (!isRecord(body) || typeof body.error !== 'string') {
    return status === 503 ? { error: 'later' } : { error: 'unknown' };
  }

  switch (body.error) {
    case 'invalid_address':
      return { error: 'invalid_address' };
    case 'unknown_avibe':
      return { error: 'unknown_avibe' };
    case 'self':
      return { error: 'self' };
    case 'already_friend':
      return { error: 'already_friend' };
    case 'already_asked':
      return { error: 'already_asked' };
    case 'limit': {
      return { error: 'limit', retry_after: parseRetryAfterSeconds(body.retry_after) };
    }
    case 'no_own_mailbox':
      return { error: 'no_own_mailbox' };
    case 'confirm':
      return {
        error: 'confirm',
        key_changed_on: typeof body.key_changed_on === 'string' ? body.key_changed_on : '',
      };
    case 'changed':
      return { error: 'changed' };
    case 'not_paired':
      return { error: 'not_paired' };
    case 'not_offered':
      return { error: 'not_offered' };
    case 'pair_again':
      return { error: 'pair_again' };
    case 'later':
      return { error: 'later' };
    default:
      return { error: 'unknown' };
  }
}

export function parseFriendsAnswerOutcome(raw: unknown): FriendsAnswerOutcome | null {
  if (!isRecord(raw)) return null;
  // Empty `{}` (or an object carrying only ignored unknown fields) has no `id`.
  if (raw.id === undefined) {
    return { kind: 'empty' };
  }
  const friend = parseLetterFriend(raw);
  if (friend) return { kind: 'friend', entry: friend };
  const sent = parseLetterSentRequest(raw);
  if (sent) return { kind: 'sent', entry: sent };
  // Entry with an unrecognized future state is kept out (drawn as nothing).
  if (
    nonEmptyString(raw.id) !== null
    && typeof raw.state === 'string'
    && parseFriendState(raw.state) === null
    && parseSentState(raw.state) === null
  ) {
    return { kind: 'empty' };
  }
  return null;
}

async function postFriendsRaw(
  path: string,
  payload: Record<string, unknown>,
): Promise<{ status: number; body: unknown }> {
  const res = await apiFetch(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  const body = await readJsonOrNull(res);
  if (!res.ok) {
    throw new FriendsApiError(res.status, parseFriendsRefusal(res.status, body));
  }
  return { status: res.status, body };
}

export function createFriendsClient(): FriendsClient {
  return {
    getCount: async (signal?: AbortSignal): Promise<FriendsCountSnapshot> => {
      const res = await apiFetch('/api/mail/friends/count', signal ? { signal } : undefined);
      const body = await readJsonOrNull(res);
      if (!res.ok) {
        throw new FriendsApiError(res.status, parseFriendsRefusal(res.status, body));
      }
      const parsed = parseFriendsCountSnapshot(body);
      if (!parsed) {
        throw new FriendsApiError(
          res.status,
          { error: 'later' },
          'Invalid response from /api/mail/friends/count',
        );
      }
      return parsed;
    },

    getFriends: async (signal?: AbortSignal): Promise<FriendsSnapshot> => {
      const res = await apiFetch('/api/mail/friends', signal ? { signal } : undefined);
      const body = await readJsonOrNull(res);
      if (!res.ok) {
        throw new FriendsApiError(res.status, parseFriendsRefusal(res.status, body));
      }
      const parsed = parseFriendsSnapshot(body);
      if (!parsed) {
        throw new FriendsApiError(
          res.status,
          { error: 'later' },
          'Invalid response from /api/mail/friends',
        );
      }
      return parsed;
    },

    addFriend: async ({ address, note, confirmed }) => {
      const payload: Record<string, unknown> = { address };
      if (note !== undefined && note.length > 0) payload.note = note;
      if (confirmed === true) payload.confirmed = true;
      const { status, body } = await postFriendsRaw('/api/mail/friends/add', payload);
      const parsed = parseLetterSentRequest(body);
      if (!parsed) {
        throw new FriendsApiError(status, { error: 'unknown' }, 'Invalid response from /api/mail/friends/add');
      }
      return parsed;
    },

    answerRequest: async ({ id, answer }) => {
      const { status, body } = await postFriendsRaw('/api/mail/friends/answer', { id, answer });
      const parsed = parseFriendsAnswerOutcome(body);
      if (!parsed) {
        throw new FriendsApiError(status, { error: 'unknown' }, 'Invalid response from /api/mail/friends/answer');
      }
      return parsed;
    },

    answerProposal: async ({ id, answer, confirmed }) => {
      const payload: Record<string, unknown> = { id, answer };
      if (confirmed === true) payload.confirmed = true;
      const { status, body } = await postFriendsRaw('/api/mail/friends/answer', payload);
      const parsed = parseFriendsAnswerOutcome(body);
      if (!parsed) {
        throw new FriendsApiError(status, { error: 'unknown' }, 'Invalid response from /api/mail/friends/answer');
      }
      return parsed;
    },

    withdrawSent: async (id: string) => {
      const { status, body } = await postFriendsRaw('/api/mail/friends/withdraw', { id });
      if (!isRecord(body)) {
        throw new FriendsApiError(status, { error: 'unknown' }, 'Invalid response from /api/mail/friends/withdraw');
      }
    },

    againSent: async ({ id, confirmed }) => {
      const payload: Record<string, unknown> = { id };
      if (confirmed === true) payload.confirmed = true;
      const { status, body } = await postFriendsRaw('/api/mail/friends/again', payload);
      const parsed = parseLetterSentRequest(body);
      if (!parsed) {
        throw new FriendsApiError(status, { error: 'unknown' }, 'Invalid response from /api/mail/friends/again');
      }
      return parsed;
    },

    removeFriend: async (id: string) => {
      const { status, body } = await postFriendsRaw('/api/mail/friends/remove', { id });
      if (!isRecord(body)) {
        throw new FriendsApiError(status, { error: 'unknown' }, 'Invalid response from /api/mail/friends/remove');
      }
    },
  };
}

export const defaultFriendsClient = createFriendsClient();
