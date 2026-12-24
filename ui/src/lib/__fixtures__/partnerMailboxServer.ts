// Single source of contract-faithful mock responses and stateful fake server
// matching `pages-api.md` ("Mailboxes of partners") to the letter.
// Performs its own independent server-side rule checks (never calling client
// `validateMailboxName`) so tests can exercise real two-device server refusals.
import {
  MAILBOX_NOTE_MAX_LENGTH,
  PartnerMailboxApiError,
  type MailboxRefusal,
  type MailboxUnavailableReason,
  type PartnerMailboxBot,
  type PartnerMailboxClient,
  type PartnerMailboxesSnapshot,
} from '@/components/workbench/letters/partnerMailboxApi';

const THIRTY_DAYS_MS = 30 * 24 * 60 * 60 * 1000;
const SERVER_RESERVED = new Set(['postmaster', 'abuse', 'mailer-daemon', 'noreply']);

export interface FakePartnerMailboxServerOptions {
  available?: boolean;
  reason?: MailboxUnavailableReason;
  avibe?: string | null;
  registering?: boolean;
  bots?: PartnerMailboxBot[];
  suggestions?: Record<string, string>;
  now?: () => number;
  /** Simulate server-side precondition refusal on `open` (e.g. `not_paired`, `pair_again`, `not_offered`, `allow`, `later`). */
  openRefusal?: MailboxRefusal | null;
  /** Optional one-shot or persistent refusal for any POST action (`open`, `add`, `change`, `close`). */
  actionRefusals?: Partial<Record<'open' | 'add' | 'change' | 'close', MailboxRefusal | null>>;
  /** Called whenever a mutation succeeds so tests can emit `mail.mailboxes.updated`. */
  onMutated?: () => void;
}

function cloneSnapshot(snapshot: PartnerMailboxesSnapshot): PartnerMailboxesSnapshot {
  return {
    available: snapshot.available,
    ...(snapshot.reason !== undefined ? { reason: snapshot.reason } : {}),
    avibe: snapshot.avibe,
    ...(snapshot.registering ? { registering: true } : {}),
    bots: snapshot.bots.map((b) => ({
      ...b,
      names: b.names.map((n) => ({ ...n })),
    })),
  };
}

function cloneBot(bot: PartnerMailboxBot): PartnerMailboxBot {
  return {
    ...bot,
    names: bot.names.map((n) => ({ ...n })),
  };
}

/** Independent server-side validation matching lane M's contract rules. */
function checkServerName(
  name: string,
  state: PartnerMailboxesSnapshot,
  bot: string,
  nowMs: number,
): { status: number; refusal: MailboxRefusal } | null {
  if (/[^a-z0-9-]/.test(name)) {
    return { status: 422, refusal: { error: 'name_invalid', rule: 'chars' } };
  }
  if (name.startsWith('-') || name.endsWith('-')) {
    return { status: 422, refusal: { error: 'name_invalid', rule: 'hyphen' } };
  }
  if (name.length < 2 || name.length > 32) {
    return { status: 422, refusal: { error: 'name_invalid', rule: 'length' } };
  }
  if (SERVER_RESERVED.has(name)) {
    return { status: 422, refusal: { error: 'name_reserved' } };
  }
  for (const other of state.bots) {
    for (const item of other.names) {
      if (item.name !== name) continue;
      if (other.open && item.closed_at === null) {
        return { status: 409, refusal: { error: 'name_taken', bot: other.bot } };
      }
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
  let state: PartnerMailboxesSnapshot = cloneSnapshot({
    available,
    ...(options.reason !== undefined ? { reason: options.reason } : {}),
    avibe: !available ? null : (options.avibe === undefined ? 'studio' : options.avibe),
    ...(options.registering ? { registering: true } : {}),
    bots: !available ? [] : (options.bots ?? []),
  });
  let openRefusal: MailboxRefusal | null = options.openRefusal ?? null;
  const actionRefusals: Partial<Record<'open' | 'add' | 'change' | 'close', MailboxRefusal | null>> = {
    ...(options.actionRefusals ?? {}),
  };
  const suggestions = new Map<string, string>(Object.entries(options.suggestions ?? {}));

  const findOrCreateBot = (bot: string): PartnerMailboxBot => {
    let entry = state.bots.find((b) => b.bot === bot);
    if (!entry) {
      entry = { bot, open: false, names: [] };
      state.bots.push(entry);
    }
    return entry;
  };

  const throwIfActionRefused = (action: 'open' | 'add' | 'change' | 'close') => {
    const refusal = actionRefusals[action];
    if (refusal) {
      const status = refusal.error === 'forbidden' ? 403 : 409;
      throw new PartnerMailboxApiError(status, refusal);
    }
  };

  const client: PartnerMailboxClient = {
    listMailboxes: async () => cloneSnapshot(state),

    suggestName: async (bot: string) => {
      if (!state.available) {
        throw new PartnerMailboxApiError(409, { error: state.reason ?? 'not_paired' });
      }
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
      throwIfActionRefused('open');
      if (openRefusal) {
        throw new PartnerMailboxApiError(409, openRefusal);
      }
      if (!state.available) {
        throw new PartnerMailboxApiError(409, { error: state.reason ?? 'not_paired' });
      }
      if (!state.avibe) {
        throw new PartnerMailboxApiError(409, { error: 'not_paired' });
      }
      const nowIso = new Date(nowFn()).toISOString();
      const entry = findOrCreateBot(bot);

      if (name === undefined) {
        const returning = entry.names.filter((item) => item.returns === true);
        if (returning.length === 0) {
          throw new PartnerMailboxApiError(422, { error: 'name_invalid', rule: 'length' });
        }
        entry.open = true;
        for (const item of returning) {
          item.closed_at = null;
          item.back_until = null;
          item.returns = false;
        }
        if (!returning.some((item) => item.writes_from)) {
          returning[0].writes_from = true;
        }
        options.onMutated?.();
        return cloneBot(entry);
      }

      const violation = checkServerName(name, state, bot, nowFn());
      if (violation) {
        throw new PartnerMailboxApiError(violation.status, violation.refusal);
      }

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
        entry.names.push({
          name,
          note: '',
          writes_from: true,
          since: nowIso,
          closed_at: null,
          back_until: null,
          returns: false,
        });
      }
      options.onMutated?.();
      return cloneBot(entry);
    },

    addName: async ({ bot, name, note }) => {
      throwIfActionRefused('add');
      const nowIso = new Date(nowFn()).toISOString();
      const entry = findOrCreateBot(bot);
      if (!entry.open) {
        throw new PartnerMailboxApiError(409, { error: 'changed' });
      }
      const existing = entry.names.find((item) => item.name === name);
      if (existing && existing.closed_at !== null) {
        existing.closed_at = null;
        existing.back_until = null;
        existing.returns = false;
        if (note !== undefined) existing.note = note.slice(0, MAILBOX_NOTE_MAX_LENGTH);
        options.onMutated?.();
        return cloneBot(entry);
      }

      const violation = checkServerName(name, state, bot, nowFn());
      if (violation) {
        throw new PartnerMailboxApiError(violation.status, violation.refusal);
      }

      for (const other of state.bots) {
        if (other.bot === bot) continue;
        other.names = other.names.filter((item) => item.name !== name);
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
      options.onMutated?.();
      return cloneBot(entry);
    },

    changeName: async ({ bot, name, note, writes_from }) => {
      throwIfActionRefused('change');
      const entry = state.bots.find((b) => b.bot === bot && b.open);
      const target = entry?.names.find((item) => item.name === name && item.closed_at === null);
      if (!entry || !target) {
        throw new PartnerMailboxApiError(409, { error: 'changed' });
      }
      if (note !== undefined) {
        target.note = note.slice(0, MAILBOX_NOTE_MAX_LENGTH);
      }
      if (writes_from === true) {
        for (const item of entry.names) {
          item.writes_from = item.name === name && item.closed_at === null;
        }
      } else if (writes_from === false && target.writes_from) {
        throw new PartnerMailboxApiError(409, { error: 'last_name' });
      }
      options.onMutated?.();
      return cloneBot(entry);
    },

    closeMailbox: async ({ bot, name }) => {
      throwIfActionRefused('close');
      const nowMs = nowFn();
      const nowIso = new Date(nowMs).toISOString();
      const backUntilIso = new Date(nowMs + THIRTY_DAYS_MS).toISOString();
      const entry = state.bots.find((b) => b.bot === bot && b.open);
      if (!entry) {
        throw new PartnerMailboxApiError(409, { error: 'changed' });
      }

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
        options.onMutated?.();
        return cloneBot(entry);
      }

      const active = entry.names.filter((item) => item.closed_at === null);
      const target = active.find((item) => item.name === name);
      if (!target) {
        throw new PartnerMailboxApiError(409, { error: 'changed' });
      }
      if (active.length <= 1) {
        throw new PartnerMailboxApiError(409, { error: 'last_name' });
      }
      if (target.writes_from) {
        throw new PartnerMailboxApiError(409, { error: 'writes_from' });
      }
      target.closed_at = nowIso;
      target.back_until = backUntilIso;
      target.returns = false;
      target.writes_from = false;
      options.onMutated?.();
      return cloneBot(entry);
    },
  };

  return {
    client,
    getSnapshot: () => cloneSnapshot(state),
    setSnapshot: (next: PartnerMailboxesSnapshot) => {
      state = cloneSnapshot(next);
    },
    setOpenRefusal: (refusal: MailboxRefusal | null) => {
      openRefusal = refusal;
    },
    setActionRefusal: (action: 'open' | 'add' | 'change' | 'close', refusal: MailboxRefusal | null) => {
      actionRefusals[action] = refusal;
    },
    /**
     * HTTP `Response`-returning handler matching `apiFetch` for tests that
     * exercise the real `partnerMailboxApi.ts` JSON + status parsing boundary.
     */
    handleRequest: async (path: string, init?: RequestInit): Promise<Response | null> => {
      const url = new URL(path, 'http://localhost');
      const method = (init?.method ?? 'GET').toUpperCase();
      const jsonResponse = (body: unknown, status = 200) =>
        new Response(JSON.stringify(body), {
          status,
          headers: {
            'Content-Type': 'application/json',
            'Cache-Control': 'private, no-store',
          },
        });

      const run = async (fn: () => Promise<unknown>): Promise<Response> => {
        try {
          return jsonResponse(await fn(), 200);
        } catch (err) {
          if (err instanceof PartnerMailboxApiError) {
            return jsonResponse(err.refusal, err.status);
          }
          return jsonResponse({ error: 'later' }, 500);
        }
      };

      if (method === 'GET' && url.pathname === '/api/mail/mailboxes') {
        return run(() => client.listMailboxes());
      }
      if (method === 'GET' && url.pathname === '/api/mail/mailboxes/suggest') {
        const bot = url.searchParams.get('bot') ?? '';
        return run(async () => ({ name: await client.suggestName(bot) }));
      }
      if (method === 'POST' && url.pathname.startsWith('/api/mail/mailboxes/')) {
        const action = url.pathname.slice('/api/mail/mailboxes/'.length);
        const body = typeof init?.body === 'string'
          ? (JSON.parse(init.body) as Record<string, unknown>)
          : {};
        if (action === 'open') {
          return run(() =>
            client.openMailbox({
              bot: String(body.bot ?? ''),
              ...(typeof body.name === 'string' ? { name: body.name } : {}),
            }),
          );
        }
        if (action === 'add') {
          return run(() =>
            client.addName({
              bot: String(body.bot ?? ''),
              name: String(body.name ?? ''),
              ...(typeof body.note === 'string' ? { note: body.note } : {}),
            }),
          );
        }
        if (action === 'change') {
          return run(() =>
            client.changeName({
              bot: String(body.bot ?? ''),
              name: String(body.name ?? ''),
              ...(typeof body.note === 'string' ? { note: body.note } : {}),
              ...(typeof body.writes_from === 'boolean' ? { writes_from: body.writes_from } : {}),
            }),
          );
        }
        if (action === 'close') {
          return run(() =>
            client.closeMailbox({
              bot: String(body.bot ?? ''),
              ...(typeof body.name === 'string' ? { name: body.name } : {}),
            }),
          );
        }
      }
      return null;
    },
  };
}

/** Public-safe example fixtures matching the `spec-mailbox.md` scenes (no personal hosts/addresses). */
export const MAILBOX_SCENE_FIXTURES = {
  empty: {
    available: true,
    avibe: 'studio',
    bots: [],
  } satisfies PartnerMailboxesSnapshot,

  unpaired: {
    available: false,
    reason: 'not_paired',
    avibe: null,
    bots: [],
  } satisfies PartnerMailboxesSnapshot,

  pairAgain: {
    available: false,
    reason: 'pair_again',
    avibe: null,
    bots: [],
  } satisfies PartnerMailboxesSnapshot,

  firstOpened: {
    available: true,
    avibe: 'studio',
    bots: [
      {
        bot: 'main',
        open: true,
        sent_open: 2,
        names: [
          {
            name: 'helper',
            note: '',
            writes_from: true,
            since: '2026-12-24T10:00:00Z',
            closed_at: null,
            back_until: null,
            returns: false,
            used: 0,
          },
        ],
      },
    ],
  } satisfies PartnerMailboxesSnapshot,

  registering: {
    available: true,
    avibe: 'studio',
    registering: true,
    bots: [
      {
        bot: 'main',
        open: true,
        names: [
          {
            name: 'helper',
            note: '',
            writes_from: true,
            since: '2026-12-24T13:20:00Z',
            closed_at: null,
            back_until: null,
            returns: false,
          },
        ],
      },
    ],
  } satisfies PartnerMailboxesSnapshot,

  multiNames: {
    available: true,
    avibe: 'studio',
    bots: [
      {
        bot: 'main',
        open: true,
        names: [
          {
            name: 'helper',
            note: '',
            writes_from: true,
            since: '2026-12-20T09:00:00Z',
            closed_at: null,
            back_until: null,
            returns: false,
          },
        ],
      },
      {
        bot: 'product',
        open: true,
        sent_open: 2,
        names: [
          {
            name: 'product',
            note: '',
            writes_from: true,
            since: '2026-12-21T09:00:00Z',
            closed_at: null,
            back_until: null,
            returns: false,
            used: 5,
          },
          {
            name: 'hiring',
            note: 'For the careers page',
            writes_from: false,
            since: '2026-12-22T09:00:00Z',
            closed_at: null,
            back_until: null,
            returns: false,
            used: 3,
          },
          {
            name: 'old-desk',
            note: '',
            writes_from: false,
            since: '2026-12-10T09:00:00Z',
            closed_at: '2026-12-24T08:00:00Z',
            back_until: '2027-01-23T08:00:00Z',
            returns: false,
          },
        ],
      },
    ],
  } satisfies PartnerMailboxesSnapshot,

  longAddress: {
    available: true,
    avibe: 'north-engineering-workstation-cluster-east-01-example-avibe-org',
    bots: [
      {
        bot: 'product',
        open: true,
        names: [
          {
            name: 'customer-onboarding-desk-primary',
            note: 'Long address wraps cleanly in full at 320px width',
            writes_from: true,
            since: '2026-12-21T09:00:00Z',
            closed_at: null,
            back_until: null,
            returns: false,
          },
          {
            name: 'customer-onboarding-desk-archive',
            note: '',
            writes_from: false,
            since: '2026-12-10T09:00:00Z',
            closed_at: '2026-12-24T08:00:00Z',
            back_until: '2027-01-23T08:00:00Z',
            returns: false,
          },
        ],
      },
    ],
  } satisfies PartnerMailboxesSnapshot,

  closed: {
    available: true,
    avibe: 'studio',
    bots: [
      {
        bot: 'product',
        open: false,
        names: [
          {
            name: 'product',
            note: '',
            writes_from: true,
            since: '2026-12-21T09:00:00Z',
            closed_at: '2026-12-24T12:00:00Z',
            back_until: '2027-01-23T12:00:00Z',
            returns: true,
          },
        ],
      },
    ],
  } satisfies PartnerMailboxesSnapshot,
} as const;
