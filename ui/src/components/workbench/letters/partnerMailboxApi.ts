// Mailboxes-of-partners API client, wire types, normalization, and client-side
// name validation matching `pages-api.md` ("Mailboxes of partners") to the letter.
import { apiFetch } from '@/lib/apiFetch';

export const MAILBOX_NAME_MIN_LENGTH = 2;
export const MAILBOX_NAME_MAX_LENGTH = 32;
export const MAILBOX_NOTE_MAX_LENGTH = 40;

export const RENAME_AVIBE_HREF = '/settings/remote-access/connection/address';
export const PAIR_AVIBE_HREF = '/settings/remote-access';

export const RESERVED_MAILBOX_NAMES: ReadonlySet<string> = new Set([
  'postmaster',
  'abuse',
  'mailer-daemon',
  'noreply',
]);

export type MailboxNameInvalidRule = 'chars' | 'length' | 'hyphen';

export type MailboxUnavailableReason = 'not_paired' | 'pair_again' | 'not_offered' | 'later';

export interface PartnerMailboxName {
  name: string;
  note: string;
  writes_from: boolean;
  since: string;
  closed_at: string | null;
  back_until: string | null;
  /** Whether this name comes back when a closed mailbox is reopened without a name. */
  returns: boolean;
  /** Optional: number of friends who have written to this address. Omitted when unknown. */
  used?: number;
}

export interface PartnerMailboxBot {
  bot: string;
  open: boolean;
  names: PartnerMailboxName[];
  /** Optional: outgoing letters sent by this Bot not yet picked up. Omitted when unknown. */
  sent_open?: number;
  /** Optional per-bot registration flag (normally top-level on snapshot). */
  registering?: boolean;
}

export interface PartnerMailboxesSnapshot {
  /** False when the server answers `{available: false, reason, avibe: null, bots: []}`. */
  available: boolean;
  /** Reason mailboxes cannot be served when `available` is false; omitted if unknown. */
  reason?: MailboxUnavailableReason;
  avibe: string | null;
  /** True while the first mailbox is open here but not yet known at avibe.bot (offline). */
  registering?: boolean;
  bots: PartnerMailboxBot[];
}

export type MailboxRefusal =
  | { error: 'name_taken'; bot: string }
  | { error: 'name_reserved' }
  | { error: 'name_kept'; bot: string; until: string }
  | { error: 'name_invalid'; rule: MailboxNameInvalidRule }
  | { error: 'last_name' }
  | { error: 'writes_from' }
  | { error: 'changed' }
  | { error: 'not_paired' }
  | { error: 'not_offered' }
  | { error: 'pair_again' }
  | { error: 'allow' }
  | { error: 'later' }
  | { error: 'forbidden' }
  | { error: 'unknown' };

export class PartnerMailboxApiError extends Error {
  readonly status: number;
  readonly refusal: MailboxRefusal;

  constructor(status: number, refusal: MailboxRefusal, message?: string) {
    super(message ?? `Mailbox request refused: ${refusal.error} (${status})`);
    this.name = 'PartnerMailboxApiError';
    this.status = status;
    this.refusal = refusal;
  }
}

export interface PartnerMailboxClient {
  listMailboxes: (signal?: AbortSignal) => Promise<PartnerMailboxesSnapshot>;
  suggestName: (bot: string, signal?: AbortSignal) => Promise<string>;
  openMailbox: (input: { bot: string; name?: string }) => Promise<PartnerMailboxBot>;
  addName: (input: { bot: string; name: string; note?: string }) => Promise<PartnerMailboxBot>;
  changeName: (input: {
    bot: string;
    name: string;
    note?: string;
    writes_from?: boolean;
  }) => Promise<PartnerMailboxBot>;
  closeMailbox: (input: { bot: string; name?: string }) => Promise<PartnerMailboxBot>;
}

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);

const optionalNonNegativeInt = (value: unknown): number | undefined => {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) return undefined;
  return Math.floor(value);
};

export function parsePartnerMailboxName(raw: unknown): PartnerMailboxName | null {
  if (!isRecord(raw) || typeof raw.name !== 'string') return null;
  const name = raw.name.trim();
  if (!name) return null;
  const used = optionalNonNegativeInt(raw.used);
  return {
    name,
    note: typeof raw.note === 'string' ? raw.note : '',
    writes_from: raw.writes_from === true,
    since: typeof raw.since === 'string' ? raw.since : '',
    closed_at: typeof raw.closed_at === 'string' && raw.closed_at ? raw.closed_at : null,
    back_until: typeof raw.back_until === 'string' && raw.back_until ? raw.back_until : null,
    returns: raw.returns === true,
    ...(used !== undefined ? { used } : {}),
  };
}

export function parsePartnerMailboxBot(raw: unknown): PartnerMailboxBot | null {
  if (!isRecord(raw) || typeof raw.bot !== 'string') return null;
  const bot = raw.bot.trim();
  if (!bot) return null;
  const rawNames = Array.isArray(raw.names) ? raw.names : [];
  const names: PartnerMailboxName[] = [];
  for (const item of rawNames) {
    const parsed = parsePartnerMailboxName(item);
    if (parsed) names.push(parsed);
  }
  const sentOpen = optionalNonNegativeInt(raw.sent_open);
  return {
    bot,
    open: raw.open === true,
    names,
    ...(sentOpen !== undefined ? { sent_open: sentOpen } : {}),
    ...(raw.registering === true ? { registering: true } : {}),
  };
}

function parseUnavailableReason(value: unknown): MailboxUnavailableReason | undefined {
  if (
    value === 'not_paired'
    || value === 'pair_again'
    || value === 'not_offered'
    || value === 'later'
  ) {
    return value;
  }
  return undefined;
}

export function parsePartnerMailboxesSnapshot(raw: unknown): PartnerMailboxesSnapshot {
  if (!isRecord(raw)) {
    return { available: true, avibe: null, bots: [] };
  }
  const available = raw.available !== false;
  const reason = available ? undefined : parseUnavailableReason(raw.reason);
  const avibe = typeof raw.avibe === 'string' && raw.avibe.trim() ? raw.avibe.trim() : null;
  const rawBots = Array.isArray(raw.bots) ? raw.bots : [];
  const bots: PartnerMailboxBot[] = [];
  for (const item of rawBots) {
    const parsed = parsePartnerMailboxBot(item);
    if (parsed) bots.push(parsed);
  }
  return {
    available,
    ...(reason !== undefined ? { reason } : {}),
    avibe,
    ...(raw.registering === true ? { registering: true } : {}),
    bots,
  };
}

export function parseMailboxRefusal(status: number, body: unknown): MailboxRefusal {
  if (status === 403) return { error: 'forbidden' };
  if (!isRecord(body) || typeof body.error !== 'string') return { error: 'unknown' };

  switch (body.error) {
    case 'name_taken':
      return { error: 'name_taken', bot: typeof body.bot === 'string' ? body.bot : '' };
    case 'name_reserved':
      return { error: 'name_reserved' };
    case 'name_kept':
      return {
        error: 'name_kept',
        bot: typeof body.bot === 'string' ? body.bot : '',
        until: typeof body.until === 'string' ? body.until : '',
      };
    case 'name_invalid': {
      const rule: MailboxNameInvalidRule =
        body.rule === 'chars' || body.rule === 'length' || body.rule === 'hyphen'
          ? body.rule
          : 'chars';
      return { error: 'name_invalid', rule };
    }
    case 'last_name':
      return { error: 'last_name' };
    case 'writes_from':
      return { error: 'writes_from' };
    case 'changed':
      return { error: 'changed' };
    case 'not_paired':
      return { error: 'not_paired' };
    case 'not_offered':
      return { error: 'not_offered' };
    case 'pair_again':
      return { error: 'pair_again' };
    case 'allow':
      return { error: 'allow' };
    case 'later':
      return { error: 'later' };
    default:
      return { error: 'unknown' };
  }
}

async function readJsonOrNull(res: Response): Promise<unknown> {
  try {
    return await res.json();
  } catch {
    return null;
  }
}

async function postMailboxJson(
  path: string,
  payload: Record<string, unknown>,
): Promise<PartnerMailboxBot> {
  const res = await apiFetch(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  const body = await readJsonOrNull(res);
  if (!res.ok) {
    throw new PartnerMailboxApiError(res.status, parseMailboxRefusal(res.status, body));
  }
  const parsed = parsePartnerMailboxBot(body);
  if (!parsed) {
    throw new PartnerMailboxApiError(res.status, { error: 'unknown' }, `Invalid response from ${path}`);
  }
  return parsed;
}

export function createPartnerMailboxClient(): PartnerMailboxClient {
  return {
    listMailboxes: async (signal?: AbortSignal): Promise<PartnerMailboxesSnapshot> => {
      const res = await apiFetch('/api/mail/mailboxes', signal ? { signal } : undefined);
      const body = await readJsonOrNull(res);
      if (!res.ok) {
        throw new PartnerMailboxApiError(res.status, parseMailboxRefusal(res.status, body));
      }
      if (!isRecord(body)) {
        throw new PartnerMailboxApiError(
          res.status,
          { error: 'later' },
          'Invalid response from /api/mail/mailboxes',
        );
      }
      return parsePartnerMailboxesSnapshot(body);
    },

    suggestName: async (bot: string, signal?: AbortSignal): Promise<string> => {
      const path = `/api/mail/mailboxes/suggest?bot=${encodeURIComponent(bot)}`;
      const res = await apiFetch(path, signal ? { signal } : undefined);
      const body = await readJsonOrNull(res);
      if (!res.ok) {
        throw new PartnerMailboxApiError(res.status, parseMailboxRefusal(res.status, body));
      }
      if (isRecord(body) && typeof body.name === 'string') {
        return body.name;
      }
      return '';
    },

    openMailbox: ({ bot, name }) =>
      postMailboxJson('/api/mail/mailboxes/open', name !== undefined ? { bot, name } : { bot }),

    addName: ({ bot, name, note }) =>
      postMailboxJson(
        '/api/mail/mailboxes/add',
        note !== undefined ? { bot, name, note } : { bot, name },
      ),

    changeName: ({ bot, name, note, writes_from }) => {
      const body: Record<string, unknown> = { bot, name };
      if (note !== undefined) body.note = note;
      if (writes_from !== undefined) body.writes_from = writes_from;
      return postMailboxJson('/api/mail/mailboxes/change', body);
    },

    closeMailbox: ({ bot, name }) =>
      postMailboxJson('/api/mail/mailboxes/close', name !== undefined ? { bot, name } : { bot }),
  };
}

export const defaultPartnerMailboxClient = createPartnerMailboxClient();

/**
 * Validates a mailbox name locally while the owner types.
 * Returns `null` for an empty string (caller disables submit without a red error)
 * or for a name that passes local rules and local snapshot collision checks.
 */
export function validateMailboxName(
  rawName: string,
  snapshot: PartnerMailboxesSnapshot | null,
  currentBot: string,
  nowMs: number = Date.now(),
): Extract<
  MailboxRefusal,
  { error: 'name_invalid' | 'name_reserved' | 'name_taken' | 'name_kept' }
> | null {
  if (rawName.length === 0) return null;

  if (/[^a-z0-9-]/.test(rawName)) {
    return { error: 'name_invalid', rule: 'chars' };
  }
  if (rawName.startsWith('-') || rawName.endsWith('-')) {
    return { error: 'name_invalid', rule: 'hyphen' };
  }
  if (rawName.length < MAILBOX_NAME_MIN_LENGTH || rawName.length > MAILBOX_NAME_MAX_LENGTH) {
    return { error: 'name_invalid', rule: 'length' };
  }
  if (RESERVED_MAILBOX_NAMES.has(rawName)) {
    return { error: 'name_reserved' };
  }

  if (snapshot) {
    for (const botEntry of snapshot.bots) {
      for (const entry of botEntry.names) {
        if (entry.name !== rawName) continue;
        if (botEntry.open && entry.closed_at === null) {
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
  }

  return null;
}

/** True when at least one partner on this Avibe currently has an open mailbox. */
export function hasAnyOpenMailbox(snapshot: PartnerMailboxesSnapshot | null): boolean {
  if (!snapshot) return false;
  return snapshot.bots.some((entry) => entry.open);
}

/** True when `bot` is the only partner on this Avibe with an open mailbox. */
export function isLastOpenMailbox(snapshot: PartnerMailboxesSnapshot | null, bot: string): boolean {
  if (!snapshot) return false;
  const openBots = snapshot.bots.filter((entry) => entry.open);
  return openBots.length === 1 && openBots[0].bot === bot;
}

/** Active (non-deleted) names of an open mailbox. */
export function activeMailboxNames(entry: PartnerMailboxBot | null): PartnerMailboxName[] {
  if (!entry || !entry.open) return [];
  return entry.names.filter((item) => item.closed_at === null);
}

/** Removed names that are still within their 30-day restore window for this Bot. */
export function recoverableMailboxNames(
  entry: PartnerMailboxBot | null,
  nowMs: number = Date.now(),
): PartnerMailboxName[] {
  if (!entry || !entry.open) return [];
  return entry.names.filter((item) => {
    if (item.closed_at === null) return false;
    if (!item.back_until) return true;
    const untilMs = Date.parse(item.back_until);
    return !Number.isFinite(untilMs) || untilMs > nowMs;
  });
}

/** True when a closed mailbox has at least one name that comes back on `open {bot}` without a name. */
export function canReopenWithoutName(entry: PartnerMailboxBot | null): boolean {
  if (!entry || entry.open) return false;
  return entry.names.some((item) => item.returns === true);
}

/** The address this Bot writes from (active `writes_from`, falling back to first active name). */
export function primaryMailboxName(entry: PartnerMailboxBot | null): PartnerMailboxName | null {
  const active = activeMailboxNames(entry);
  return active.find((item) => item.writes_from) ?? active[0] ?? null;
}

/** Formats an ISO 8601 UTC timestamp into a short local month/day date for `name_kept`. */
export function formatMailboxHeldUntil(iso: string, language: string): string {
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return iso;
  if (language.toLowerCase().startsWith('zh')) {
    return `${parsed.getMonth() + 1} 月 ${parsed.getDate()} 日`;
  }
  return new Intl.DateTimeFormat('en-US', {
    month: 'short',
    day: 'numeric',
  }).format(parsed);
}

export function formatFullAddress(name: string, avibe: string | null): string {
  return `${name}@${avibe || '…'}`;
}

/** Selects the text content of `element` so the user can copy manually when clipboard fails. */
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
