// Contract-faithful fake server and scene fixtures for `/api/mail/mailboxes*`
// built on the shared `createLettersFakeRuntime`. Performs independent server-side
// name validation so tests can exercise real two-device server refusals.
import type { LettersUnavailableReason } from '@/components/workbench/letters/lettersWire';
import {
  MAILBOX_NOTE_MAX_LENGTH,
  PartnerMailboxApiError,
  type MailboxRefusal,
  type PartnerMailboxBot,
  type PartnerMailboxClient,
  type PartnerMailboxesSnapshot,
} from '@/components/workbench/letters/partnerMailboxApi';

import { createLettersFakeRuntime, parseRequestJsonBody } from './lettersFakeServer';

const THIRTY_DAYS_MS = 30 * 24 * 60 * 60 * 1000;
const SERVER_RESERVED = new Set(['abuse', 'admin', 'administrator', 'donotreply', 'hostmaster', 'mailer', 'mailerdaemon', 'noreply', 'postmaster', 'root', 'security', 'webmaster']);

export type FakeMailboxAction = 'list' | 'suggest' | 'open' | 'add' | 'change' | 'close';

export interface FakePartnerMailboxServerOptions {
  available?: boolean;
  reason?: LettersUnavailableReason;
  avibe?: string | null;
  strangers?: boolean;
  outside?: 'open' | 'taken';
  sending?: boolean;
  registering?: boolean;
  waits?: PartnerMailboxesSnapshot['waits'];
  bots?: PartnerMailboxBot[];
  suggestions?: Record<string, string>;
  now?: () => number;
  openRefusal?: MailboxRefusal | null;
  actionRefusals?: Partial<Record<'open' | 'add' | 'change' | 'close', MailboxRefusal | null>>;
  onMutated?: () => void;
}

const cloneSnapshot = (s: PartnerMailboxesSnapshot): PartnerMailboxesSnapshot => ({
  available: s.available,
  ...(s.reason !== undefined ? { reason: s.reason } : {}),
  avibe: s.avibe,
  ...(s.strangers ? { strangers: true } : {}),
  ...(s.outside ? { outside: s.outside } : {}),
  ...(s.sending === undefined ? {} : { sending: s.sending }),
  ...(s.registering ? { registering: true } : {}),
  ...(s.waits ? { waits: s.waits } : {}),
  bots: s.bots.map((b) => ({ ...b, names: b.names.map((n) => ({ ...n })) })),
});

const cloneBot = (b: PartnerMailboxBot): PartnerMailboxBot => ({
  ...b,
  names: b.names.map((n) => ({ ...n })),
});

const statusForRefusal = (r: MailboxRefusal): number =>
  r.error === 'forbidden' ? 403 : r.error === 'name_invalid' || r.error === 'name_reserved' ? 422 : 409;

const makeError = (status: number, refusal: MailboxRefusal) => new PartnerMailboxApiError(status, refusal);

function checkServerName(
  name: string,
  state: PartnerMailboxesSnapshot,
  bot: string,
  nowMs: number,
): { status: number; refusal: MailboxRefusal } | null {
  if (/[^a-z0-9-]/.test(name)) return { status: 422, refusal: { error: 'name_invalid', rule: 'chars' } };
  if (name.startsWith('-') || name.endsWith('-')) return { status: 422, refusal: { error: 'name_invalid', rule: 'hyphen' } };
  if (name.length < 2 || name.length > 32) return { status: 422, refusal: { error: 'name_invalid', rule: 'length' } };
  const bare = name.replaceAll('-', '');
  if (SERVER_RESERVED.has(bare) || bare.includes('avibe')) return { status: 422, refusal: { error: 'name_reserved' } };
  for (const other of state.bots) {
    for (const item of other.names) {
      if (item.name !== name) continue;
      if (other.open && item.closed_at === null) return { status: 409, refusal: { error: 'name_taken', bot: other.bot } };
      if (other.bot !== bot && item.back_until) {
        const untilMs = Date.parse(item.back_until);
        if (Number.isFinite(untilMs) && untilMs > nowMs) {
          return { status: 409, refusal: { error: 'name_kept', bot: other.bot, until: item.back_until } };
        }
      }
    }
  }
  return null;
}

export function createFakePartnerMailboxServer(options: FakePartnerMailboxServerOptions = {}) {
  const nowFn = options.now ?? (() => Date.parse('2026-12-24T13:30:00Z'));
  const available = options.available ?? (options.reason === undefined);
  const rt = createLettersFakeRuntime<FakeMailboxAction, MailboxRefusal>(statusForRefusal, options.onMutated);

  let state: PartnerMailboxesSnapshot = cloneSnapshot({
    available,
    ...(options.reason !== undefined ? { reason: options.reason } : {}),
    avibe: !available ? null : (options.avibe === undefined ? 'studio' : options.avibe),
    ...(options.strangers ? { strangers: true } : {}),
    ...(options.outside ? { outside: options.outside } : {}),
    ...(options.sending === undefined ? {} : { sending: options.sending }),
    ...(options.registering ? { registering: true } : {}),
    ...(options.waits ? { waits: options.waits } : {}),
    bots: !available ? [] : (options.bots ?? []),
  });

  if (options.openRefusal) rt.setRefusal('open', options.openRefusal);
  for (const [k, v] of Object.entries(options.actionRefusals ?? {})) {
    if (v) rt.setRefusal(k as FakeMailboxAction, v);
  }
  const suggestions = new Map<string, string>(Object.entries(options.suggestions ?? {}));

  const findOrCreateBot = (bot: string): PartnerMailboxBot => {
    let entry = state.bots.find((b) => b.bot === bot);
    if (!entry) {
      entry = { bot, open: false, names: [] };
      state.bots.push(entry);
    }
    return entry;
  };

  const client: PartnerMailboxClient = {
    listMailboxes: async () => {
      rt.checkRefusal('list', makeError);
      return cloneSnapshot(state);
    },
    suggestName: async (bot) => {
      rt.checkRefusal('suggest', makeError);
      if (!state.available) throw makeError(409, { error: state.reason ?? 'not_paired' });
      const configured = suggestions.get(bot);
      if (configured !== undefined) return configured;
      const cleaned = bot.toLowerCase().replace(/[^a-z0-9-]/g, '').replace(/^-+|-+$/g, '');
      const base = cleaned.length >= 2 && cleaned !== 'main' ? cleaned : 'partner';
      if (!checkServerName(base, state, bot, nowFn())) return base;
      for (let i = 2; i < 100; i += 1) {
        const candidate = `${base}-${i}`;
        if (!checkServerName(candidate, state, bot, nowFn())) return candidate;
      }
      return `${base}-mail`;
    },
    openMailbox: async ({ bot, name }) => {
      rt.checkRefusal('open', makeError);
      if (!state.available) throw makeError(409, { error: state.reason ?? 'not_paired' });
      if (!state.avibe) throw makeError(409, { error: 'not_paired' });
      const nowIso = new Date(nowFn()).toISOString();
      const entry = findOrCreateBot(bot);
      if (entry.open) throw makeError(409, { error: 'changed' });

      if (name === undefined) {
        const returning = entry.names.filter((item) => item.returns === true);
        if (returning.length === 0) throw makeError(422, { error: 'name_invalid', rule: 'length' });
        entry.open = true;
        for (const item of returning) {
          item.closed_at = null;
          item.back_until = null;
          item.returns = false;
        }
        if (!returning.some((item) => item.writes_from)) returning[0].writes_from = true;
        rt.emitMutated();
        return cloneBot(entry);
      }

      const violation = checkServerName(name, state, bot, nowFn());
      if (violation) throw makeError(violation.status, violation.refusal);
      entry.open = true;
      const existing = entry.names.find((item) => item.name === name);
      if (existing) {
        existing.closed_at = null;
        existing.back_until = null;
        existing.returns = false;
        existing.writes_from = true;
      } else {
        for (const item of entry.names) {
          item.writes_from = false;
          item.returns = false;
        }
        entry.names.push({ name, note: '', writes_from: true, since: nowIso, closed_at: null, back_until: null, returns: false });
      }
      rt.emitMutated();
      return cloneBot(entry);
    },
    addName: async ({ bot, name, note }) => {
      rt.checkRefusal('add', makeError);
      const nowIso = new Date(nowFn()).toISOString();
      const entry = findOrCreateBot(bot);
      if (!entry.open) throw makeError(409, { error: 'changed' });
      const existing = entry.names.find((item) => item.name === name);
      if (existing && existing.closed_at !== null) {
        existing.closed_at = null;
        existing.back_until = null;
        existing.returns = false;
        if (note !== undefined) existing.note = note.slice(0, MAILBOX_NOTE_MAX_LENGTH);
        rt.emitMutated();
        return cloneBot(entry);
      }
      const violation = checkServerName(name, state, bot, nowFn());
      if (violation) throw makeError(violation.status, violation.refusal);
      for (const other of state.bots) {
        if (other.bot !== bot) other.names = other.names.filter((item) => item.name !== name);
      }
      entry.names.push({
        name,
        note: (note ?? '').slice(0, MAILBOX_NOTE_MAX_LENGTH),
        writes_from: entry.names.every((item) => item.closed_at !== null || !item.writes_from),
        since: nowIso,
        closed_at: null,
        back_until: null,
        returns: false,
      });
      rt.emitMutated();
      return cloneBot(entry);
    },
    changeName: async ({ bot, name, note, writes_from }) => {
      rt.checkRefusal('change', makeError);
      const entry = state.bots.find((b) => b.bot === bot && b.open);
      const target = entry?.names.find((item) => item.name === name && item.closed_at === null);
      if (!entry || !target) throw makeError(409, { error: 'changed' });
      if (note !== undefined) target.note = note.slice(0, MAILBOX_NOTE_MAX_LENGTH);
      if (writes_from === true) {
        for (const item of entry.names) item.writes_from = item.name === name && item.closed_at === null;
      } else if (writes_from === false && target.writes_from) {
        throw makeError(409, { error: 'last_name' });
      }
      rt.emitMutated();
      return cloneBot(entry);
    },
    closeMailbox: async ({ bot, name }) => {
      rt.checkRefusal('close', makeError);
      const nowMs = nowFn();
      const nowIso = new Date(nowMs).toISOString();
      const backUntilIso = new Date(nowMs + THIRTY_DAYS_MS).toISOString();
      const entry = state.bots.find((b) => b.bot === bot && b.open);
      if (!entry) throw makeError(409, { error: 'changed' });
      if (name === undefined) {
        entry.open = false;
        for (const item of entry.names) {
          if (item.closed_at === null) {
            item.closed_at = nowIso;
            item.back_until = backUntilIso;
            item.returns = true;
          } else {
            item.returns = false;
          }
        }
        rt.emitMutated();
        return cloneBot(entry);
      }
      const active = entry.names.filter((item) => item.closed_at === null);
      const target = active.find((item) => item.name === name);
      if (!target) throw makeError(409, { error: 'changed' });
      if (active.length <= 1) throw makeError(409, { error: 'last_name' });
      if (target.writes_from) throw makeError(409, { error: 'writes_from' });
      target.closed_at = nowIso;
      target.back_until = backUntilIso;
      target.returns = false;
      target.writes_from = false;
      rt.emitMutated();
      return cloneBot(entry);
    },
  };

  const handleRequest = async (path: string, init?: RequestInit): Promise<Response | null> => {
    const url = new URL(path, 'http://localhost');
    const method = (init?.method ?? 'GET').toUpperCase();
    if (method === 'GET' && url.pathname === '/api/mail/mailboxes') {
      return rt.execute('list', () => client.listMailboxes(), { holdAfterCompute: true });
    }
    if (method === 'GET' && url.pathname === '/api/mail/mailboxes/suggest') {
      const bot = url.searchParams.get('bot') ?? '';
      return rt.execute('suggest', async () => ({ name: await client.suggestName(bot) }), { holdAfterCompute: true });
    }
    if (method === 'POST' && url.pathname.startsWith('/api/mail/mailboxes/')) {
      const action = url.pathname.slice('/api/mail/mailboxes/'.length);
      const body = parseRequestJsonBody(init);
      const bot = String(body.bot ?? '');
      if (action === 'open') return rt.execute('open', () => client.openMailbox({ bot, ...(typeof body.name === 'string' ? { name: body.name } : {}) }));
      if (action === 'add') return rt.execute('add', () => client.addName({ bot, name: String(body.name ?? ''), ...(typeof body.note === 'string' ? { note: body.note } : {}) }));
      if (action === 'change') {
        return rt.execute('change', () => client.changeName({
          bot,
          name: String(body.name ?? ''),
          ...(typeof body.note === 'string' ? { note: body.note } : {}),
          ...(typeof body.writes_from === 'boolean' ? { writes_from: body.writes_from } : {}),
        }));
      }
      if (action === 'close') return rt.execute('close', () => client.closeMailbox({ bot, ...(typeof body.name === 'string' ? { name: body.name } : {}) }));
    }
    return null;
  };

  return {
    client,
    handleRequest,
    getSnapshot: () => cloneSnapshot(state),
    setSnapshot: (next: PartnerMailboxesSnapshot) => { state = cloneSnapshot(next); },
    setOpenRefusal: (refusal: MailboxRefusal | null) => rt.setRefusal('open', refusal),
    setActionRefusal: (action: FakeMailboxAction, refusal: MailboxRefusal | null) => rt.setRefusal(action, refusal),
    queueRefusal: rt.queueRefusal,
    queueBroken200: rt.queueBroken200,
    setDelay: rt.setDelay,
    pauseNext: rt.pauseNext,
    subscribe: rt.subscribe,
  };
}

export const MAILBOX_SCENE_FIXTURES = {
  empty: { available: true, avibe: 'studio', bots: [] } satisfies PartnerMailboxesSnapshot,
  unpaired: { available: false, reason: 'not_paired', avibe: null, bots: [] } satisfies PartnerMailboxesSnapshot,
  pairAgain: { available: false, reason: 'pair_again', avibe: null, bots: [] } satisfies PartnerMailboxesSnapshot,
  firstOpened: {
    available: true,
    avibe: 'studio',
    bots: [{
      bot: 'main', open: true, sent_open: 2,
      names: [{ name: 'helper', note: '', writes_from: true, since: '2026-12-24T10:00:00Z', closed_at: null, back_until: null, returns: false, used: 0 }],
    }],
  } satisfies PartnerMailboxesSnapshot,
  registering: {
    available: true,
    avibe: 'studio',
    registering: true,
    bots: [{
      bot: 'main', open: true,
      names: [{ name: 'helper', note: '', writes_from: true, since: '2026-12-24T13:20:00Z', closed_at: null, back_until: null, returns: false }],
    }],
  } satisfies PartnerMailboxesSnapshot,
  multiNames: {
    available: true,
    avibe: 'studio',
    bots: [
      {
        bot: 'main', open: true,
        names: [{ name: 'helper', note: '', writes_from: true, since: '2026-12-20T09:00:00Z', closed_at: null, back_until: null, returns: false }],
      },
      {
        bot: 'product', open: true, sent_open: 2,
        names: [
          { name: 'product', note: '', writes_from: true, since: '2026-12-21T09:00:00Z', closed_at: null, back_until: null, returns: false, used: 5 },
          { name: 'hiring', note: 'For the careers page', writes_from: false, since: '2026-12-22T09:00:00Z', closed_at: null, back_until: null, returns: false, used: 3 },
          { name: 'old-desk', note: '', writes_from: false, since: '2026-12-10T09:00:00Z', closed_at: '2026-12-24T08:00:00Z', back_until: '2027-01-23T08:00:00Z', returns: false },
        ],
      },
    ],
  } satisfies PartnerMailboxesSnapshot,
  longAddress: {
    available: true,
    avibe: 'north-engineering-workstation-cluster-east-01-example-avibe-org',
    bots: [{
      bot: 'product', open: true,
      names: [
        { name: 'customer-onboarding-desk-primary', note: 'Long address wraps cleanly in full at 320px width', writes_from: true, since: '2026-12-21T09:00:00Z', closed_at: null, back_until: null, returns: false },
        { name: 'customer-onboarding-desk-archive', note: '', writes_from: false, since: '2026-12-10T09:00:00Z', closed_at: '2026-12-24T08:00:00Z', back_until: '2027-01-23T08:00:00Z', returns: false },
      ],
    }],
  } satisfies PartnerMailboxesSnapshot,
  closed: {
    available: true,
    avibe: 'studio',
    bots: [{
      bot: 'product', open: false,
      names: [{ name: 'product', note: '', writes_from: true, since: '2026-12-21T09:00:00Z', closed_at: '2026-12-24T12:00:00Z', back_until: '2027-01-23T12:00:00Z', returns: true }],
    }],
  } satisfies PartnerMailboxesSnapshot,
} as const;
