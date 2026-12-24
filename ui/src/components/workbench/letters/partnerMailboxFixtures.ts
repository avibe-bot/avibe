// Single source of contract-faithful mock responses and stateful fake server
// matching `pages-api.md` ("Mailboxes of partners") to the letter.
// Used by focused tests and design frames while lane M's server endpoints land.
import {
  MAILBOX_NOTE_MAX_LENGTH,
  PartnerMailboxApiError,
  validateMailboxName,
  type MailboxRefusal,
  type PartnerMailboxBot,
  type PartnerMailboxClient,
  type PartnerMailboxesSnapshot,
} from './partnerMailboxApi';

const THIRTY_DAYS_MS = 30 * 24 * 60 * 60 * 1000;

export interface FakePartnerMailboxServerOptions {
  avibe?: string | null;
  registering?: boolean;
  bots?: PartnerMailboxBot[];
  suggestions?: Record<string, string>;
  now?: () => number;
  /** Simulate server-side precondition refusal on `open` (e.g. `not_paired`, `pair_again`, `not_offered`, `allow`, `later`). */
  openRefusal?: MailboxRefusal | null;
  /** Called whenever a mutation succeeds so tests can emit `mail.mailboxes.updated`. */
  onMutated?: () => void;
}

function cloneSnapshot(snapshot: PartnerMailboxesSnapshot): PartnerMailboxesSnapshot {
  return {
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

export function createFakePartnerMailboxServer(options: FakePartnerMailboxServerOptions = {}) {
  const nowFn = options.now ?? (() => Date.parse('2026-12-24T13:30:00Z'));
  let state: PartnerMailboxesSnapshot = cloneSnapshot({
    avibe: options.avibe === undefined ? 'studio' : options.avibe,
    ...(options.registering ? { registering: true } : {}),
    bots: options.bots ?? [],
  });
  let openRefusal: MailboxRefusal | null = options.openRefusal ?? null;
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
    listMailboxes: async () => cloneSnapshot(state),

    suggestName: async (bot: string) => {
      const configured = suggestions.get(bot);
      if (configured !== undefined) return configured;
      const cleaned = bot.toLowerCase().replace(/[^a-z0-9-]/g, '').replace(/^-+|-+$/g, '');
      const base = cleaned.length >= 2 && cleaned !== 'main' ? cleaned : 'partner';
      if (!validateMailboxName(base, state, bot, nowFn())) return base;
      for (let i = 2; i < 100; i += 1) {
        const candidate = `${base}-${i}`;
        if (!validateMailboxName(candidate, state, bot, nowFn())) return candidate;
      }
      return `${base}-mail`;
    },

    openMailbox: async ({ bot, name }) => {
      if (openRefusal) {
        throw new PartnerMailboxApiError(409, openRefusal);
      }
      if (!state.avibe) {
        throw new PartnerMailboxApiError(409, { error: 'not_paired' });
      }
      const nowIso = new Date(nowFn()).toISOString();
      const entry = findOrCreateBot(bot);

      if (name === undefined) {
        // Reopen after a whole close: bring previous names back.
        if (entry.names.length === 0) {
          throw new PartnerMailboxApiError(422, { error: 'name_invalid', rule: 'length' });
        }
        entry.open = true;
        for (const item of entry.names) {
          item.closed_at = null;
          item.back_until = null;
        }
        if (!entry.names.some((item) => item.writes_from)) {
          entry.names[0].writes_from = true;
        }
        options.onMutated?.();
        return cloneBot(entry);
      }

      const violation = validateMailboxName(name, state, bot, nowFn());
      if (violation) {
        const status = violation.error === 'name_invalid' || violation.error === 'name_reserved' ? 422 : 409;
        throw new PartnerMailboxApiError(status, violation);
      }

      entry.open = true;
      const existing = entry.names.find((item) => item.name === name);
      if (existing) {
        existing.closed_at = null;
        existing.back_until = null;
        existing.writes_from = true;
      } else {
        for (const item of entry.names) item.writes_from = false;
        entry.names.push({
          name,
          note: '',
          writes_from: true,
          since: nowIso,
          closed_at: null,
          back_until: null,
        });
      }
      options.onMutated?.();
      return cloneBot(entry);
    },

    addName: async ({ bot, name, note }) => {
      const nowIso = new Date(nowFn()).toISOString();
      const entry = findOrCreateBot(bot);
      if (!entry.open) {
        throw new PartnerMailboxApiError(409, { error: 'later' });
      }
      const existing = entry.names.find((item) => item.name === name);
      if (existing && existing.closed_at !== null) {
        existing.closed_at = null;
        existing.back_until = null;
        if (note !== undefined) existing.note = note.slice(0, MAILBOX_NOTE_MAX_LENGTH);
        options.onMutated?.();
        return cloneBot(entry);
      }

      const violation = validateMailboxName(name, state, bot, nowFn());
      if (violation) {
        const status = violation.error === 'name_invalid' || violation.error === 'name_reserved' ? 422 : 409;
        throw new PartnerMailboxApiError(status, violation);
      }

      // Take over a name whose 30-day hold on another bot has expired.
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
      });
      options.onMutated?.();
      return cloneBot(entry);
    },

    changeName: async ({ bot, name, note, writes_from }) => {
      const entry = state.bots.find((b) => b.bot === bot && b.open);
      const target = entry?.names.find((item) => item.name === name && item.closed_at === null);
      if (!entry || !target) {
        throw new PartnerMailboxApiError(409, { error: 'later' });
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
      const nowMs = nowFn();
      const nowIso = new Date(nowMs).toISOString();
      const backUntilIso = new Date(nowMs + THIRTY_DAYS_MS).toISOString();
      const entry = state.bots.find((b) => b.bot === bot && b.open);
      if (!entry) {
        throw new PartnerMailboxApiError(409, { error: 'later' });
      }

      if (name === undefined) {
        entry.open = false;
        for (const item of entry.names) {
          if (item.closed_at === null) {
            item.closed_at = nowIso;
            item.back_until = backUntilIso;
          }
        }
        options.onMutated?.();
        return cloneBot(entry);
      }

      const active = entry.names.filter((item) => item.closed_at === null);
      const target = active.find((item) => item.name === name);
      if (!target) {
        throw new PartnerMailboxApiError(409, { error: 'later' });
      }
      if (active.length <= 1) {
        throw new PartnerMailboxApiError(409, { error: 'last_name' });
      }
      if (target.writes_from) {
        throw new PartnerMailboxApiError(409, { error: 'writes_from' });
      }
      target.closed_at = nowIso;
      target.back_until = backUntilIso;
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
    avibe: 'studio',
    bots: [],
  } satisfies PartnerMailboxesSnapshot,

  unpaired: {
    avibe: null,
    bots: [],
  } satisfies PartnerMailboxesSnapshot,

  firstOpened: {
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
            used: 0,
          },
        ],
      },
    ],
  } satisfies PartnerMailboxesSnapshot,

  registering: {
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
          },
        ],
      },
    ],
  } satisfies PartnerMailboxesSnapshot,

  multiNames: {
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
            used: 5,
          },
          {
            name: 'hiring',
            note: 'For the careers page',
            writes_from: false,
            since: '2026-12-22T09:00:00Z',
            closed_at: null,
            back_until: null,
            used: 3,
            waiting: 2,
          },
          {
            name: 'old-desk',
            note: '',
            writes_from: false,
            since: '2026-12-10T09:00:00Z',
            closed_at: '2026-12-24T08:00:00Z',
            back_until: '2027-01-23T08:00:00Z',
          },
        ],
      },
    ],
  } satisfies PartnerMailboxesSnapshot,

  closed: {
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
          },
        ],
      },
    ],
  } satisfies PartnerMailboxesSnapshot,
} as const;
