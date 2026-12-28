// One of the vault's passkeys and what it is called (proposal; used by kit/vault-two-passkeys and
// kit/vault-key-window). A name is never stored or written by hand: it is the place the passkey says it is
// kept in or, for one from before Avibe recorded that, its own creation date in the reader's language.

/** One passkey that opens the vault, as the server describes it. */
export interface VaultKey {
  id: string;
  /** Where it is stored, by the name its owner knows (「1Password」, 「苹果「密码」」); null when the browser
   *  did not say; undefined for a passkey from before Avibe asked, which is named by its creation date. */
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

/** What a passkey is called everywhere: the place it is stored, or the day it was created when Avibe never
 *  recorded the place. The day is that passkey's own `createdAt`, in the reader's language. */
export function vaultKeyName(key: VaultKey, language: string): string {
  if (key.place) return key.place;
  if (key.place === null) return '认不出存在哪里';
  return `${vaultDay(key.createdAt, language)}建的通行密钥`;
}

const LATIN_EDGE = { start: /^(?=\w)/, end: /(?<=\w)$/ };
/** A name set into Chinese text: a space where it meets the text with a Latin letter or a digit. */
const setInto = (name: string) => name.replace(LATIN_EDGE.start, ' ').replace(LATIN_EDGE.end, ' ');

/** The passkey as a place to keep apart from: 「与 1Password 分开」, 「与苹果「密码」分开」. */
export const vaultKeyPlace = (key: VaultKey, language: string): string =>
  key.place ? setInto(key.place) : `「${vaultKeyName(key, language)}」`;

/** The passkey as the thing acted on: 「12 月 27 日建的通行密钥」, 存在 1Password 里的那把. */
export function vaultKeyItself(key: VaultKey, language: string): string {
  if (key.place) return `存在${setInto(key.place)}里的那把`;
  return key.place === null ? '认不出存在哪里的那把' : `「${vaultKeyName(key, language)}」`;
}

/** Short enough for a button: 用 1Password 确认, 用 12 月 27 日那把确认. */
export function vaultKeyShort(key: VaultKey, language: string): string {
  if (key.place) return setInto(key.place);
  return key.place === null ? '另一把' : setInto(`${vaultDay(key.createdAt, language)}那把`);
}

/** Apple Passwords, or a passkey from before places were recorded, which has to be taken for one: a second
 *  passkey beside either is refused there. */
export const inApplePasswords = (key: VaultKey): boolean => key.place === APPLE_PASSWORDS || key.place === undefined;
export const APPLE_PASSWORDS = '苹果「密码」';

export const isToday = (iso: string, now = Date.now()): boolean =>
  new Date(iso).toDateString() === new Date(now).toDateString();

/** 今天, or the day: what a line about a passkey starts with. */
const onDay = (iso: string, language: string, now: number): string =>
  isToday(iso, now) ? '今天' : vaultDay(iso, language, now);

/** The one quiet fact under a passkey's name: 今天用过, 3 月 12 日验证过; for one that changed, since when. */
export function keyFact({ last, fault }: VaultKey, language: string, now = Date.now()): string {
  if (fault) return `${onDay(fault.since, language, now)}${fault.kind === 'dead' ? '起打不开保护档' : '验证过，但它给的钥匙变了'}`;
  if (last.kind === 'verified' && now - new Date(last.at).getTime() < 5 * 60_000) return '刚刚验证';
  return `${onDay(last.at, language, now)}${last.kind === 'used' ? '用过' : '验证过'}`;
}
