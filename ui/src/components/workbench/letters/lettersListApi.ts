// 「邮件」, the one list of letters (`GET /api/mail/letters`): received and sent, newest first, in pages.
// Code-only: zero copy. The row itself is `LetterRow` of the view that draws it.
import type { LetterRow, LettersTab } from '../contacts/LettersListView';
import { exchangedLetterState, FriendsApiError, parseFriendsRefusal } from './friendsApi';
import {
  fetchLettersJson,
  isRecord,
  nonEmptyStr,
  nullableStr,
  parseItems,
  parseUnavailableReason,
  strOrEmpty,
  wholeNonNegInt,
  type LettersUnavailableReason,
} from './lettersWire';
import { parseQuietReason } from './quietMailApi';

/** Where a letter opens: with a friend or a person he knows, or in one of the two boxes. */
export type LetterBox = 'letters' | 'strangers' | 'junk';
export type ListedLetter = LetterRow & { box: LetterBox };

export interface LettersQuery {
  tab: LettersTab;
  /** A card: only letters with that friend, person or blocked sender. */
  card: string | null;
  /** With a card of 「我的实例」: that partner of it alone. */
  name?: string | null;
  bot: string | null;
  /** A letter in one of the two boxes: only what its writer wrote there. */
  like: string | null;
  /** Words to look for in titles, texts, names and addresses. */
  q?: string;
}

export interface LettersPage {
  available: boolean;
  reason?: LettersUnavailableReason;
  letters: ListedLetter[];
  next: string | null;
  /** Narrowed by `like`: whose letters these are. */
  of?: string | null;
}

const BOXES: ReadonlySet<unknown> = new Set<LetterBox>(['letters', 'strangers', 'junk']);
const KINDS: ReadonlySet<unknown> = new Set<LetterRow['who']['kind']>(['friend', 'person', 'stranger', 'address']);

export function parseListedLetter(raw: unknown): ListedLetter | null {
  if (!isRecord(raw) || typeof raw.mine !== 'boolean' || !BOXES.has(raw.box) || !isRecord(raw.who) || !isRecord(raw.partner)) return null;
  const id = nonEmptyStr(raw.id);
  const address = nonEmptyStr(raw.who.address);
  const bot = nonEmptyStr(raw.partner.bot);
  const name = nonEmptyStr(raw.partner.name) ?? bot;
  if (!id || !address || !name || !KINDS.has(raw.who.kind)) return null;
  const box = raw.box as LetterBox;
  const reason = box === 'letters' ? null : parseQuietReason(raw.reason);
  // As in the two boxes: a reason this version does not know is drawn as nothing, never as a harmless letter.
  if (box !== 'letters' && !reason) return null;
  return {
    id,
    at: strOrEmpty(raw.at),
    mine: raw.mine,
    box,
    who: {
      kind: raw.who.kind as LetterRow['who']['kind'], id: nonEmptyStr(raw.who.id), name: nullableStr(raw.who.name), address,
      known: nullableStr(raw.who.known),
      ...(raw.who.own === true ? { own: true as const } : {}),
    },
    partner: { bot, name },
    title: strOrEmpty(raw.title),
    first: strOrEmpty(raw.first),
    files: wholeNonNegInt(raw.files) ?? 0,
    read: raw.read === true,
    state: raw.mine ? exchangedLetterState(raw.state, raw.reason, raw.uncertain === true) : null,
    reason,
  };
}

export function parseLettersPage(raw: unknown): LettersPage | null {
  if (!isRecord(raw)) return null;
  if (raw.available === false) {
    const reason = parseUnavailableReason(raw.reason);
    return { available: false, ...(reason !== undefined ? { reason } : {}), letters: [], next: null };
  }
  return Array.isArray(raw.letters)
    ? { available: true, letters: parseItems(raw.letters, parseListedLetter), next: nonEmptyStr(raw.next), of: nonEmptyStr(raw.of) }
    : null;
}

export async function getLetters({ tab, card, name, bot, like, q = '' }: LettersQuery, before: string | null, signal?: AbortSignal): Promise<LettersPage> {
  const query = new URLSearchParams({ box: tab, ...(card ? { card } : {}), ...(card && name ? { name } : {}), ...(bot ? { bot } : {}), ...(like ? { like } : {}), ...(q.trim() ? { q: q.trim() } : {}), ...(before ? { before } : {}) });
  const makeError = (status: number, refusal: ReturnType<typeof parseFriendsRefusal>, message?: string, noServerAnswer = false) =>
    new FriendsApiError(status, refusal, message, noServerAnswer);
  const { status, body } = await fetchLettersJson(`/api/mail/letters?${query}`, signal ? { signal } : undefined, makeError, parseFriendsRefusal);
  const page = parseLettersPage(body);
  if (!page) throw makeError(status, { error: 'later' }, 'Invalid response from /api/mail/letters', true);
  return page;
}
