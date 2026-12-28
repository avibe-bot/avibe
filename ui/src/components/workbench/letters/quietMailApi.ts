// The owner's two boxes: 「垃圾箱」 (letters that told nobody) and 「陌生人的来信」. API client, wire types, and strict response parsing matching
// `pages-api.md` ("Block a friend, and the letters nobody is told about") and `core/mail_quiet.py`.
// Code-only: zero user-facing copy.
import {
  COMMON_REFUSAL_CODES,
  fetchLettersJson,
  isRecord,
  LettersApiError,
  nonEmptyStr,
  nullableStr,
  parseItems,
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

export type QuietBoxKind = 'quiet' | 'strangers';

/**
 * Junk: `blocked`, `no_name`; of ordinary mail also `virus` and `spam` (judged on arrival), `advertising` and `scam` (a model).
 * Strangers: `avibe` (no friend), `new_key` (a partner wrote there, under another key); of ordinary mail `outside` (nobody he
 * knows), `outside_posing` and `outside_unchecked` (a known address, not proven or not checked), `outside_waits` (known, but
 * its domain offers no proof and has woken the partner often enough today).
 */
const QUIET_REASONS = {
  quiet: ['blocked', 'no_name', 'virus', 'spam', 'advertising', 'scam'],
  strangers: ['avibe', 'new_key', 'outside', 'outside_posing', 'outside_unchecked', 'outside_waits'],
} as const;
export type QuietSenderReason = (typeof QUIET_REASONS)[QuietBoxKind][number];

/** Of ordinary mail: whether it is proven that its domain sent it, and whether he knows the address. */
export interface OutsideFacts {
  proven: boolean;
  known: boolean;
}

export interface QuietPartnerRef {
  /** Empty for a name nobody here has; `name` is then the address as it was written. */
  bot: string;
  name: string;
}

export interface QuietSender {
  /** For `blocked` the entry id (also passed to `/api/mail/friends/unblock`), else the newest letter's. */
  id: string;
  avibe: string;
  address: string;
  name: string | null;
  to: QuietPartnerRef[];
  letters: number;
  last: string;
  reason: QuietSenderReason;
  newest: string;
  outside?: OutsideFacts;
}

export interface QuietSnapshot {
  available: boolean;
  reason?: LettersUnavailableReason;
  count: number;
  senders: QuietSender[];
}

export interface QuietLetter {
  id: string;
  address: string;
  name: string | null;
  to: QuietPartnerRef;
  at: string;
  reason: QuietSenderReason;
  /** True when the writer is a friend here. */
  friend: boolean;
  verified: boolean;
  first: boolean;
  subject: string;
  text: string;
  more: number;
  /** Next older kept letter from the same sender (by `(date, id)`), or `null` at the last one. */
  older: string | null;
  /** Exact UTC ISO deletion timestamp (`due_at`), when provided by the server. */
  gone_at: string | null;
  gone_on: string;
  /** `blockable` false: a block would also block somebody he knows, whose address this is but for its tag. */
  outside?: OutsideFacts & LetterAttachments & { blockable?: boolean };
}

const QUIET_SIMPLE_REFUSAL_CODES = [
  ...COMMON_REFUSAL_CODES,
  'no_partner',
  'invalid_request',
] as const;

type QuietSimpleRefusalCode = (typeof QUIET_SIMPLE_REFUSAL_CODES)[number] | CommonLettersRefusalCode;
const QUIET_SIMPLE_SET: ReadonlySet<string> = new Set(QUIET_SIMPLE_REFUSAL_CODES);

export type QuietRefusal = SimpleRefusal<QuietSimpleRefusalCode | 'forbidden' | 'unknown'>;

export class QuietMailApiError extends LettersApiError<QuietRefusal> {
  constructor(status: number, refusal: QuietRefusal, message?: string, noServerAnswer = false) {
    super(
      status,
      refusal,
      message ?? `Quiet mail request refused: ${refusal.error} (${status})`,
      'QuietMailApiError',
      noServerAnswer,
    );
  }
}

export type QuietMailClient = ReturnType<typeof createQuietMailClient>;

const makeError = (status: number, refusal: QuietRefusal, message?: string, noServerAnswer = false) =>
  new QuietMailApiError(status, refusal, message, noServerAnswer);

export function parseQuietPartnerRef(raw: unknown): QuietPartnerRef | null {
  if (typeof raw === 'string') {
    const trimmed = raw.trim();
    return trimmed ? { bot: trimmed, name: trimmed } : null;
  }
  if (!isRecord(raw)) return null;
  const bot = nonEmptyStr(raw.bot);
  const name = nonEmptyStr(raw.name);
  if ((raw.bot === null || raw.bot === '') && name) return { bot: '', name };
  return bot ? { bot, name: name ?? bot } : null;
}

export function parseQuietReason(raw: unknown): QuietSenderReason | null {
  return [...QUIET_REASONS.quiet, ...QUIET_REASONS.strangers].find((reason) => reason === raw) ?? null;
}

function parseOutside(raw: unknown): OutsideFacts | null {
  return isRecord(raw) ? { proven: raw.proof === 'domain', known: raw.known === true } : null;
}

export function parseQuietSender(raw: unknown): QuietSender | null {
  if (!isRecord(raw)) return null;
  const id = nonEmptyStr(raw.id);
  const avibe = nonEmptyStr(raw.avibe);
  const address = nonEmptyStr(raw.address);
  const newest = nonEmptyStr(raw.newest);
  const letters = wholeNonNegInt(raw.letters);
  const reason = parseQuietReason(raw.reason);
  // Unknown reason is drawn as nothing (`pages-api.md` top rule).
  if (!id || !avibe || !address || !newest || letters === null || letters <= 0 || !reason) {
    return null;
  }
  const to = parseItems(raw.to, parseQuietPartnerRef);
  if (to.length === 0) return null;
  const outside = parseOutside(raw.outside);
  return {
    ...(outside ? { outside } : {}),
    id,
    avibe,
    address,
    name: nullableStr(raw.name),
    to,
    letters,
    last: strOrEmpty(raw.last),
    reason,
    newest,
  };
}

export function parseQuietSnapshot(raw: unknown): QuietSnapshot | null {
  if (!isRecord(raw)) return null;
  if (raw.available === false) {
    const reason = parseUnavailableReason(raw.reason);
    return {
      available: false,
      ...(reason !== undefined ? { reason } : {}),
      count: 0,
      senders: [],
    };
  }
  const count = wholeNonNegInt(raw.count);
  if (count === null || !Array.isArray(raw.senders)) return null;
  return {
    available: true,
    count,
    senders: parseItems(raw.senders, parseQuietSender),
  };
}

export function parseQuietLetter(raw: unknown): QuietLetter | null {
  if (!isRecord(raw)) return null;
  if (raw.available === false) return null;
  const id = nonEmptyStr(raw.id);
  const address = nonEmptyStr(raw.address);
  const to = parseQuietPartnerRef(raw.to);
  const more = wholeNonNegInt(raw.more);
  const goneOn = nonEmptyStr(raw.gone_on);
  const reason = parseQuietReason(raw.reason);
  if (!id || !address || !to || more === null || !goneOn || !reason) return null;
  const outside = parseOutside(raw.outside);
  return {
    ...(outside ? { outside: { ...outside, ...parseLetterAttachments(raw), blockable: raw.blockable !== false } } : {}),
    id,
    address,
    name: nullableStr(raw.name),
    to,
    at: strOrEmpty(raw.at),
    reason,
    friend: raw.friend === true,
    verified: raw.verified === true,
    first: raw.first === true,
    subject: strOrEmpty(raw.subject),
    text: strOrEmpty(raw.text),
    more,
    older: nullableStr(raw.older),
    gone_at: nullableStr(raw.gone_at),
    gone_on: goneOn,
  };
}

export function parseQuietRefusal(status: number, body: unknown): QuietRefusal {
  return parseLettersRefusal<QuietRefusal>(status, body, QUIET_SIMPLE_SET);
}

async function getParsed<T>(path: string, parse: (raw: unknown) => T | null, signal?: AbortSignal): Promise<T> {
  const { status, body } = await fetchLettersJson(path, signal ? { signal } : undefined, makeError, parseQuietRefusal);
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
  const { status, body } = await postLettersJson(path, payload, makeError, parseQuietRefusal, signal);
  const parsed = parse(body);
  if (!parsed) throw makeError(status, { error: 'unknown' }, `Invalid response from ${path}`, true);
  return parsed;
}

export function createQuietMailClient() {
  return {
    getQuiet: (signal?: AbortSignal) => getParsed('/api/mail/quiet', parseQuietSnapshot, signal),
    getStrangers: (signal?: AbortSignal) => getParsed('/api/mail/strangers', parseQuietSnapshot, signal),
    getLetter: (id: string, signal?: AbortSignal, box: QuietBoxKind = 'quiet') =>
      getParsed(
        `/api/mail/${box === 'quiet' ? 'quiet/letter' : 'strangers/stranger'}?id=${encodeURIComponent(id)}`,
        parseQuietLetter,
        signal,
      ),
    /** `all`: every letter of the same sender that lies there for the same reason. */
    handOver: async (id: string, all = false) => {
      await postParsed('/api/mail/quiet/hand_over', { id, ...(all ? { all } : {}) }, (raw) => (isRecord(raw) ? true : null));
    },
  };
}

export const defaultQuietMailClient = createQuietMailClient();
