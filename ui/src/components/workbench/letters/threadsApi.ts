// 「邮件」 by threads (`GET /api/mail/threads`): one row is one matter, and an open one brings its letters whole. Code-only: zero copy.
import {
  FILES_END_KEYS,
  SEND_STATE_KEYS,
  type FilesEnd,
  type FilesUp,
  type MailBox,
  type MailLetter,
  type MailParty,
  type MailThread,
  type MailThreadRow,
  type SendState,
} from '../contacts/threads/threadsModel';
import { exchangedLetterState, FriendsApiError, parseFriendsRefusal } from './friendsApi';
import {
  fetchLettersJson,
  isRecord,
  nonEmptyStr,
  nullableStr,
  parseFace,
  parseItems,
  parseLetterAttachments,
  parseUnavailableReason,
  postLettersJson,
  strOrEmpty,
  wholeNonNegInt,
  type LettersUnavailableReason,
} from './lettersWire';
import { parseQuietReason } from './quietMailApi';

export interface ThreadsQuery {
  tab: MailBox;
  /** A card: only threads with that friend, person or blocked sender. */
  card: string | null;
  /** With a card of 「我的实例」: that partner of it alone. */
  name?: string | null;
  bot: string | null;
  /** A letter in one of the two boxes: only what its writer wrote there. */
  like: string | null;
  q?: string;
}

export interface ThreadsPage {
  available: boolean;
  reason?: LettersUnavailableReason;
  threads: MailThreadRow[];
  more: boolean;
  /** Whether this Avibe takes strangers' letters. */
  strangers: boolean;
  of: string | null;
}

export type OpenThread = { available: true; thread: MailThread } | { available: false; reason?: LettersUnavailableReason };

const BOXES: ReadonlySet<unknown> = new Set<MailBox>(['all', 'strangers', 'junk']);
const KINDS: ReadonlySet<unknown> = new Set<MailParty['kind']>(['friend', 'person', 'stranger', 'address']);

const ASKS_WHY = ['stranger', 'automatic', 'one_automatic', 'complained'] as const;

/** A state of a version this one does not know is said to be unknown, never as gone out. */
const sendState = (raw: unknown): SendState => (typeof raw === 'string' && Object.hasOwn(SEND_STATE_KEYS, raw) ? (raw as SendState) : 'uncertain');

/** How far the files of a letter of ours are. Only one reason to rest is told by its name: every other one passes by itself. */
function filesUp(raw: unknown): FilesUp | null {
  if (!isRecord(raw)) return null;
  const { why } = raw, ended = raw.ended === true;
  const end = typeof why === 'string' && Object.hasOwn(FILES_END_KEYS, why) ? (why as FilesEnd) : null;
  return {
    gone: wholeNonNegInt(raw.gone) ?? 0, size: wholeNonNegInt(raw.size) ?? 0, why: ended ? end : !why ? null : why === 'no_such_file' ? why : 'passes',
    name: nonEmptyStr(raw.name), until: nonEmptyStr(raw.until), ...(ended ? { ended } : {}),
  };
}

/** How far a letter of ours is: to an ordinary address in words of its own, to an Avibe as on its card. */
function sent(raw: Record<string, unknown>): Pick<MailLetter, 'state' | 'delivery' | 'up'> {
  if (raw.mine !== true) return {};
  const told = raw.delivery;
  return isRecord(told) ? { delivery: exchangedLetterState(told.state, told.reason, told.uncertain === true), up: filesUp(raw.up) } : { state: sendState(raw.state) };
}

function parseParty(raw: unknown): MailParty | null {
  if (!isRecord(raw) || !KINDS.has(raw.kind)) return null;
  const address = nonEmptyStr(raw.address);
  return !address ? null : {
    kind: raw.kind as MailParty['kind'], id: nonEmptyStr(raw.id), name: nullableStr(raw.name), address, ...parseFace(raw.avatar),
    proven: raw.proven === true, known: nullableStr(raw.known), ...(raw.own === true ? { own: true } : {}), ...(raw.nobody === true ? { nobody: true as const } : {}),
  };
}

export function parseThreadRow(raw: unknown): MailThreadRow | null {
  if (!isRecord(raw) || !BOXES.has(raw.box) || !isRecord(raw.partner) || !isRecord(raw.newest) || !Array.isArray(raw.people)) return null;
  const id = nonEmptyStr(raw.id), newest = nonEmptyStr(raw.newest.id), address = nonEmptyStr(raw.partner.address);
  const bot = nonEmptyStr(raw.partner.bot);
  const people = parseItems(raw.people, parseParty);
  const box = raw.box as MailBox;
  const reason = box === 'all' ? null : parseQuietReason(raw.reason);
  // As everywhere: a reason this version does not know is drawn as nothing, never as a harmless letter.
  if (!id || !newest || !address || !people.length || (box !== 'all' && !reason)) return null;
  return {
    id, subject: strOrEmpty(raw.subject), partner: { bot: bot ?? '', name: nonEmptyStr(raw.partner.name) ?? bot ?? address, address },
    box, reason, unread: raw.unread === true, deleteOn: nullableStr(raw.deleteOn), people, count: wholeNonNegInt(raw.count) ?? 1, files: raw.files === true,
    newest: { id: newest, at: strOrEmpty(raw.newest.at), mine: raw.newest.mine === true, text: strOrEmpty(raw.newest.text), ...sent(raw.newest) },
    asks: nonEmptyStr(raw.asks), ours: raw.ours === true, about: parseParty(raw.about),
  };
}

function parseLetter(raw: unknown): MailLetter | null {
  if (!isRecord(raw) || typeof raw.mine !== 'boolean') return null;
  const id = nonEmptyStr(raw.id), who = parseParty(raw.who);
  if (!id || !who) return null;
  const { cut, files, later, laterUntil, missing, moreMissing } = parseLetterAttachments(raw);
  const why = ASKS_WHY.find((word) => word === raw.asksWhy);
  const like = isRecord(raw.lookalike) ? nonEmptyStr(raw.lookalike.address) : null;
  return {
    ...(Array.isArray(raw.froms) ? { froms: raw.froms.filter((from): from is string => typeof from === 'string') } : {}),
    ...(why ? { asksWhy: why, first: raw.first === true, digest: nullableStr(raw.digest) } : {}),
    ...(isRecord(raw.lookalike) && like ? { lookalike: { address: like, name: nonEmptyStr(raw.lookalike.name) ?? like } } : {}),
    ...(raw.mine ? { from: nonEmptyStr(raw.from), fromName: nonEmptyStr(raw.fromName), subject: nonEmptyStr(raw.subject), otherSubject: raw.otherSubject === true } : {}),
    id, who, at: strOrEmpty(raw.at), mine: raw.mine, text: strOrEmpty(raw.text),
    ...(typeof raw.preview === 'string' ? { preview: raw.preview } : {}),
    ...(typeof raw.html === 'string' ? { html: raw.html } : {}),
    files, later, laterUntil, left: missing, moreLeft: moreMissing, cut,
    replyTo: nullableStr(raw.replyTo), ...sent(raw),
  };
}

export function parseThread(raw: unknown): MailThread | null {
  const row = parseThreadRow(raw);
  if (!row || !isRecord(raw)) return null;
  const letters = parseItems(raw.letters, parseLetter);
  if (!letters.length) return null;
  const { id, subject, partner, unread, box, reason, deleteOn, ours, about } = row;
  return {
    id, subject, partner, unread, box, reason, deleteOn, ours, about, letters, earlier: nonEmptyStr(raw.earlier), last: nonEmptyStr(raw.last), blockable: raw.blockable === true, addable: raw.addable !== false,
  };
}

const makeError = (status: number, refusal: ReturnType<typeof parseFriendsRefusal>, message?: string, noServerAnswer = false) =>
  new FriendsApiError(status, refusal, message, noServerAnswer);

async function read(path: string, signal?: AbortSignal): Promise<Record<string, unknown>> {
  const { status, body } = await fetchLettersJson(path, signal ? { signal } : undefined, makeError, parseFriendsRefusal);
  if (!isRecord(body)) throw makeError(status, { error: 'later' }, `Invalid response from ${path}`, true);
  return body;
}

const unavailable = (body: Record<string, unknown>) => {
  const reason = parseUnavailableReason(body.reason);
  return { available: false as const, ...(reason !== undefined ? { reason } : {}) };
};

/** The first `pages` pages in one answer: a letter that comes meanwhile puts no thread between two of them. */
export async function getThreads({ tab, card, name, bot, like, q = '' }: ThreadsQuery, pages: number, signal?: AbortSignal): Promise<ThreadsPage> {
  const query = new URLSearchParams({ box: tab, ...(card ? { card } : {}), ...(card && name ? { name } : {}), ...(bot ? { bot } : {}), ...(like ? { like } : {}), ...(q.trim() ? { q: q.trim() } : {}), ...(pages > 1 ? { pages: String(pages) } : {}) });
  const body = await read(`/api/mail/threads?${query}`, signal);
  if (body.available === false) return { ...unavailable(body), threads: [], more: false, strangers: false, of: null };
  if (!Array.isArray(body.threads)) throw makeError(200, { error: 'later' }, 'Invalid response from /api/mail/threads', true);
  return { available: true, threads: parseItems(body.threads, parseThreadRow), more: body.more === true, strangers: isRecord(body.tabs) && body.tabs.strangers === true, of: nonEmptyStr(body.of) };
}

/** By any of its letters. `before`: the letters that stand above this one. `alone`: this letter and the one it answers, however many came since. */
export async function getThread(id: string, before: string | null, signal?: AbortSignal, alone = false): Promise<OpenThread> {
  const body = await read(`/api/mail/threads/thread?${new URLSearchParams({ id, ...(before ? { before } : {}), ...(alone ? { alone: '1' } : {}) })}`, signal);
  if (body.available === false) return unavailable(body);
  const thread = parseThread(body);
  if (!thread) throw makeError(200, { error: 'later' }, 'Invalid response from /api/mail/threads/thread', true);
  return { available: true, thread };
}

/** He has read it up to this letter. */
export async function seenThread(letterId: string): Promise<void> {
  await postLettersJson('/api/mail/threads/seen', { id: letterId }, makeError, parseFriendsRefusal);
}

/** His answer to a letter of ours that waits, for exactly the words he saw (`digest`). `changed`: they are not these any more. */
/** `from`: another address of the partner than the one that stands on the letter. */
export async function decideLetter(id: string, answer: 'send' | 'decline', digest: string, from?: string): Promise<void> {
  await postLettersJson('/api/mail/sending/decide', { id, answer, digest, ...(from ? { from } : {}) }, makeError, parseFriendsRefusal);
}
