// SCRATCH (the mail-threads lab), never merged. What the list of threads and an open thread both read: a thread is
// one matter between somebody outside and one partner here, with the letters of both, oldest first.
import type { LetterFile } from '@/components/workbench/letters/lettersWire';
import type { QuietSenderReason } from '@/components/workbench/letters/quietMailApi';
import type { BotAvatar as BotAvatarSpec } from '@/lib/bots';

import { sanitizeDisplayText, sanitizeStrangerName } from '../friendsModel';

/** Who stands on the other side of a letter. A name a stranger gave itself is its own claim. */
export interface MailParty {
  /** A friend's Avibe, an ordinary address in 通讯录, a strange Avibe, a strange ordinary address. */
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
}

/** How far a letter of ours to an ordinary address got. */
export type SendState =
  /** It waits for him. */
  | 'asks'
  | 'sending'
  /** Cut off while sending: it may have gone out, and can still turn into sent. */
  | 'uncertain'
  /** Amazon has it. Never "arrived". */
  | 'sent'
  /** He said no. */
  | 'declined'
  /** Seven days, and nobody decided. */
  | 'undecided'
  // Refused before it went.
  | 'day_full'
  | 'stopped'
  | 'known_dead'
  | 'too_large'
  | 'virus'
  | 'label_changed'
  // It came back.
  | 'no_such_address'
  | 'not_taken'
  | 'rejected'
  /** It arrived, and the receiver marked it as spam. */
  | 'complained';

export const NOT_GONE: ReadonlySet<SendState> = new Set<SendState>(['day_full', 'stopped', 'known_dead', 'too_large', 'virus', 'label_changed']);
export const CAME_BACK: ReadonlySet<SendState> = new Set<SendState>(['no_such_address', 'not_taken', 'rejected', 'complained']);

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
  files: LetterFile[];
  left?: LeftFile[];
  /** Only for `mine`, to an ordinary address. */
  state?: SendState | null;
  stateAt?: string | null;
  /** Why a letter of ours asks him first: the address is not in 通讯录; it answers an automatic mail; somebody
   *  marked this partner's mail as spam, and for thirty days every one asks. */
  asksWhy?: 'stranger' | 'automatic' | 'complained' | null;
  /** With `stranger`, only when it is true: nobody here ever exchanged mail with this address. */
  first?: boolean;
  /** Its address or name looks like somebody's who stands in 通讯录, and is another: that one. */
  lookalike?: { name: string; address: string } | null;
  /** The line our first letter of a thread ends with, and whether he leaves it in. Part of the text. */
  signature?: string | null;
  signed?: boolean;
  /** A letter that came and wants its answers elsewhere. Ours goes to the sender all the same. */
  replyTo?: string | null;
}

/** The words of a letter as they go out: with the signature while he leaves it in. */
export const wholeText = (letter: MailLetter) => (letter.signature && letter.signed !== false ? `${letter.text}\n\n${letter.signature}` : letter.text);

export type MailBox = 'all' | 'strangers' | 'junk';

export interface MailThread {
  id: string;
  /** Empty when the letters have none, as most letters between Avibes. */
  subject: string;
  partner: { bot: string; name: string; avatar?: BotAvatarSpec | null; address: string };
  /** Oldest first. */
  letters: MailLetter[];
  /** Something came in after he last opened it. */
  unread: boolean;
  /** One thread lies in one box. */
  box: MailBox;
  /** Why it lies in 陌生人 or 垃圾箱. */
  reason?: QuietSenderReason | null;
  /** The day it is deleted if he does nothing. */
  deleteOn?: string | null;
}

const oneLine = (raw: string) => sanitizeDisplayText(raw).replace(/\s+/g, ' ').trim();

export const partyName = (who: MailParty) => (who.name && sanitizeStrangerName(who.name).trim()) || who.address;

/** The people outside, in the order they first appear. */
export function threadPeople(thread: MailThread): MailParty[] {
  const seen = new Map<string, MailParty>();
  for (const letter of thread.letters) if (!seen.has(letter.who.address)) seen.set(letter.who.address, letter.who);
  return [...seen.values()];
}

export const newest = (thread: MailThread) => thread.letters[thread.letters.length - 1];
/** The letter that waits for him, if one does. */
export const asking = (thread: MailThread) => thread.letters.find((letter) => letter.mine && letter.state === 'asks') ?? null;
export const firstWords = (letter: MailLetter) => oneLine(letter.text);

/** What stands where a title stands in a row, and what follows it. A thread without a subject shows the first
 *  sentence of its newest letter there. */
export function threadHead(thread: MailThread): { head: string; rest: string } {
  const subject = oneLine(thread.subject);
  const words = firstWords(newest(thread));
  if (subject) return { head: subject, rest: words };
  const end = words.search(/[。！？!?]|\.(?=\s|$)/);
  if (end < 0 || end >= words.length - 1) return { head: words, rest: '' };
  return { head: words.slice(0, end + 1), rest: words.slice(end + 1).trim() };
}

const two = (n: number) => String(n).padStart(2, '0');
const sameDay = (a: Date, b: Date) => a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth() && a.getDate() === b.getDate();

/** A row's time, as a mailbox writes it: the hour today, 昨天, the day this year, else the whole date. */
export function rowTime(at: string, now: number): string {
  const then = new Date(at);
  const today = new Date(now);
  if (sameDay(then, today)) return `${two(then.getHours())}:${two(then.getMinutes())}`;
  if (sameDay(then, new Date(now - 86_400_000))) return WORDS.yesterday;
  if (then.getFullYear() === today.getFullYear()) return `${then.getMonth() + 1} 月 ${then.getDate()} 日`;
  return `${then.getFullYear()}/${then.getMonth() + 1}/${then.getDate()}`;
}

/** A letter's own time: the day and the hour. */
export function letterTime(at: string, now: number): string {
  const then = new Date(at);
  const hour = `${two(then.getHours())}:${two(then.getMinutes())}`;
  if (sameDay(then, new Date(now))) return hour;
  return `${rowTime(at, now)} ${hour}`;
}

export function dayOf(at: string, now: number): string {
  const then = new Date(at);
  const day = `${then.getMonth() + 1} 月 ${then.getDate()} 日`;
  return then.getFullYear() === new Date(now).getFullYear() ? day : `${then.getFullYear()} 年 ${day}`;
}

/** The lab's new words, in one place: they are Product's to change. What exists today is read from the product. */
export const WORDS = {
  yesterday: '昨天',
  nothingOpen: '点一件，在这里看。',
  count: (n: number) => `${n} 封`,
  says: (name: string) => `${name}：`,
  // The row and the letter of ours that waits.
  asks: '等你发送',
  // A stranger's thread, under the subject.
  notWoken: (partner: string) => `不在通讯录里，没有叫醒${partner}`,
  // Once our partner has written in the thread: the condition alone, and no day of deletion.
  notInContacts: '不在通讯录里',
  deletedOn: (day: string) => `${day}自动删除`,
  unproven: '没验证',
  unprovenWhole: (domain: string) => `证明不了是 ${domain} 发出的，可能是别人冒充。`,
  whatTheButtonsDo: '这几个按钮会做什么',
  talkHint: (partner: string) => `把这封信放到和${partner}的聊天框上面，像引用一条消息。不会发出任何东西。`,
  earlier: (n: number) => `还有 ${n} 封更早的`,
  left: '没带过来',
  leftWhy: '附件太多或太大，放不下了。',
  to: '写给',
  allOf: (name: string) => `看${name}的全部来信`,
  // The letter that waits.
  send: '发送',
  dontSend: '不发',
  addPerson: '加进通讯录',
  inContacts: '已在通讯录',
  addPersonHint: '加进通讯录以后，给这个地址的信不用再问你。这一封还是等你点。',
  cannotEdit: (partner: string) => `要改内容，告诉${partner}。`,
  asksWhy: {
    stranger: '这个地址不在通讯录里。',
    strangerFirst: '这个地址不在通讯录里，以前也没有通过信。',
    automatic: '这是给一封自动邮件的回信。',
    complained: (partner: string) => `有人把${partner}的信标成了垃圾，30 天内每封都先问你。`,
  },
  lookalike: (name: string, address: string) => `很像通讯录里的${name}（${address}），但这是另一个地址。`,
  signature: '署名',
  replyTo: (address: string) => `回信想寄到 ${address}`,
  answersTo: (name: string, day: string) => `回的是${name} ${day}的信`,
  wholeText: (lines: number) => `展开全文（还有 ${lines} 行）`,
  state: {
    asks: '等你发送',
    sending: '正在发送…',
    uncertain: '发到一半断了，不知道有没有发出去',
    sent: '已发出',
    declined: '你没让发',
    undecided: '七天没有人决定，没有发',
    day_full: '没发：今天的 50 封用完了',
    stopped: '没发：这台 Avibe 的发信停了',
    known_dead: '没发：这个地址上次就不存在',
    too_large: '没发：信太大',
    virus: '没发：亚马逊在附件里查出了病毒',
    label_changed: '没发：这台 Avibe 改过名字，要重写一封',
    no_such_address: '退回来了：没有这个地址',
    not_taken: '退回来了：对方的服务器两天都没有收下',
    rejected: '退回来了：对方的服务器当成不想要的信拒收了',
    complained: '对方把这封标成了垃圾邮件',
  } satisfies Record<SendState, string>,
  staged: '演示',
};
