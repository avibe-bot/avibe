// Mailboxes-of-partners API client, wire types, normalization, and client-side
// name validation matching `pages-api.md` ("Mailboxes of partners") to the letter.
import {
  COMMON_REFUSAL_CODES,
  fetchLettersJson,
  isRecord,
  LettersApiError,
  nonEmptyStr,
  optNonNegInt,
  parseItems,
  parseLettersRefusal,
  parseUnavailableReason,
  postLettersJson,
  strOrEmpty,
  type CommonLettersRefusalCode,
  type LettersUnavailableReason,
  type SimpleRefusal,
} from './lettersWire';

export const MAILBOX_NAME_MIN_LENGTH = 2;
export const MAILBOX_NAME_MAX_LENGTH = 32;
export const MAILBOX_NOTE_MAX_LENGTH = 40;
export const RENAME_AVIBE_HREF = '/settings/remote-access/connection/address';
export const PAIR_AVIBE_HREF = '/settings/remote-access';

const RESERVED_MAILBOX_NAMES: ReadonlySet<string> = new Set([
  'abuse',
  'donotreply',
  'hostmaster',
  'mailer',
  'mailerdaemon',
  'noreply',
  'postmaster',
  'root',
  'webmaster',
]);

/** Same rule as `core/mail_names.py`: hyphens make another name, not another meaning. */
export function isReservedMailboxName(name: string): boolean {
  const bare = name.replaceAll('-', '');
  return RESERVED_MAILBOX_NAMES.has(bare) || bare.includes('avibe');
}

export type MailboxNameInvalidRule = 'chars' | 'length' | 'hyphen';
export type MailboxUnavailableReason = LettersUnavailableReason;

export interface PartnerMailboxName {
  name: string;
  note: string;
  writes_from: boolean;
  since: string;
  closed_at: string | null;
  back_until: string | null;
  returns: boolean;
  used?: number;
}

export interface PartnerMailboxBot {
  bot: string;
  open: boolean;
  names: PartnerMailboxName[];
  sent_open?: number;
  registering?: boolean;
}

/** What stands between a mailbox and avibe.bot: the key that this computer has to allow, a pairing, or what ends by itself. */
export type MailboxWaits = (typeof MAILBOX_WAITS)[number];
const MAILBOX_WAITS = ['allow', 'pair_again', 'other_computer', 'no_key', 'later'] as const;

export interface PartnerMailboxesSnapshot {
  available: boolean;
  reason?: MailboxUnavailableReason;
  avibe: string | null;
  /** This Avibe takes letters of others that are no friends. */
  strangers?: boolean;
  /** Ordinary mail: it comes in; or the name was somebody else's before, and it stays with him; absent where it is not offered. */
  outside?: 'open' | 'taken';
  /** Whether ordinary mail goes out too, as avibe.bot has said for this Avibe; absent while it has not said it, so before the first mailbox. */
  sending?: boolean;
  registering?: boolean;
  /** Why a mailbox is still not registered after a minute, or why nothing arrives in one that is. */
  waits?: MailboxWaits;
  bots: PartnerMailboxBot[];
}

const MAILBOX_SIMPLE_REFUSAL_CODES = [
  ...COMMON_REFUSAL_CODES,
  'name_reserved',
  'last_name',
  'writes_from',
] as const;

type MailboxSimpleRefusalCode = (typeof MAILBOX_SIMPLE_REFUSAL_CODES)[number] | CommonLettersRefusalCode;
const MAILBOX_SIMPLE_SET: ReadonlySet<string> = new Set(MAILBOX_SIMPLE_REFUSAL_CODES);

export type MailboxRefusal =
  | SimpleRefusal<MailboxSimpleRefusalCode | 'forbidden' | 'unknown'>
  | { error: 'name_taken'; bot: string }
  | { error: 'name_kept'; bot: string; until: string }
  | { error: 'name_invalid'; rule: MailboxNameInvalidRule }
  /** It could not be registered in time, and has been taken back whole. */
  | { error: 'not_registered'; why: MailboxWaits };

export class PartnerMailboxApiError extends LettersApiError<MailboxRefusal> {
  constructor(status: number, refusal: MailboxRefusal, message?: string, noServerAnswer = false) {
    super(
      status,
      refusal,
      message ?? `Mailbox request refused: ${refusal.error} (${status})`,
      'PartnerMailboxApiError',
      noServerAnswer,
    );
  }
}

export type PartnerMailboxClient = ReturnType<typeof createPartnerMailboxClient>;

const makeError = (status: number, refusal: MailboxRefusal, message?: string, noServerAnswer = false) =>
  new PartnerMailboxApiError(status, refusal, message, noServerAnswer);

export function parsePartnerMailboxName(raw: unknown): PartnerMailboxName | null {
  if (!isRecord(raw)) return null;
  const name = nonEmptyStr(raw.name);
  if (!name) return null;
  const used = optNonNegInt(raw.used);
  return {
    name,
    note: strOrEmpty(raw.note),
    writes_from: raw.writes_from === true,
    since: strOrEmpty(raw.since),
    closed_at: nonEmptyStr(raw.closed_at),
    back_until: nonEmptyStr(raw.back_until),
    returns: raw.returns === true,
    ...(used !== undefined ? { used } : {}),
  };
}

export function parsePartnerMailboxBot(raw: unknown): PartnerMailboxBot | null {
  if (!isRecord(raw)) return null;
  const bot = nonEmptyStr(raw.bot);
  if (!bot) return null;
  const sentOpen = optNonNegInt(raw.sent_open);
  return {
    bot,
    open: raw.open === true,
    names: parseItems(raw.names, parsePartnerMailboxName),
    ...(sentOpen !== undefined ? { sent_open: sentOpen } : {}),
    ...(raw.registering === true ? { registering: true } : {}),
  };
}

const parseWaits = (raw: unknown): MailboxWaits => MAILBOX_WAITS.find((each) => each === raw) ?? 'later';

export function parsePartnerMailboxesSnapshot(raw: unknown): PartnerMailboxesSnapshot {
  if (!isRecord(raw)) return { available: true, avibe: null, bots: [] };
  const available = raw.available !== false;
  const reason = available ? undefined : parseUnavailableReason(raw.reason);
  return {
    available,
    ...(reason !== undefined ? { reason } : {}),
    avibe: nonEmptyStr(raw.avibe),
    ...(raw.strangers === true ? { strangers: true } : {}),
    ...(raw.outside === 'open' || raw.outside === 'taken' ? { outside: raw.outside } : {}),
    ...(typeof raw.sending === 'boolean' ? { sending: raw.sending } : {}),
    ...(raw.registering === true ? { registering: true } : {}),
    ...(raw.waits === undefined ? {} : { waits: parseWaits(raw.waits) }),
    bots: parseItems(raw.bots, parsePartnerMailboxBot),
  };
}

export function parseMailboxRefusal(status: number, body: unknown): MailboxRefusal {
  return parseLettersRefusal<MailboxRefusal>(status, body, MAILBOX_SIMPLE_SET, {
    name_taken: (data) => ({ error: 'name_taken', bot: strOrEmpty(data.bot) }),
    not_registered: (data) => ({ error: 'not_registered', why: parseWaits(data.why) }),
    name_kept: (data) => ({ error: 'name_kept', bot: strOrEmpty(data.bot), until: strOrEmpty(data.until) }),
    name_invalid: (data) => ({
      error: 'name_invalid',
      rule: data.rule === 'length' || data.rule === 'hyphen' ? data.rule : 'chars',
    }),
  });
}

async function postBotAction(path: string, payload: Record<string, unknown>): Promise<PartnerMailboxBot> {
  const { status, body } = await postLettersJson(path, payload, makeError, parseMailboxRefusal);
  const parsed = parsePartnerMailboxBot(body);
  if (!parsed) throw makeError(status, { error: 'unknown' }, `Invalid response from ${path}`, true);
  return parsed;
}

export function createPartnerMailboxClient() {
  return {
    listMailboxes: async (signal?: AbortSignal) => {
      const { status, body } = await fetchLettersJson(
        '/api/mail/mailboxes',
        signal ? { signal } : undefined,
        makeError,
        parseMailboxRefusal,
      );
      if (!isRecord(body)) throw makeError(status, { error: 'later' }, 'Invalid response from /api/mail/mailboxes', true);
      return parsePartnerMailboxesSnapshot(body);
    },
    suggestName: async (bot: string, signal?: AbortSignal) => {
      const { body } = await fetchLettersJson(
        `/api/mail/mailboxes/suggest?bot=${encodeURIComponent(bot)}`,
        signal ? { signal } : undefined,
        makeError,
        parseMailboxRefusal,
      );
      return isRecord(body) && typeof body.name === 'string' ? body.name : '';
    },
    openMailbox: ({ bot, name }: { bot: string; name?: string }) =>
      postBotAction('/api/mail/mailboxes/open', name !== undefined ? { bot, name } : { bot }),
    addName: ({ bot, name, note }: { bot: string; name: string; note?: string }) =>
      postBotAction('/api/mail/mailboxes/add', note !== undefined ? { bot, name, note } : { bot, name }),
    changeName: ({ bot, name, note, writes_from }: { bot: string; name: string; note?: string; writes_from?: boolean }) =>
      postBotAction('/api/mail/mailboxes/change', {
        bot,
        name,
        ...(note !== undefined ? { note } : {}),
        ...(writes_from !== undefined ? { writes_from } : {}),
      }),
    closeMailbox: ({ bot, name }: { bot: string; name?: string }) =>
      postBotAction('/api/mail/mailboxes/close', name !== undefined ? { bot, name } : { bot }),
  };
}

export const defaultPartnerMailboxClient = createPartnerMailboxClient();

export function validateMailboxName(
  rawName: string,
  snapshot: PartnerMailboxesSnapshot | null,
  currentBot: string,
  nowMs: number = Date.now(),
): Extract<MailboxRefusal, { error: 'name_invalid' | 'name_reserved' | 'name_taken' | 'name_kept' }> | null {
  if (rawName.length === 0) return null;
  if (/[^a-z0-9-]/.test(rawName)) return { error: 'name_invalid', rule: 'chars' };
  if (rawName.startsWith('-') || rawName.endsWith('-')) return { error: 'name_invalid', rule: 'hyphen' };
  if (rawName.length < MAILBOX_NAME_MIN_LENGTH || rawName.length > MAILBOX_NAME_MAX_LENGTH) {
    return { error: 'name_invalid', rule: 'length' };
  }
  if (isReservedMailboxName(rawName)) return { error: 'name_reserved' };

  for (const botEntry of snapshot?.bots ?? []) {
    for (const entry of botEntry.names) {
      if (entry.name !== rawName) continue;
      if (botEntry.open && entry.closed_at === null) {
        if (botEntry.bot === currentBot && (snapshot?.registering || botEntry.registering)) continue; // It is this very opening, and not through yet.
        return { error: 'name_taken', bot: botEntry.bot };
      }
      if (botEntry.bot !== currentBot) {
        if (entry.back_until) {
          const untilMs = Date.parse(entry.back_until);
          if (Number.isFinite(untilMs) && untilMs > nowMs) {
            return { error: 'name_kept', bot: botEntry.bot, until: entry.back_until };
          }
        } else if (entry.closed_at === null) {
          return { error: 'name_taken', bot: botEntry.bot };
        }
      }
    }
  }
  return null;
}

export const hasAnyOpenMailbox = (snapshot: PartnerMailboxesSnapshot | null): boolean =>
  snapshot?.bots.some((entry) => entry.open) ?? false;

export const isLastOpenMailbox = (snapshot: PartnerMailboxesSnapshot | null, bot: string): boolean => {
  const openBots = snapshot?.bots.filter((entry) => entry.open) ?? [];
  return openBots.length === 1 && openBots[0].bot === bot;
};

export const activeMailboxNames = (entry: PartnerMailboxBot | null): PartnerMailboxName[] =>
  entry?.open ? entry.names.filter((item) => item.closed_at === null) : [];

export const recoverableMailboxNames = (
  entry: PartnerMailboxBot | null,
  nowMs: number = Date.now(),
): PartnerMailboxName[] =>
  entry?.open
    ? entry.names.filter((item) => {
        if (item.closed_at === null || isReservedMailboxName(item.name)) return false;
        if (!item.back_until) return true;
        const untilMs = Date.parse(item.back_until);
        return !Number.isFinite(untilMs) || untilMs > nowMs;
      })
    : [];

export const canReopenWithoutName = (entry: PartnerMailboxBot | null): boolean =>
  entry !== null && !entry.open && entry.names.some((item) => item.returns === true);

export const primaryMailboxName = (entry: PartnerMailboxBot | null): PartnerMailboxName | null => {
  const active = activeMailboxNames(entry);
  return active.find((item) => item.writes_from) ?? active[0] ?? null;
};

export function formatMailboxHeldUntil(iso: string, language: string): string {
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return iso;
  if (language.toLowerCase().startsWith('zh')) {
    return `${parsed.getMonth() + 1} 月 ${parsed.getDate()} 日`;
  }
  return new Intl.DateTimeFormat('en-US', { month: 'short', day: 'numeric' }).format(parsed);
}

export const AVIBE_MAIL_SUFFIX = '.avibe.email';

/** What stands behind the @. Where ordinary mail comes in it is whole, for a mailbox elsewhere knows no other; another Avibe takes both. */
export const addressHost = (snapshot: Pick<PartnerMailboxesSnapshot, 'avibe' | 'outside'> | null): string | null =>
  snapshot?.avibe && snapshot.outside === 'open' ? `${snapshot.avibe}${AVIBE_MAIL_SUFFIX}` : (snapshot?.avibe ?? null);

/** The same address as another Avibe needs it. Null where it is short already. */
export const shortAddress = (address: string): string | null =>
  address.endsWith(AVIBE_MAIL_SUFFIX) ? address.slice(0, -AVIBE_MAIL_SUFFIX.length) : null;

export const formatFullAddress = (name: string, avibe: string | null): string =>
  `${name}@${avibe || '…'}`;

export function selectElementText(element: HTMLElement | null): boolean {
  if (!element || typeof document === 'undefined' || typeof window === 'undefined') return false;
  const selection = window.getSelection();
  if (!selection) return false;
  try {
    const range = document.createRange();
    range.selectNodeContents(element);
    selection.removeAllRanges();
    selection.addRange(range);
    return true;
  } catch {
    return false;
  }
}
