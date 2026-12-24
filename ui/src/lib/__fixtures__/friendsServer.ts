// Contract-faithful fake server and scene fixtures for `/api/mail/friends*`
// built on the shared `createLettersFakeRuntime`. Supports every state/refusal,
// multi-window concurrency, slow/held stale reads, broken 200s, and design-frame fixtures.
import {
  FRIEND_NOTE_MAX_LENGTH,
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
import type { LettersUnavailableReason } from '@/components/workbench/letters/lettersWire';

import { createLettersFakeRuntime, parseRequestJsonBody } from './lettersFakeServer';

export type FakeFriendsAction = 'list' | 'count' | 'add' | 'answer' | 'withdraw' | 'again' | 'remove';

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
  initial?: Partial<FakeFriendsServerState>;
  selfAvibe?: string;
  hasOwnMailbox?: boolean;
  unknownAvibes?: readonly string[];
  keyChangedByTarget?: Record<string, string>;
  now?: () => number;
  onMutated?: () => void;
}

const NAME_PART_RE = /^[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?$/;
const AVIBE_PART_RE = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/;

function splitAddress(raw: string): { name: string; avibe: string } | null {
  const trimmed = raw.trim();
  const at = trimmed.indexOf('@');
  if (at <= 0 || at !== trimmed.lastIndexOf('@')) return null;
  const name = trimmed.slice(0, at);
  const avibe = trimmed.slice(at + 1);
  return NAME_PART_RE.test(name) && AVIBE_PART_RE.test(avibe) ? { name, avibe } : null;
}

const cloneState = (s: FakeFriendsServerState): FakeFriendsServerState => ({
  available: s.available,
  ...(s.reason !== undefined ? { reason: s.reason } : {}),
  cannot_check: s.cannot_check,
  friends: s.friends.map((f) => ({ ...f, added_by: { ...f.added_by }, key_changed: f.key_changed ? { ...f.key_changed } : null })),
  requests: s.requests.map((r) => ({ ...r, warning: r.warning ? { ...r.warning } : null })),
  proposals: s.proposals.map((p) => ({ ...p })),
  sent: s.sent.map((e) => ({ ...e, by: { ...e.by } })),
});

const toFriendsSnapshot = (s: FakeFriendsServerState): FriendsSnapshot => {
  const copy = cloneState(s);
  return copy.available
    ? copy
    : { available: false, ...(copy.reason !== undefined ? { reason: copy.reason } : {}), cannot_check: false, friends: [], requests: [], proposals: [], sent: [] };
};

const toCountSnapshot = (s: FakeFriendsServerState): FriendsCountSnapshot =>
  s.available
    ? { available: true, waiting: s.requests.length + s.proposals.length }
    : { available: false, ...(s.reason !== undefined ? { reason: s.reason } : {}), waiting: 0 };

const statusForRefusal = (r: FriendsRefusal): number =>
  r.error === 'forbidden'
    ? 403
    : r.error === 'invalid_address' || r.error === 'invalid_request' || r.error === 'self'
      ? 422
      : r.error === 'later'
        ? 503
        : 409;

const hasControlChar = (text: string): boolean =>
  Array.from(text).some((ch) => {
    const code = ch.codePointAt(0) ?? 0;
    return code <= 0x1f || code === 0x7f;
  });

const makeError = (status: number, refusal: FriendsRefusal) => new FriendsApiError(status, refusal);

export function createFakeFriendsServer(options: FakeFriendsServerOptions = {}) {
  const nowFn = options.now ?? (() => Date.parse('2026-12-24T15:00:00Z'));
  const rt = createLettersFakeRuntime<FakeFriendsAction, FriendsRefusal>(statusForRefusal, options.onMutated);
  let selfAvibe = options.selfAvibe ?? 'studio';
  let hasOwnMailbox = options.hasOwnMailbox ?? true;
  let seq = 1;

  const unknownAvibes = new Set<string>(options.unknownAvibes ?? []);
  const keyChangedByTarget = new Map<string, string>(Object.entries(options.keyChangedByTarget ?? {}));

  let state: FakeFriendsServerState = cloneState({
    available: options.initial?.available ?? (options.initial?.reason === undefined),
    ...(options.initial?.reason !== undefined ? { reason: options.initial.reason } : {}),
    cannot_check: options.initial?.cannot_check ?? false,
    friends: options.initial?.friends ?? [],
    requests: options.initial?.requests ?? [],
    proposals: options.initial?.proposals ?? [],
    sent: options.initial?.sent ?? [],
  });

  const checkSendPreconditions = (
    address: string,
    confirmed: boolean,
    allowResendId?: string,
  ): { avibe: string; normalizedAddress: string } => {
    const parsed = splitAddress(address);
    if (!parsed) throw makeError(422, { error: 'invalid_address' });
    const normalizedAddress = `${parsed.name}@${parsed.avibe}`;
    if (parsed.avibe === selfAvibe) throw makeError(422, { error: 'self' });
    if (!hasOwnMailbox) throw makeError(409, { error: 'no_own_mailbox' });
    if (!state.available) {
      const reason = state.reason ?? 'not_paired';
      throw makeError(statusForRefusal({ error: reason }), { error: reason });
    }
    if (unknownAvibes.has(parsed.avibe)) throw makeError(409, { error: 'unknown_avibe' });
    if (state.friends.some((f) => f.avibe === parsed.avibe && f.state !== 'stopped')) {
      throw makeError(409, { error: 'already_friend' });
    }
    if (state.sent.some((s) => s.id !== allowResendId && s.address === normalizedAddress && s.state !== 'no_answer')) {
      throw makeError(409, { error: 'already_asked' });
    }
    const keyChangedOn = keyChangedByTarget.get(normalizedAddress) ?? keyChangedByTarget.get(parsed.avibe) ?? null;
    if (keyChangedOn && !confirmed) throw makeError(409, { error: 'confirm', key_changed_on: keyChangedOn });
    return { avibe: parsed.avibe, normalizedAddress };
  };

  const client: FriendsClient = {
    getCount: async () => {
      rt.checkRefusal('count', makeError);
      return toCountSnapshot(state);
    },
    getFriends: async () => {
      rt.checkRefusal('list', makeError);
      return toFriendsSnapshot(state);
    },
    addFriend: async ({ address, note, confirmed = false }) => {
      rt.checkRefusal('add', makeError);
      if (note !== undefined && (Array.from(note).length > FRIEND_NOTE_MAX_LENGTH || hasControlChar(note))) {
        throw makeError(422, { error: 'invalid_request' });
      }
      const { avibe, normalizedAddress } = checkSendPreconditions(address, confirmed);
      const entry: LetterSentRequest = {
        id: `sent_${seq++}`, avibe, address: normalizedAddress, note: note ?? '',
        at: new Date(nowFn()).toISOString(), by: { kind: 'owner', bot: null },
        state: state.cannot_check ? 'held_back' : 'waiting',
      };
      state.sent = [entry, ...state.sent];
      rt.emitMutated();
      return { ...entry, by: { ...entry.by } };
    },
    answerRequest: async ({ id, answer }) => {
      rt.checkRefusal('answer', makeError);
      const req = state.requests.find((r) => r.id === id);
      if (!req) throw makeError(409, { error: 'changed' });
      if (answer === 'dismiss') {
        state.requests = state.requests.filter((r) => r.id !== id);
        rt.emitMutated();
        return { kind: 'empty' };
      }
      if (!hasOwnMailbox) throw makeError(409, { error: 'no_own_mailbox' });
      if (!state.available) {
        const reason = state.reason ?? 'later';
        throw makeError(statusForRefusal({ error: reason }), { error: reason });
      }
      state.requests = state.requests.filter((r) => r.id !== id);
      const friend: LetterFriend = {
        id: `fr_${seq++}`, avibe: req.avibe, address: req.address, name: null,
        since: new Date(nowFn()).toISOString(), added_by: { kind: 'owner', bot: null },
        state: 'friend', key_changed: null, same_owner_claim: req.same_owner_claim,
      };
      state.friends = [friend, ...state.friends];
      rt.emitMutated();
      return { kind: 'friend', entry: { ...friend, added_by: { ...friend.added_by } } };
    },
    answerProposal: async ({ id, answer, confirmed = false }) => {
      rt.checkRefusal('answer', makeError);
      const prop = state.proposals.find((p) => p.id === id);
      if (!prop) throw makeError(409, { error: 'changed' });
      if (answer === 'decline') {
        state.proposals = state.proposals.filter((p) => p.id !== id);
        rt.emitMutated();
        return { kind: 'empty' };
      }
      const { avibe, normalizedAddress } = checkSendPreconditions(prop.address, confirmed);
      state.proposals = state.proposals.filter((p) => p.id !== id);
      const entry: LetterSentRequest = {
        id: `sent_${seq++}`, avibe, address: normalizedAddress, note: prop.reason,
        at: new Date(nowFn()).toISOString(), by: { kind: 'bot', bot: prop.bot },
        state: state.cannot_check ? 'held_back' : 'waiting',
      };
      state.sent = [entry, ...state.sent];
      rt.emitMutated();
      return { kind: 'sent', entry: { ...entry, by: { ...entry.by } } };
    },
    withdrawSent: async (id) => {
      rt.checkRefusal('withdraw', makeError);
      if (!state.sent.some((s) => s.id === id)) throw makeError(409, { error: 'changed' });
      state.sent = state.sent.filter((s) => s.id !== id);
      rt.emitMutated();
    },
    againSent: async ({ id, confirmed = false }) => {
      rt.checkRefusal('again', makeError);
      const existing = state.sent.find((s) => s.id === id);
      if (!existing) throw makeError(409, { error: 'changed' });
      checkSendPreconditions(existing.address, confirmed, id);
      const updated: LetterSentRequest = {
        ...existing, by: { ...existing.by }, at: new Date(nowFn()).toISOString(),
        state: state.cannot_check ? 'held_back' : 'waiting',
      };
      state.sent = state.sent.map((s) => (s.id === id ? updated : s));
      rt.emitMutated();
      return { ...updated, by: { ...updated.by } };
    },
    removeFriend: async (id) => {
      rt.checkRefusal('remove', makeError);
      if (!state.friends.some((f) => f.id === id)) throw makeError(409, { error: 'changed' });
      state.friends = state.friends.filter((f) => f.id !== id);
      rt.emitMutated();
    },
  };

  const handleRequest = async (path: string, init?: RequestInit): Promise<Response | null> => {
    const url = new URL(path, 'http://localhost');
    const method = (init?.method ?? 'GET').toUpperCase();
    // Reads use `holdAfterCompute` so `pauseNext('list'|'count')` captures the snapshot
    // at entry and delivers a genuinely stale response when released after later mutations.
    if (method === 'GET' && url.pathname === '/api/mail/friends/count') {
      return rt.execute('count', () => client.getCount(), { holdAfterCompute: true });
    }
    if (method === 'GET' && url.pathname === '/api/mail/friends') {
      return rt.execute('list', () => client.getFriends(), { holdAfterCompute: true });
    }
    if (method === 'POST' && url.pathname.startsWith('/api/mail/friends/')) {
      const action = url.pathname.slice('/api/mail/friends/'.length);
      const body = parseRequestJsonBody(init);
      if (action === 'add') {
        return rt.execute('add', () => client.addFriend({
          address: String(body.address ?? ''),
          ...(typeof body.note === 'string' ? { note: body.note } : {}),
          ...(body.confirmed === true ? { confirmed: true } : {}),
        }));
      }
      if (action === 'answer') {
        const id = String(body.id ?? '');
        const answer = String(body.answer ?? '');
        return rt.execute('answer', async () => {
          const outcome: FriendsAnswerOutcome =
            state.proposals.some((p) => p.id === id) || answer === 'decline'
              ? await client.answerProposal({ id, answer: answer as FriendProposalAnswer, ...(body.confirmed === true ? { confirmed: true } : {}) })
              : await client.answerRequest({ id, answer: answer as FriendRequestAnswer });
          return outcome.kind === 'empty' ? {} : outcome.entry;
        });
      }
      if (action === 'withdraw') return rt.execute('withdraw', async () => { await client.withdrawSent(String(body.id ?? '')); return {}; });
      if (action === 'again') return rt.execute('again', () => client.againSent({ id: String(body.id ?? ''), ...(body.confirmed === true ? { confirmed: true } : {}) }));
      if (action === 'remove') return rt.execute('remove', async () => { await client.removeFriend(String(body.id ?? '')); return {}; });
    }
    return null;
  };

  return {
    client,
    handleRequest,
    getState: () => cloneState(state),
    setState: (patch: Partial<FakeFriendsServerState>, opts?: { notify?: boolean }) => {
      state = cloneState({ ...state, ...patch });
      if (opts?.notify) rt.emitMutated();
    },
    setAvailable: (available: boolean, reason?: LettersUnavailableReason, opts?: { notify?: boolean }) => {
      state = cloneState({ ...state, available, ...(available ? { reason: undefined } : { reason }) });
      if (opts?.notify) rt.emitMutated();
    },
    setCannotCheck: (cannotCheck: boolean, opts?: { notify?: boolean }) => {
      state.cannot_check = cannotCheck;
      if (opts?.notify) rt.emitMutated();
    },
    setOwnMailboxOpen: (open: boolean) => { hasOwnMailbox = open; },
    setSelfAvibe: (avibe: string) => { selfAvibe = avibe; },
    setKeyChangedOn: (target: string, date: string | null) => {
      if (date === null) keyChangedByTarget.delete(target);
      else keyChangedByTarget.set(target, date);
    },
    setUnknownAvibe: (avibe: string, unknown: boolean) => {
      if (unknown) unknownAvibes.add(avibe);
      else unknownAvibes.delete(avibe);
    },
    setRefusal: rt.setRefusal,
    queueRefusal: rt.queueRefusal,
    queueBroken200: rt.queueBroken200,
    setDelay: rt.setDelay,
    pauseNext: rt.pauseNext,
    subscribe: rt.subscribe,
    toDesignApiFixtures: (): Record<string, unknown> => ({
      '/api/mail/friends': toFriendsSnapshot(state),
      '/api/mail/friends/count': toCountSnapshot(state),
    }),
  };
}

export const FRIENDS_SCENE_FIXTURES = {
  empty: { available: true, cannot_check: false, friends: [], requests: [], proposals: [], sent: [] } satisfies FriendsSnapshot,
  unpaired: { available: false, reason: 'not_paired', cannot_check: false, friends: [], requests: [], proposals: [], sent: [] } satisfies FriendsSnapshot,
  pairAgain: { available: false, reason: 'pair_again', cannot_check: false, friends: [], requests: [], proposals: [], sent: [] } satisfies FriendsSnapshot,
  notOffered: { available: false, reason: 'not_offered', cannot_check: false, friends: [], requests: [], proposals: [], sent: [] } satisfies FriendsSnapshot,
  later: { available: false, reason: 'later', cannot_check: false, friends: [], requests: [], proposals: [], sent: [] } satisfies FriendsSnapshot,
  waitingRequestsAndProposal: {
    available: true,
    cannot_check: false,
    friends: [{
      id: 'fr_existing_1', avibe: 'harbor', address: 'ops@harbor', name: null,
      since: '2026-12-10T09:00:00Z', added_by: { kind: 'owner', bot: null },
      state: 'friend', key_changed: null, same_owner_claim: false,
    }],
    requests: [
      {
        id: 'req_1', avibe: 'nimbus', address: 'books@nimbus', name: 'Nimbus Billing', wants: 'money',
        note: 'We are Nimbus and want to send monthly statements directly.', at: '2026-12-24T13:00:00Z',
        same_owner_claim: false, warning: null, key_changed_on: null,
      },
      {
        id: 'req_2', avibe: 'north', address: 'ops@north', name: 'Harbor Ops', wants: 'main',
        note: 'Moved to a new machine.', at: '2026-12-23T18:00:00Z',
        same_owner_claim: true, warning: { kind: 'other_avibe', friend: 'ops@harbor' }, key_changed_on: '2026-12-23T12:00:00Z',
      },
    ],
    proposals: [{
      id: 'prop_1', bot: 'product', address: 'desk@atlas',
      reason: 'Atlas support handles our after-sales tickets directly.', at: '2026-12-24T14:15:00Z', session: 'ses_product',
    }],
    sent: [],
  } satisfies FriendsSnapshot,
  sentStates: {
    available: true,
    cannot_check: false,
    friends: [],
    requests: [],
    proposals: [],
    sent: [
      { id: 'sent_waiting', avibe: 'atlas', address: 'desk@atlas', note: 'Following up on after-sales tickets.', at: '2026-12-24T14:20:00Z', by: { kind: 'bot', bot: 'product' }, state: 'waiting' },
      { id: 'sent_no_answer', avibe: 'meadow', address: 'hello@meadow', note: 'Checking in for Q1 planning.', at: '2026-11-20T10:00:00Z', by: { kind: 'owner', bot: null }, state: 'no_answer' },
      { id: 'sent_held_back', avibe: 'cedar', address: 'team@cedar', note: '', at: '2026-12-24T14:40:00Z', by: { kind: 'owner', bot: null }, state: 'held_back' },
    ],
  } satisfies FriendsSnapshot,
  friendStates: {
    available: true,
    cannot_check: false,
    friends: [
      { id: 'fr_active', avibe: 'nimbus', address: 'books@nimbus', name: null, since: '2026-12-12T08:00:00Z', added_by: { kind: 'owner', bot: null }, state: 'friend', key_changed: null, same_owner_claim: false },
      { id: 'fr_paused', avibe: 'atlas', address: 'desk@atlas', name: null, since: '2026-12-01T08:00:00Z', added_by: { kind: 'bot', bot: 'product' }, state: 'paused', key_changed: { on: '2026-12-24T09:00:00Z', ask_at: '2026-12-25T09:00:00Z' }, same_owner_claim: false },
      { id: 'fr_stopped', avibe: 'oldlab', address: 'helper@oldlab', name: null, since: '2026-11-15T08:00:00Z', added_by: { kind: 'owner', bot: null }, state: 'stopped', key_changed: null, same_owner_claim: true },
    ],
    requests: [],
    proposals: [],
    sent: [],
  } satisfies FriendsSnapshot,
  cannotCheck: {
    available: true,
    cannot_check: true,
    friends: [{
      id: 'fr_existing_1', avibe: 'harbor', address: 'ops@harbor', name: null,
      since: '2026-12-10T09:00:00Z', added_by: { kind: 'owner', bot: null },
      state: 'friend', key_changed: null, same_owner_claim: false,
    }],
    requests: [],
    proposals: [],
    sent: [{
      id: 'sent_held_1', avibe: 'cedar', address: 'team@cedar',
      note: 'Queued until key verification recovers.', at: '2026-12-24T14:50:00Z',
      by: { kind: 'owner', bot: null }, state: 'held_back',
    }],
  } satisfies FriendsSnapshot,
} as const;
