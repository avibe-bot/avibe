// Contract-faithful fake server and scene fixtures for `/api/mail/friends*`
// matching `pages-api.md` ("Friends") to the letter.
// Supports every state and refusal, two windows acting concurrently, slow/held
// answers, failing/broken-200 answers, and one-call design-frame API fixtures.
import {
  FriendsApiError,
  type FriendProposalAnswer,
  type FriendRequestAnswer,
  type FriendsAnswerOutcome,
  type FriendsClient,
  type FriendsCountSnapshot,
  type FriendsRefusal,
  type FriendsSnapshot,
  type LetterFriend,
  type LetterFriendProposal,
  type LetterIncomingRequest,
  type LetterSentRequest,
} from '@/components/workbench/letters/friendsApi';
import type { LettersUnavailableReason } from '@/components/workbench/letters/lettersRefresh';

export type FakeFriendsAction =
  | 'list'
  | 'count'
  | 'add'
  | 'answer'
  | 'withdraw'
  | 'again'
  | 'remove';

export interface FakeFriendsServerState {
  available: boolean;
  reason?: LettersUnavailableReason;
  cannot_check: boolean;
  friends: LetterFriend[];
  requests: LetterIncomingRequest[];
  proposals: LetterFriendProposal[];
  sent: LetterSentRequest[];
}

export interface FakeFriendsServerOptions {
  /** Initial snapshot (defaults to empty available state). */
  initial?: Partial<FakeFriendsServerState>;
  /** Name of this Avibe (used to refuse `self` addresses). Default `'studio'`. */
  selfAvibe?: string;
  /** Whether at least one local partner has an open mailbox (false -> `no_own_mailbox`). Default `true`. */
  hasOwnMailbox?: boolean;
  /** Avibe names treated as unknown on `add`/`again`/proposal `agree` -> `unknown_avibe`. */
  unknownAvibes?: readonly string[];
  /** Addresses (or Avibe names) whose key changed on a given ISO date -> 409 `confirm { key_changed_on }`. */
  keyChangedByTarget?: Record<string, string>;
  /** Clock provider for generated timestamps. */
  now?: () => number;
  /** Called whenever a mutation commits so multi-window harnesses can emit `mail.friends.updated`. */
  onMutated?: () => void;
}

export interface HeldRequestHandle {
  /** Resolves once the paused request actually enters the fake server. */
  entered: Promise<void>;
  /** Releases the held request so it executes and answers. */
  release: () => void;
}

const NAME_PART_RE = /^[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?$/;
const AVIBE_PART_RE = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/;

function splitAddress(raw: string): { name: string; avibe: string } | null {
  const trimmed = raw.trim();
  const at = trimmed.indexOf('@');
  if (at <= 0 || at !== trimmed.lastIndexOf('@')) return null;
  const name = trimmed.slice(0, at);
  const avibe = trimmed.slice(at + 1);
  if (!NAME_PART_RE.test(name) || !AVIBE_PART_RE.test(avibe)) return null;
  return { name, avibe };
}

function cloneState(state: FakeFriendsServerState): FakeFriendsServerState {
  return {
    available: state.available,
    ...(state.reason !== undefined ? { reason: state.reason } : {}),
    cannot_check: state.cannot_check,
    friends: state.friends.map((f) => ({
      ...f,
      added_by: { ...f.added_by },
      key_changed: f.key_changed ? { ...f.key_changed } : null,
    })),
    requests: state.requests.map((r) => ({
      ...r,
      warning: r.warning ? { ...r.warning } : null,
    })),
    proposals: state.proposals.map((p) => ({ ...p })),
    sent: state.sent.map((s) => ({
      ...s,
      by: { ...s.by },
    })),
  };
}

function toFriendsSnapshot(state: FakeFriendsServerState): FriendsSnapshot {
  const copy = cloneState(state);
  if (!copy.available) {
    return {
      available: false,
      ...(copy.reason !== undefined ? { reason: copy.reason } : {}),
      cannot_check: false,
      friends: [],
      requests: [],
      proposals: [],
      sent: [],
    };
  }
  return copy;
}

function toCountSnapshot(state: FakeFriendsServerState): FriendsCountSnapshot {
  if (!state.available) {
    return {
      available: false,
      ...(state.reason !== undefined ? { reason: state.reason } : {}),
      waiting: 0,
    };
  }
  return {
    available: true,
    waiting: state.requests.length + state.proposals.length,
  };
}

function statusForRefusal(refusal: FriendsRefusal): number {
  switch (refusal.error) {
    case 'forbidden':
      return 403;
    case 'invalid_address':
    case 'self':
      return 422;
    case 'later':
      return 503;
    default:
      return 409;
  }
}

export function createFakeFriendsServer(options: FakeFriendsServerOptions = {}) {
  const nowFn = options.now ?? (() => Date.parse('2026-12-24T15:00:00Z'));
  let selfAvibe = options.selfAvibe ?? 'studio';
  let hasOwnMailbox = options.hasOwnMailbox ?? true;
  let seq = 1;

  const unknownAvibes = new Set<string>(options.unknownAvibes ?? []);
  const keyChangedByTarget = new Map<string, string>(Object.entries(options.keyChangedByTarget ?? {}));
  const listeners = new Set<() => void>();
  if (options.onMutated) listeners.add(options.onMutated);

  let state: FakeFriendsServerState = cloneState({
    available: options.initial?.available ?? (options.initial?.reason === undefined),
    ...(options.initial?.reason !== undefined ? { reason: options.initial.reason } : {}),
    cannot_check: options.initial?.cannot_check ?? false,
    friends: options.initial?.friends ?? [],
    requests: options.initial?.requests ?? [],
    proposals: options.initial?.proposals ?? [],
    sent: options.initial?.sent ?? [],
  });

  const persistentRefusals = new Map<FakeFriendsAction, FriendsRefusal>();
  const queuedRefusals = new Map<FakeFriendsAction, FriendsRefusal[]>();
  const broken200Queue = new Map<FakeFriendsAction, string[]>();
  const delays = new Map<FakeFriendsAction, number>();
  const heldGates = new Map<
    FakeFriendsAction,
    Array<{ resolveEntered: () => void; gate: Promise<void> }>
  >();

  const emitMutated = () => {
    for (const listener of listeners) listener();
  };

  const waitGateAndDelay = async (action: FakeFriendsAction): Promise<void> => {
    const heldList = heldGates.get(action);
    if (heldList && heldList.length > 0) {
      const next = heldList.shift()!;
      next.resolveEntered();
      await next.gate;
    }
    const ms = delays.get(action) ?? 0;
    if (ms > 0) {
      await new Promise((resolve) => setTimeout(resolve, ms));
    }
  };

  const takeRefusal = (action: FakeFriendsAction): FriendsRefusal | null => {
    const queued = queuedRefusals.get(action);
    if (queued && queued.length > 0) {
      return queued.shift()!;
    }
    return persistentRefusals.get(action) ?? null;
  };

  const checkRefusal = (action: FakeFriendsAction): void => {
    const refusal = takeRefusal(action);
    if (refusal) {
      throw new FriendsApiError(statusForRefusal(refusal), refusal);
    }
  };

  const sendRequestPreconditions = (
    address: string,
    confirmed: boolean,
    opts?: { allowResendId?: string },
  ): { avibe: string; normalizedAddress: string } => {
    const parsed = splitAddress(address);
    if (!parsed) {
      throw new FriendsApiError(422, { error: 'invalid_address' });
    }
    const normalizedAddress = `${parsed.name}@${parsed.avibe}`;
    if (parsed.avibe === selfAvibe) {
      throw new FriendsApiError(422, { error: 'self' });
    }
    if (!hasOwnMailbox) {
      throw new FriendsApiError(409, { error: 'no_own_mailbox' });
    }
    if (!state.available) {
      const reason = state.reason ?? 'not_paired';
      throw new FriendsApiError(statusForRefusal({ error: reason }), { error: reason });
    }
    if (unknownAvibes.has(parsed.avibe)) {
      throw new FriendsApiError(409, { error: 'unknown_avibe' });
    }
    if (state.friends.some((f) => f.avibe === parsed.avibe && f.state !== 'stopped')) {
      throw new FriendsApiError(409, { error: 'already_friend' });
    }
    if (
      state.sent.some(
        (s) =>
          s.id !== opts?.allowResendId
          && s.address === normalizedAddress
          && s.state !== 'no_answer',
      )
    ) {
      throw new FriendsApiError(409, { error: 'already_asked' });
    }
    const keyChangedOn =
      keyChangedByTarget.get(normalizedAddress) ?? keyChangedByTarget.get(parsed.avibe) ?? null;
    if (keyChangedOn && !confirmed) {
      throw new FriendsApiError(409, { error: 'confirm', key_changed_on: keyChangedOn });
    }
    return { avibe: parsed.avibe, normalizedAddress };
  };

  const client: FriendsClient = {
    getCount: async () => {
      await waitGateAndDelay('count');
      checkRefusal('count');
      return toCountSnapshot(state);
    },

    getFriends: async () => {
      await waitGateAndDelay('list');
      checkRefusal('list');
      return toFriendsSnapshot(state);
    },

    addFriend: async ({ address, note, confirmed = false }) => {
      await waitGateAndDelay('add');
      checkRefusal('add');
      const { avibe, normalizedAddress } = sendRequestPreconditions(address, confirmed);
      const entry: LetterSentRequest = {
        id: `sent_${seq++}`,
        avibe,
        address: normalizedAddress,
        note: note ?? '',
        at: new Date(nowFn()).toISOString(),
        by: { kind: 'owner', bot: null },
        state: state.cannot_check ? 'held_back' : 'waiting',
      };
      state.sent = [entry, ...state.sent];
      emitMutated();
      return { ...entry, by: { ...entry.by } };
    },

    answerRequest: async ({ id, answer }) => {
      await waitGateAndDelay('answer');
      checkRefusal('answer');
      const index = state.requests.findIndex((r) => r.id === id);
      if (index === -1) {
        throw new FriendsApiError(409, { error: 'changed' });
      }
      const req = state.requests[index];
      if (answer === 'dismiss') {
        state.requests = state.requests.filter((r) => r.id !== id);
        emitMutated();
        return { kind: 'empty' };
      }
      if (!hasOwnMailbox) {
        throw new FriendsApiError(409, { error: 'no_own_mailbox' });
      }
      if (!state.available) {
        const reason = state.reason ?? 'later';
        throw new FriendsApiError(statusForRefusal({ error: reason }), { error: reason });
      }
      state.requests = state.requests.filter((r) => r.id !== id);
      const friend: LetterFriend = {
        id: `fr_${seq++}`,
        avibe: req.avibe,
        address: req.address,
        name: null,
        since: new Date(nowFn()).toISOString(),
        added_by: { kind: 'owner', bot: null },
        state: 'friend',
        key_changed: null,
        same_owner_claim: req.same_owner_claim,
      };
      state.friends = [friend, ...state.friends];
      emitMutated();
      return { kind: 'friend', entry: { ...friend, added_by: { ...friend.added_by } } };
    },

    answerProposal: async ({ id, answer, confirmed = false }) => {
      await waitGateAndDelay('answer');
      checkRefusal('answer');
      const index = state.proposals.findIndex((p) => p.id === id);
      if (index === -1) {
        throw new FriendsApiError(409, { error: 'changed' });
      }
      const prop = state.proposals[index];
      if (answer === 'decline') {
        state.proposals = state.proposals.filter((p) => p.id !== id);
        emitMutated();
        return { kind: 'empty' };
      }
      const { avibe, normalizedAddress } = sendRequestPreconditions(prop.address, confirmed);
      state.proposals = state.proposals.filter((p) => p.id !== id);
      const sentEntry: LetterSentRequest = {
        id: `sent_${seq++}`,
        avibe,
        address: normalizedAddress,
        note: prop.reason,
        at: new Date(nowFn()).toISOString(),
        by: { kind: 'bot', bot: prop.bot },
        state: state.cannot_check ? 'held_back' : 'waiting',
      };
      state.sent = [sentEntry, ...state.sent];
      emitMutated();
      return { kind: 'sent', entry: { ...sentEntry, by: { ...sentEntry.by } } };
    },

    withdrawSent: async (id: string) => {
      await waitGateAndDelay('withdraw');
      checkRefusal('withdraw');
      if (!state.sent.some((s) => s.id === id)) {
        throw new FriendsApiError(409, { error: 'changed' });
      }
      state.sent = state.sent.filter((s) => s.id !== id);
      emitMutated();
    },

    againSent: async ({ id, confirmed = false }) => {
      await waitGateAndDelay('again');
      checkRefusal('again');
      const existing = state.sent.find((s) => s.id === id);
      if (!existing) {
        throw new FriendsApiError(409, { error: 'changed' });
      }
      sendRequestPreconditions(existing.address, confirmed, { allowResendId: id });
      const updated: LetterSentRequest = {
        ...existing,
        by: { ...existing.by },
        at: new Date(nowFn()).toISOString(),
        state: state.cannot_check ? 'held_back' : 'waiting',
      };
      state.sent = state.sent.map((s) => (s.id === id ? updated : s));
      emitMutated();
      return { ...updated, by: { ...updated.by } };
    },

    removeFriend: async (id: string) => {
      await waitGateAndDelay('remove');
      checkRefusal('remove');
      // `remove` works at once and without avibe.bot (even if `cannot_check` is true).
      if (!state.friends.some((f) => f.id === id)) {
        throw new FriendsApiError(409, { error: 'changed' });
      }
      state.friends = state.friends.filter((f) => f.id !== id);
      emitMutated();
    },
  };

  const jsonResponse = (body: unknown, status = 200) =>
    new Response(JSON.stringify(body), {
      status,
      headers: {
        'Content-Type': 'application/json',
        'Cache-Control': 'private, no-store',
      },
    });

  const handleRequest = async (path: string, init?: RequestInit): Promise<Response | null> => {
    const url = new URL(path, 'http://localhost');
    const method = (init?.method ?? 'GET').toUpperCase();

    const execute = async (
      action: FakeFriendsAction,
      fn: () => Promise<unknown>,
    ): Promise<Response> => {
      const brokenList = broken200Queue.get(action);
      if (brokenList && brokenList.length > 0) {
        await waitGateAndDelay(action);
        const rawBody = brokenList.shift()!;
        return new Response(rawBody, {
          status: 200,
          headers: { 'Content-Type': 'application/json', 'Cache-Control': 'private, no-store' },
        });
      }
      try {
        return jsonResponse(await fn(), 200);
      } catch (err) {
        if (err instanceof FriendsApiError) {
          return jsonResponse(err.refusal, err.status);
        }
        return jsonResponse({ error: 'later' }, 503);
      }
    };

    if (method === 'GET' && url.pathname === '/api/mail/friends/count') {
      return execute('count', () => client.getCount());
    }
    if (method === 'GET' && url.pathname === '/api/mail/friends') {
      return execute('list', () => client.getFriends());
    }
    if (method === 'POST' && url.pathname.startsWith('/api/mail/friends/')) {
      const action = url.pathname.slice('/api/mail/friends/'.length);
      const body =
        typeof init?.body === 'string'
          ? (JSON.parse(init.body) as Record<string, unknown>)
          : {};

      if (action === 'add') {
        return execute('add', () =>
          client.addFriend({
            address: String(body.address ?? ''),
            ...(typeof body.note === 'string' ? { note: body.note } : {}),
            ...(body.confirmed === true ? { confirmed: true } : {}),
          }),
        );
      }
      if (action === 'answer') {
        const id = String(body.id ?? '');
        const answer = String(body.answer ?? '');
        return execute('answer', async () => {
          let outcome: FriendsAnswerOutcome;
          if (state.proposals.some((p) => p.id === id) || answer === 'decline') {
            outcome = await client.answerProposal({
              id,
              answer: answer as FriendProposalAnswer,
              ...(body.confirmed === true ? { confirmed: true } : {}),
            });
          } else {
            outcome = await client.answerRequest({
              id,
              answer: answer as FriendRequestAnswer,
            });
          }
          if (outcome.kind === 'friend') return outcome.entry;
          if (outcome.kind === 'sent') return outcome.entry;
          return {};
        });
      }
      if (action === 'withdraw') {
        return execute('withdraw', async () => {
          await client.withdrawSent(String(body.id ?? ''));
          return {};
        });
      }
      if (action === 'again') {
        return execute('again', () =>
          client.againSent({
            id: String(body.id ?? ''),
            ...(body.confirmed === true ? { confirmed: true } : {}),
          }),
        );
      }
      if (action === 'remove') {
        return execute('remove', async () => {
          await client.removeFriend(String(body.id ?? ''));
          return {};
        });
      }
    }
    return null;
  };

  return {
    client,
    handleRequest,
    getState: () => cloneState(state),
    setState: (patch: Partial<FakeFriendsServerState>, opts?: { notify?: boolean }) => {
      state = cloneState({
        ...state,
        ...patch,
      });
      if (opts?.notify) emitMutated();
    },
    setAvailable: (
      available: boolean,
      reason?: LettersUnavailableReason,
      opts?: { notify?: boolean },
    ) => {
      state = cloneState({
        ...state,
        available,
        ...(available ? { reason: undefined } : { reason }),
      });
      if (opts?.notify) emitMutated();
    },
    setCannotCheck: (cannotCheck: boolean, opts?: { notify?: boolean }) => {
      state.cannot_check = cannotCheck;
      if (opts?.notify) emitMutated();
    },
    setOwnMailboxOpen: (open: boolean) => {
      hasOwnMailbox = open;
    },
    setSelfAvibe: (avibe: string) => {
      selfAvibe = avibe;
    },
    setKeyChangedOn: (target: string, date: string | null) => {
      if (date === null) keyChangedByTarget.delete(target);
      else keyChangedByTarget.set(target, date);
    },
    setUnknownAvibe: (avibe: string, unknown: boolean) => {
      if (unknown) unknownAvibes.add(avibe);
      else unknownAvibes.delete(avibe);
    },
    setRefusal: (action: FakeFriendsAction, refusal: FriendsRefusal | null) => {
      if (refusal === null) persistentRefusals.delete(action);
      else persistentRefusals.set(action, refusal);
    },
    queueRefusal: (action: FakeFriendsAction, refusal: FriendsRefusal) => {
      const list = queuedRefusals.get(action) ?? [];
      list.push(refusal);
      queuedRefusals.set(action, list);
    },
    queueBroken200: (action: FakeFriendsAction, rawBody = 'truncated-not-json') => {
      const list = broken200Queue.get(action) ?? [];
      list.push(rawBody);
      broken200Queue.set(action, list);
    },
    setDelay: (action: FakeFriendsAction, ms: number) => {
      if (ms <= 0) delays.delete(action);
      else delays.set(action, ms);
    },
    pauseNext: (action: FakeFriendsAction): HeldRequestHandle => {
      let resolveEntered!: () => void;
      const entered = new Promise<void>((resolve) => {
        resolveEntered = resolve;
      });
      let release!: () => void;
      const gate = new Promise<void>((resolve) => {
        release = resolve;
      });
      const list = heldGates.get(action) ?? [];
      list.push({ resolveEntered, gate });
      heldGates.set(action, list);
      return { entered, release };
    },
    subscribe: (listener: () => void): (() => void) => {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    /** Returns ready-to-drop API responses for `WorkbenchFixtures['api']` in design frames. */
    toDesignApiFixtures: (): Record<string, unknown> => ({
      '/api/mail/friends': toFriendsSnapshot(state),
      '/api/mail/friends/count': toCountSnapshot(state),
    }),
  };
}

/** Public-safe scene snapshots matching `pages-api.md` ("Friends") for tests and design frames. */
export const FRIENDS_SCENE_FIXTURES = {
  empty: {
    available: true,
    cannot_check: false,
    friends: [],
    requests: [],
    proposals: [],
    sent: [],
  } satisfies FriendsSnapshot,

  unpaired: {
    available: false,
    reason: 'not_paired',
    cannot_check: false,
    friends: [],
    requests: [],
    proposals: [],
    sent: [],
  } satisfies FriendsSnapshot,

  pairAgain: {
    available: false,
    reason: 'pair_again',
    cannot_check: false,
    friends: [],
    requests: [],
    proposals: [],
    sent: [],
  } satisfies FriendsSnapshot,

  notOffered: {
    available: false,
    reason: 'not_offered',
    cannot_check: false,
    friends: [],
    requests: [],
    proposals: [],
    sent: [],
  } satisfies FriendsSnapshot,

  later: {
    available: false,
    reason: 'later',
    cannot_check: false,
    friends: [],
    requests: [],
    proposals: [],
    sent: [],
  } satisfies FriendsSnapshot,

  waitingRequestsAndProposal: {
    available: true,
    cannot_check: false,
    friends: [
      {
        id: 'fr_existing_1',
        avibe: 'harbor',
        address: 'ops@harbor',
        name: null,
        since: '2026-12-10T09:00:00Z',
        added_by: { kind: 'owner', bot: null },
        state: 'friend',
        key_changed: null,
        same_owner_claim: false,
      },
    ],
    requests: [
      {
        id: 'req_1',
        avibe: 'nimbus',
        address: 'books@nimbus',
        name: 'Nimbus Billing',
        wants: 'money',
        note: 'We are Nimbus and want to send monthly statements directly.',
        at: '2026-12-24T13:00:00Z',
        same_owner_claim: false,
        warning: null,
        key_changed_on: null,
      },
      {
        id: 'req_2',
        avibe: 'north',
        address: 'ops@north',
        name: 'Harbor Ops',
        wants: 'main',
        note: 'Moved to a new machine.',
        at: '2026-12-23T18:00:00Z',
        same_owner_claim: true,
        warning: { kind: 'other_avibe', friend: 'ops@harbor' },
        key_changed_on: '2026-12-23T12:00:00Z',
      },
    ],
    proposals: [
      {
        id: 'prop_1',
        bot: 'product',
        address: 'desk@atlas',
        reason: 'Atlas support handles our after-sales tickets directly.',
        at: '2026-12-24T14:15:00Z',
        session: 'ses_product',
      },
    ],
    sent: [],
  } satisfies FriendsSnapshot,

  sentStates: {
    available: true,
    cannot_check: false,
    friends: [],
    requests: [],
    proposals: [],
    sent: [
      {
        id: 'sent_waiting',
        avibe: 'atlas',
        address: 'desk@atlas',
        note: 'Following up on after-sales tickets.',
        at: '2026-12-24T14:20:00Z',
        by: { kind: 'bot', bot: 'product' },
        state: 'waiting',
      },
      {
        id: 'sent_no_answer',
        avibe: 'meadow',
        address: 'hello@meadow',
        note: 'Checking in for Q1 planning.',
        at: '2026-11-20T10:00:00Z',
        by: { kind: 'owner', bot: null },
        state: 'no_answer',
      },
      {
        id: 'sent_held_back',
        avibe: 'cedar',
        address: 'team@cedar',
        note: '',
        at: '2026-12-24T14:40:00Z',
        by: { kind: 'owner', bot: null },
        state: 'held_back',
      },
    ],
  } satisfies FriendsSnapshot,

  friendStates: {
    available: true,
    cannot_check: false,
    friends: [
      {
        id: 'fr_active',
        avibe: 'nimbus',
        address: 'books@nimbus',
        name: null,
        since: '2026-12-12T08:00:00Z',
        added_by: { kind: 'owner', bot: null },
        state: 'friend',
        key_changed: null,
        same_owner_claim: false,
      },
      {
        id: 'fr_paused',
        avibe: 'atlas',
        address: 'desk@atlas',
        name: null,
        since: '2026-12-01T08:00:00Z',
        added_by: { kind: 'bot', bot: 'product' },
        state: 'paused',
        key_changed: {
          on: '2026-12-24T09:00:00Z',
          ask_at: '2026-12-25T09:00:00Z',
        },
        same_owner_claim: false,
      },
      {
        id: 'fr_stopped',
        avibe: 'oldlab',
        address: 'helper@oldlab',
        name: null,
        since: '2026-11-15T08:00:00Z',
        added_by: { kind: 'owner', bot: null },
        state: 'stopped',
        key_changed: null,
        same_owner_claim: true,
      },
    ],
    requests: [],
    proposals: [],
    sent: [],
  } satisfies FriendsSnapshot,

  cannotCheck: {
    available: true,
    cannot_check: true,
    friends: [
      {
        id: 'fr_existing_1',
        avibe: 'harbor',
        address: 'ops@harbor',
        name: null,
        since: '2026-12-10T09:00:00Z',
        added_by: { kind: 'owner', bot: null },
        state: 'friend',
        key_changed: null,
        same_owner_claim: false,
      },
    ],
    requests: [],
    proposals: [],
    sent: [
      {
        id: 'sent_held_1',
        avibe: 'cedar',
        address: 'team@cedar',
        note: 'Queued until key verification recovers.',
        at: '2026-12-24T14:50:00Z',
        by: { kind: 'owner', bot: null },
        state: 'held_back',
      },
    ],
  } satisfies FriendsSnapshot,
} as const;
