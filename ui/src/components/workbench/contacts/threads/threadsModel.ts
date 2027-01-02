// What the list of threads (`ThreadsPageView`) and an open thread (`ThreadView`) both read: a thread is one matter
// between somebody outside and one partner here, with the letters of both, oldest first.
import type { TFunction } from 'i18next';

import type { ExchangedLetterState } from '@/components/workbench/letters/friendsApi';
import type { LargeFile, LetterFile } from '@/components/workbench/letters/lettersWire';
import type { QuietSenderReason } from '@/components/workbench/letters/quietMailApi';
import type { BotAvatar as BotAvatarSpec } from '@/lib/bots';
import { formatBytes } from '@/lib/formatBytes';
import { stripInvisibleSigns } from '@/lib/letterReading';

import { sanitizeDisplayText, sanitizeStrangerName } from '../friendsModel';

/** Who stands on the other side of a letter. A name a stranger gave itself is its own claim. */
export interface MailParty {
  /** A friend's Avibe, an ordinary address in Contacts, a strange Avibe, a strange ordinary address. */
  kind: 'friend' | 'person' | 'stranger' | 'address';
  /** Its card, for a friend and a person. */
  id?: string | null;
  name: string | null;
  address: string;
  /** A friend's partner has a face of its own. */
  avatar?: BotAvatarSpec | null;
  /** It is proven that this address sent the letter. */
  proven: boolean;
  /** It uses the address of somebody he knows, without proof: that one's name. */
  known?: string | null;
  /** One of his own Avibes. */
  own?: boolean;
  /** The mail had no usable sender address: there is nobody to name, to add or to block. */
  nobody?: true;
}

/** How far a letter of ours to an ordinary address got. */
export type SendState =
  /** It waits for him. */
  | 'asks'
  | 'sending'
  /** Cut off while sending: it may have gone out, and can still turn into sent. */
  | 'uncertain'
  /** The mail service has it. Never "arrived". */
  | 'sent'
  /** He said no. */
  | 'declined'
  /** Seven days, and nobody decided. */
  | 'undecided'
  /** The partner took it back before it left. */
  | 'taken_back'
  // Refused before it went.
  | 'day_full'
  /** This address got its number of letters for today. */
  | 'address_full'
  | 'stopped'
  | 'known_dead'
  | 'virus'
  | 'label_changed'
  /** Everything else that did not leave. */
  | 'not_sent'
  // It came back.
  | 'no_such_address'
  | 'not_taken'
  | 'too_large_there'
  | 'file_refused_there'
  | 'rejected'
  /** It arrived, and the receiver marked it as spam. */
  | 'complained';

export const SEND_STATE_KEYS = {
  asks: 'contacts.mail.state.asks',
  sending: 'contacts.mail.state.sending',
  uncertain: 'contacts.mail.state.uncertain',
  sent: 'contacts.mail.state.sent',
  declined: 'contacts.mail.state.declined',
  undecided: 'contacts.mail.state.undecided',
  taken_back: 'contacts.mail.state.takenBack',
  day_full: 'contacts.mail.state.dayFull',
  address_full: 'contacts.mail.state.addressFull',
  stopped: 'contacts.mail.state.stopped',
  known_dead: 'contacts.mail.state.knownDead',
  virus: 'contacts.mail.state.virus',
  label_changed: 'contacts.mail.state.labelChanged',
  not_sent: 'contacts.mail.state.notSent',
  no_such_address: 'contacts.mail.state.noSuchAddress',
  not_taken: 'contacts.mail.state.notTaken',
  too_large_there: 'contacts.mail.state.tooLargeThere',
  file_refused_there: 'contacts.mail.state.fileRefusedThere',
  rejected: 'contacts.mail.state.rejected',
  complained: 'contacts.mail.state.complained',
} as const satisfies Record<SendState, string>;

/** Refused before it went: something is wrong, and it stands in red. What somebody decided (he said no, nobody
 *  decided, the partner took it back) did not go either, and stands in grey. */
export const NOT_GONE: ReadonlySet<SendState> = new Set<SendState>(['day_full', 'address_full', 'stopped', 'known_dead', 'virus', 'label_changed', 'not_sent']);
/** It went, and came back or was marked as spam. */
export const CAME_BACK: ReadonlySet<SendState> = new Set<SendState>(['no_such_address', 'not_taken', 'too_large_there', 'file_refused_there', 'rejected', 'complained']);

/** The files of a letter to another Avibe go ahead of it, all together. Why they rest: `name` is not where it was, the one that he can do
 *  something about, or anything that passes by itself. */
export type FilesRest = 'no_such_file' | 'passes';
/** Why the letter was not sent, and will not be. */
export type FilesEnd = 'file_changed' | 'file_is_ours' | 'takes_no_files' | 'files_full' | 'files_missing' | 'not_up';

export interface FilesUp {
  /** Bytes, of all files together. */
  gone: number;
  size: number;
  why: FilesRest | FilesEnd | null;
  /** The file that `why` is about. */
  name?: string | null;
  /** The day it gives up. */
  until?: string | null;
  /** The letter was not sent, and will not be. */
  ended?: boolean;
}

export const FILES_END_KEYS = {
  file_changed: 'contacts.mail.files.end.fileChanged',
  file_is_ours: 'contacts.mail.files.end.fileIsOurs',
  takes_no_files: 'contacts.mail.files.end.takesNoFiles',
  files_full: 'contacts.mail.files.end.filesFull',
  files_missing: 'contacts.mail.files.end.filesMissing',
  not_up: 'contacts.mail.files.end.notUp',
} as const satisfies Record<FilesEnd, string>;

/** How far the files are: `lines` for the open letter, `row` for its row. `his`: he can do something about it. Never all of it
 *  while it is still under way. */
export function filesUpWords({ gone, size, why, name, until, ended }: FilesUp, now: number, t: TFunction): { tone: 'goes' | 'his' | 'rests' | 'ended'; lines: string[]; row: string } {
  const file = name ? sanitizeDisplayText(name) : '';
  if (ended) {
    // The row says that it ended; why, and what then, takes the room of its title.
    return { tone: 'ended', lines: [why ? t(FILES_END_KEYS[why as FilesEnd], { name: file }) : t('contacts.mail.files.rowEnded')], row: t('contacts.mail.files.rowEnded') };
  }
  const part = Math.min(99, Math.floor((gone / Math.max(size, 1)) * 100));
  if (!why) {
    return { tone: 'goes', lines: [part ? t('contacts.mail.files.goes', { part }) : t('contacts.mail.files.begins')], row: t('contacts.mail.files.rowGoes', { part }) };
  }
  const rest = why === 'no_such_file' ? t('contacts.mail.files.restsForHim', { part, name: file }) : t('contacts.mail.files.rests', { part });
  return {
    tone: why === 'no_such_file' ? 'his' : 'rests',
    lines: until ? [rest, t('contacts.mail.files.until', { day: dayOf(until, now, t) })] : [rest],
    row: t('contacts.mail.files.rowRests', { part }),
  };
}

/** A file that stayed behind: too many or too large. */
export interface LeftFile {
  name: string;
  size: number | null;
}

export interface MailLetter {
  id: string;
  at: string;
  /** A partner here wrote it. */
  mine: boolean;
  /** The other side of THIS letter: its writer, or whom ours is written to. */
  who: MailParty;
  text: string;
  /** First words for the folded row, with Markdown already removed by the server when formatted. */
  preview?: string;
  /** Formatted HTML of an outgoing ordinary mail, made once on this Avibe; rendered without re-parsing Markdown. */
  html?: string;
  files: LetterFile[];
  /** Files too large for the letter: they wait until somebody wants them, as on a single letter today. */
  later?: LargeFile[];
  laterUntil?: string | null;
  /** Files that stayed behind, and how many more than these. */
  left?: LeftFile[];
  moreLeft?: number;
  /** The mail was longer than what is taken in: only its beginning is here. */
  cut?: boolean;
  /** Only for `mine`: the address it is written from, and its own subject. Neither need be the thread's, and he says yes to these. */
  from?: string | null;
  /** The name its receiver reads. The partner may be called something else by now. */
  fromName?: string | null;
  subject?: string | null;
  /** Its subject is another matter than the thread's, not only an answer to it. */
  otherSubject?: boolean;
  /** Only for `mine`, to an ordinary address. */
  state?: SendState | null;
  stateAt?: string | null;
  /** Only for `mine`, to another Avibe: how far it got, in the words a single letter has for it today. */
  delivery?: ExchangedLetterState | null;
  /** Only for `mine`, to another Avibe, with files: how far they are. Gone once the letter itself is on its way. */
  up?: FilesUp | null;
  /** Why a letter of ours asks him first: the address is not in Contacts; the partner and a machine have answered each other
   *  six times without him (`one_automatic`: fewer by now); somebody reported a mail from this Avibe as spam, and for thirty days every one asks. */
  asksWhy?: 'stranger' | 'automatic' | 'one_automatic' | 'complained' | null;
  /** With `stranger`, only when it is true: nobody here ever exchanged mail with this address. */
  first?: boolean;
  /** Its address or name looks like somebody's who stands in Contacts, and is another: that one. */
  lookalike?: { name: string; address: string } | null;
  /** Only while it asks, where the partner has more than one address: from which he can let it go. The one on the letter first. */
  froms?: string[];
  /** Only while it asks: handed back with his answer, so that his yes is for exactly the words he saw. */
  digest?: string | null;
  /** A letter that came and wants its answers elsewhere. Ours goes to the sender all the same. */
  replyTo?: string | null;
  /** Why this one letter lies where it lies. */
  reason?: QuietSenderReason | null;
}

export type MailBox = 'all' | 'strangers' | 'junk';

interface ThreadFacts {
  id: string;
  /** Empty when the letters have none, as most letters between Avibes. */
  subject: string;
  partner: { bot: string; name: string; avatar?: BotAvatarSpec | null; address: string };
  /** Something came in after he last opened it. */
  unread: boolean;
  /** One thread lies in one box. */
  box: MailBox;
  /** Why it lies in Strangers or Junk. */
  reason?: QuietSenderReason | null;
  /** The day it is deleted if he does nothing. Only there when that is true. */
  deleteOn?: string | null;
  /** A letter of our partner stands in it, also one older than those that are loaded. A draft he declined or that
   *  never left does not count. */
  ours?: boolean;
  /** Who wrote the newest letter that came. `reason` and every warning are about this one. */
  about?: MailParty | null;
}

/** A thread as a row of the list knows it: not its letters, one of which may be a megabyte. */
export interface MailThreadRow extends ThreadFacts {
  /** The people outside, in the order they first appear. */
  people: MailParty[];
  /** How many letters. */
  count: number;
  /** One of them has a file, or one that stayed behind. */
  files: boolean;
  /** Its newest letter: the first words only. */
  newest: { id: string; at: string; mine: boolean; text: string; state?: SendState | null; delivery?: ExchangedLetterState | null; up?: FilesUp | null };
  /** The letter of ours that waits for him. */
  asks: string | null;
}

/** A thread, open. */
export interface MailThread extends ThreadFacts {
  /** Oldest first. */
  letters: MailLetter[];
  /** Older letters than these exist and were not read yet. */
  earlier?: string | null;
  /** The newest letter that came in: blocking and "not junk" are said of that one. */
  last?: string | null;
  /** Its sender can be blocked. */
  blockable?: boolean;
  /** `false`: the mail names no usable sender, so there is nobody to add. */
  addable?: boolean;
}

const oneLine = (raw: string) => stripInvisibleSigns(raw).replace(/\s+/g, ' ').trim();

export const partyName = (who: MailParty) => (who.name && sanitizeStrangerName(who.name).trim()) || who.address;

/** Somebody he has a card of: only there a tap on the name leads somewhere from the box of all letters. */
export const hasCard = (who: MailParty) => Boolean(who.id) && who.kind !== 'stranger';

/** The people outside of an open thread, in the order they first appear. */
export function threadPeople(thread: MailThread): MailParty[] {
  const seen = new Map<string, MailParty>();
  for (const letter of thread.letters) if (!seen.has(letter.who.address)) seen.set(letter.who.address, letter.who);
  return [...seen.values()];
}

export const firstWords = (letter: { text: string; preview?: string }) => oneLine(letter.preview ?? letter.text);

/** Names one after another, joined as the reader's language joins them. */
const listFormatByLanguage = new Map<string, Intl.ListFormat>();
export const nameList = (names: readonly string[], language: string) => {
  let formatter = listFormatByLanguage.get(language);
  if (!formatter) {
    formatter = new Intl.ListFormat(language, { style: 'narrow', type: 'conjunction' });
    if (listFormatByLanguage.size > 16) listFormatByLanguage.clear();
    listFormatByLanguage.set(language, formatter);
  }
  return formatter.format(names);
};

/** The first lines of a text, as they stand in it. */
export const firstLines = (text: string, count: number) => text.split('\n').slice(0, count).join('\n');

/** A file's kind and size, as a file card says them. */
export const fileMeta = (file: { name: string; size: number | null }) =>
  [/\.([a-z0-9]{1,8})$/i.exec(file.name)?.[1].toUpperCase(), file.size === null ? null : formatBytes(file.size)].filter(Boolean).join(' · ');

/** What stands where a title stands in a row, and what follows it. A thread without a subject shows the first
 *  sentence of its newest letter there. */
export function threadHead(row: { subject: string; newest: { text: string } }): { head: string; rest: string } {
  const subject = oneLine(row.subject);
  const words = firstWords(row.newest);
  if (subject) return { head: subject, rest: words };
  const end = words.search(/[。！？!?]|\.(?=\s|$)/);
  if (end < 0 || end >= words.length - 1) return { head: words, rest: '' };
  return { head: words.slice(0, end + 1), rest: words.slice(end + 1).trim() };
}

const two = (n: number) => String(n).padStart(2, '0');
const sameDay = (a: Date, b: Date) => a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth() && a.getDate() === b.getDate();
const MONTH = new Intl.DateTimeFormat('en', { month: 'short' });
const dayWords = (then: Date) => ({ year: then.getFullYear(), month: then.getMonth() + 1, monthName: MONTH.format(then), day: then.getDate() });

/** A row's time, as a mailbox writes it: the hour today, yesterday, the day this year, else the whole date. */
export function rowTime(at: string, now: number, t: TFunction): string {
  const then = new Date(at);
  const today = new Date(now);
  if (sameDay(then, today)) return `${two(then.getHours())}:${two(then.getMinutes())}`;
  if (sameDay(then, new Date(now - 86_400_000))) return t('contacts.mail.date.yesterday');
  if (then.getFullYear() === today.getFullYear()) return t('contacts.mail.date.day', dayWords(then));
  return `${then.getFullYear()}/${then.getMonth() + 1}/${then.getDate()}`;
}

/** A letter's own time: the day and the hour. */
export function letterTime(at: string, now: number, t: TFunction): string {
  const then = new Date(at);
  const hour = `${two(then.getHours())}:${two(then.getMinutes())}`;
  if (sameDay(then, new Date(now))) return hour;
  return `${rowTime(at, now, t)} ${hour}`;
}

/** A day in a sentence: with its year when that is not this one. */
export function dayOf(at: string, now: number, t: TFunction): string {
  const then = new Date(at);
  return t(then.getFullYear() === new Date(now).getFullYear() ? 'contacts.mail.date.day' : 'contacts.mail.date.dayOfYear', dayWords(then));
}
