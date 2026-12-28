// One of the vault's passkeys and what it is called (approved 2026-12-29, not shipped; used by kit/vault-two-passkeys and
// kit/vault-key-window). One rule, and no name stored or written by hand: the place it is kept in when Avibe
// knows it, else the day it was created, in the reader's language; and with the time as well when the other
// passkey would carry the same day. That the place is unknown is said under the name, never as the name.

/** One passkey that opens the vault, as the server describes it. */
export interface VaultKey {
  id: string;
  /** Where it is stored, by the name its owner knows (「1Password」, 「苹果「密码」」, 「硬件安全密钥」); null when
   *  the store did not say or is not one Avibe knows; undefined for a passkey from before Avibe asked. */
  place?: string | null;
  createdAt: string;
  /** When it last opened the vault (`used`) or was verified without opening it (`verified`). */
  last: { kind: 'used' | 'verified'; at: string };
  /** `drifted`: verified, but what it gave had changed. `dead`: it no longer opens the vault. */
  fault?: { kind: 'drifted' | 'dead'; since: string };
}

/** A day in the reader's language, with its year once that is a year or more ago: 「12 月 27 日」, "December 27". */
export function vaultDay(iso: string, language: string, now = Date.now()): string {
  const day = new Date(iso);
  const old = now - day.getTime() > 365 * 86_400_000;
  const text = new Intl.DateTimeFormat(language, { month: 'long', day: 'numeric', ...(old ? { year: 'numeric' } : {}) }).format(day);
  return language.startsWith('zh') ? text.replace(/\d+/g, ' $& ').trim() : text;
}

const isSameDay = (a: string, b: string): boolean => new Date(a).toDateString() === new Date(b).toDateString();
const clock = (iso: string, language: string): string =>
  new Intl.DateTimeFormat(language, { hour: 'numeric', minute: '2-digit' }).format(new Date(iso));
/** Both would be called by the same day. */
const clash = (key: VaultKey, beside?: VaultKey | null): boolean =>
  Boolean(beside && !key.place && !beside.place && isSameDay(key.createdAt, beside.createdAt));

const LATIN_EDGE = { start: /^(?=\w)/, end: /(?<=\w)$/ };
/** A name set into Chinese text: a space where it meets the text with a Latin letter or a digit. */
const setInto = (name: string) => name.replace(LATIN_EDGE.start, ' ').replace(LATIN_EDGE.end, ' ');

/** What a passkey is called everywhere: 1Password, 12 月 27 日建的通行密钥, 12 月 28 日 14:20 建的通行密钥.
 *  `beside` is the vault's other passkey, when there is one. */
export function vaultKeyName(key: VaultKey, language: string, beside?: VaultKey | null): string {
  if (key.place) return key.place;
  const day = vaultDay(key.createdAt, language);
  return `${clash(key, beside) ? `${day} ${clock(key.createdAt, language)} ` : day}建的通行密钥`;
}

/** The passkey inside a sentence: 由 1Password 保护, 由「12 月 27 日建的通行密钥」保护. */
export const vaultKeyInText = (key: VaultKey, language: string, beside?: VaultKey | null): string =>
  key.place ? setInto(key.place) : `「${vaultKeyName(key, language, beside)}」`;

/** The passkey as the thing acted on: 「12 月 27 日建的通行密钥」, 存在 1Password 里的那把. */
export const vaultKeyItself = (key: VaultKey, language: string, beside?: VaultKey | null): string =>
  key.place ? `存在${setInto(key.place)}里的那把` : vaultKeyInText(key, language, beside);

/** Short enough for a button: 用 1Password 确认, 用 12 月 27 日那把确认; of two from one day, 用 14:20 那把确认. */
export function vaultKeyShort(key: VaultKey, language: string, beside?: VaultKey | null): string {
  if (key.place) return setInto(key.place);
  return clash(key, beside)
    ? ` ${clock(key.createdAt, language)} 那把`
    : setInto(`${vaultDay(key.createdAt, language)}那把`);
}

export const APPLE_PASSWORDS = '苹果「密码」';

/** The place a passkey takes up, so that a second one there is refused; null when Avibe cannot tell. One from
 *  before places were recorded has to be taken for Apple Passwords. */
export function vaultKeyTakes(key: VaultKey): string | null {
  return key.place === undefined ? APPLE_PASSWORDS : key.place && setInto(key.place);
}

export const isToday = (iso: string, now = Date.now()): boolean => isSameDay(iso, new Date(now).toISOString());

/** 今天, or the day: what a line about a passkey starts with. */
const onDay = (iso: string, language: string, now: number): string =>
  isToday(iso, now) ? '今天' : vaultDay(iso, language, now);

/** The one quiet fact under a passkey's name: 今天用过, 3 月 12 日验证过; for one that changed, since when. */
export function keyFact({ last, fault }: VaultKey, language: string, now = Date.now()): string {
  if (fault) return `${onDay(fault.since, language, now)}${fault.kind === 'dead' ? '起打不开保护档' : '验证过，但它给的钥匙变了'}`;
  if (last.kind === 'verified' && now - new Date(last.at).getTime() < 5 * 60_000) return '刚刚验证';
  return `${onDay(last.at, language, now)}${last.kind === 'used' ? '用过' : '验证过'}`;
}
