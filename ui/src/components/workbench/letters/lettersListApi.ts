// One letter as a quote in a chat carries it (`core/mail_list.py quoted`). Code-only: zero copy.
import type { BotAvatar as BotAvatarSpec } from '@/lib/bots';

import { exchangedLetterState, type ExchangedLetterState } from './friendsApi';
import { isRecord, nonEmptyStr, nullableStr, strOrEmpty, wholeNonNegInt } from './lettersWire';
import { parseQuietReason, type QuietSenderReason } from './quietMailApi';

/** One letter in a list. `title`, `first`, and for a stranger or a bare address also `who.name`, are what the
 *  letter itself claims: the row shows them as the letter's words, never as ours. */
export type LetterRow = {
  id: string;
  /** When it was written; the list is newest first. */
  at: string;
  /** A partner here wrote it. */
  mine: boolean;
  who: {
    /** A friend's Avibe, an ordinary address in 通讯录, a strange Avibe, a strange ordinary address. */
    kind: 'friend' | 'person' | 'stranger' | 'address';
    /** Its card, for a friend and a person. */
    id: string | null;
    name: string | null;
    address: string;
    /** For a letter that uses the address of somebody he knows without proof: that one's name, to say whose. */
    known?: string | null;
    /** A partner on another Avibe of his. `name` is what it is called there. */
    own?: true;
  };
  partner: { bot: string | null; name: string; avatar?: BotAvatarSpec | null };
  /** Empty when the letter has none, as most letters between Avibes. */
  title: string;
  /** The first words of the text, one line. */
  first: string;
  files: number;
  /** The PARTNER has read it. Whether the reader of this page has is not known, and nothing here says so. */
  read: boolean;
  /** Only for `mine`: how far it got. */
  state: ExchangedLetterState | null;
  /** Only strangers and junk: why it lies there. */
  reason: QuietSenderReason | null;
};

/** Where a letter opens: with a friend or a person he knows, or in one of the two boxes. */
export type LetterBox = 'letters' | 'strangers' | 'junk';
export type ListedLetter = LetterRow & { box: LetterBox };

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
