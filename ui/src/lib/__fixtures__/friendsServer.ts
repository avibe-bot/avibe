// Contract-faithful fake server and scene fixtures for `/api/mail/friends*`
// built on the shared `createLettersFakeRuntime`. Supports every state/refusal,
// second-reading endpoints (`find`, `edit`, `block`/`unblock`),
// multi-window concurrency, slow/held stale reads, broken 200s, and design-frame fixtures.
import {
  FRIEND_NAME_MAX_LENGTH,
  FRIEND_REMARK_MAX_LENGTH,
  FriendsApiError,
  type FriendFindResult,
  type FriendProposalAnswer,
  type FriendsAnswerOutcome,
  type FriendsClient,
  type FriendsCountSnapshot,
  type FriendsEditOutcome,
  type FriendsRefusal,
  type FriendsSnapshot,
  type LetterBlockedEntry,
  type OwnAvibe,
  type OwnAvibeAsk,
  type LetterFriend,
  type LetterFriendProposal,
} from '@/components/workbench/letters/friendsApi';
import { changeContactLabels, parseContactLabels, type ContactLabelsChange } from '@/lib/contactLabels';
import type { LettersUnavailableReason } from '@/components/workbench/letters/lettersWire';
import {
  QuietMailApiError,
  type QuietPartnerRef,
  type QuietSenderReason,
  type QuietRefusal,
  type QuietSender,
  type QuietSnapshot,
} from '@/components/workbench/letters/quietMailApi';

import { createLettersFakeRuntime, parseRequestJsonBody } from './lettersFakeServer';

export type FakeFriendsAction =
  | 'list'
  | 'count'
  | 'find'
  | 'add'
  | 'edit'
  | 'answer'
  | 'remove'
  | 'block'
  | 'report'
  | 'unblock'
  | 'letters'
  | 'quiet'
  | 'letter'
  | 'hand_over';

export interface FakeQuietLetter {
  id: string;
  senderId: string;
  avibe: string;
  address: string;
  name: string | null;
  to: QuietPartnerRef;
  at: string;
  /** Defaults to a blocked friend's. */
  reason?: QuietSenderReason;
  verified?: boolean;
  first?: boolean;
  subject: string;
  text: string;
  gone_at?: string;
  gone_on: string;
}

export interface FakeFriendsServerState {
  available: boolean;
  reason?: LettersUnavailableReason;
  cannot_check: boolean;
  friends: LetterFriend[];
  proposals: LetterFriendProposal[];
  blocked: LetterBlockedEntry[];
  own?: OwnAvibe[];
  own_asks?: OwnAvibeAsk[];
  quietLetters?: FakeQuietLetter[];
  /** Absent where this Avibe takes no letters of strangers. */
  strangerLetters?: FakeQuietLetter[];
}

export interface FakeFriendsServerOptions {
  initial?: Partial<FakeFriendsServerState>;
  selfAvibe?: string;
  hasOwnMailbox?: boolean;
  unknownAvibes?: readonly string[];
  sameOwnerByAvibe?: Record<string, boolean | null>;
  keyChangedByTarget?: Record<string, string>;
  removedPartners?: readonly string[];
  now?: () => number;
  onMutated?: () => void;
}

const NAME_PART_RE = /^[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?$/;
const AVIBE_PART_RE = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/;
const AVIBE_MAIL_SUFFIX = '.avibe.email';

function splitAddress(raw: string): { name: string; avibe: string } | null {
  const trimmed = raw.trim().toLowerCase();
  const at = trimmed.indexOf('@');
  if (at <= 0 || at !== trimmed.lastIndexOf('@')) return null;
  const name = trimmed.slice(0, at);
  const rawAvibe = trimmed.slice(at + 1);
  const avibe = rawAvibe.endsWith(AVIBE_MAIL_SUFFIX)
    ? rawAvibe.slice(0, -AVIBE_MAIL_SUFFIX.length)
    : rawAvibe;
  return NAME_PART_RE.test(name) && AVIBE_PART_RE.test(avibe) ? { name, avibe } : null;
}

const cloneFriend = (f: LetterFriend): LetterFriend => ({
  ...f,
  added_by: { ...f.added_by },
  key_changed: f.key_changed ? { ...f.key_changed } : null,
  with: f.with ? f.with.map((d) => ({ ...d })) : [],
});

const cloneQuietLetter = (l: FakeQuietLetter): FakeQuietLetter => ({
  ...l,
  to: { ...l.to },
});

const cloneState = (s: FakeFriendsServerState): FakeFriendsServerState => ({
  available: s.available,
  ...(s.reason !== undefined ? { reason: s.reason } : {}),
  cannot_check: s.cannot_check,
  friends: s.friends.map(cloneFriend),
  proposals: s.proposals.map((p) => ({
    ...p,
    ...(p.bot_name ? { name: p.bot_name } : {}),
  })),
  blocked: s.blocked.map((b) => ({ ...b })),
  ...(s.own ? { own: s.own.map((o) => ({ ...o, names: o.names.map((n) => ({ ...n })) })) } : {}),
  ...(s.own_asks ? { own_asks: s.own_asks.map((a) => ({ ...a })) } : {}),
  ...(s.quietLetters !== undefined ? { quietLetters: s.quietLetters.map(cloneQuietLetter) } : {}),
  ...(s.strangerLetters !== undefined ? { strangerLetters: s.strangerLetters.map(cloneQuietLetter) } : {}),
});

const toFriendsSnapshot = (s: FakeFriendsServerState): FriendsSnapshot => {
  const copy = cloneState(s);
  if (!copy.available) {
    return {
      available: false,
      ...(copy.reason !== undefined ? { reason: copy.reason } : {}),
      cannot_check: false,
      friends: [],
      proposals: [],
      blocked: [],
    };
  }
  const letters = copy.quietLetters ?? [];
  const blocked = copy.blocked.map((b) => {
    const qCount = letters.filter((l) => l.senderId === b.id).length;
    return {
      ...b,
      ...(b.was !== undefined ? { was: b.was } : {}),
      ...(b.quiet !== undefined || qCount > 0 ? { quiet: qCount > 0 ? qCount : b.quiet } : {}),
    };
  });
  return {
    available: true,
    cannot_check: copy.cannot_check,
    friends: copy.friends,
    proposals: copy.proposals,
    blocked,
    ...(copy.own?.length ? { own: copy.own } : {}),
    ...(copy.own_asks?.length ? { own_asks: copy.own_asks } : {}),
  };
};

const toQuietSnapshot = (s: FakeFriendsServerState, strangers = false): QuietSnapshot => {
  if (strangers && s.available && !s.strangerLetters) {
    return { available: false, reason: 'not_offered', count: 0, senders: [] };
  }
  if (!s.available) {
    return {
      available: false,
      ...(s.reason !== undefined ? { reason: s.reason } : {}),
      count: 0,
      senders: [],
    };
  }
  const letters = [...((strangers ? s.strangerLetters : s.quietLetters) ?? [])].sort((a, b) =>
    a.at === b.at ? (a.id < b.id ? 1 : -1) : a.at < b.at ? 1 : -1,
  );
  const bySender = new Map<string, QuietSender>();
  for (const letter of letters) {
    const existing = bySender.get(letter.senderId);
    if (!existing) {
      bySender.set(letter.senderId, {
        id: letter.senderId,
        avibe: letter.avibe,
        address: letter.address,
        name: letter.name,
        to: [{ ...letter.to }],
        letters: 1,
        last: letter.at,
        reason: letter.reason ?? 'blocked',
        newest: letter.id,
      });
    } else {
      existing.letters += 1;
      if (!existing.to.some((p) => p.bot === letter.to.bot)) {
        existing.to.push({ ...letter.to });
      }
    }
  }
  return {
    available: true,
    count: letters.length,
    senders: Array.from(bySender.values()),
  };
};

const toCountSnapshot = (s: FakeFriendsServerState): FriendsCountSnapshot =>
  s.available
    ? { available: true, waiting: s.proposals.length + (s.own_asks?.length ?? 0) }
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

const makeError = (status: number, refusal: FriendsRefusal | QuietRefusal) =>
  new FriendsApiError(status, refusal as FriendsRefusal);
const makeQuietError = (status: number, refusal: FriendsRefusal | QuietRefusal) =>
  new QuietMailApiError(status, refusal as QuietRefusal);

export function createFakeFriendsServer(options: FakeFriendsServerOptions = {}) {
  const nowFn = options.now ?? (() => Date.parse('2026-12-24T15:00:00Z'));
  const rt = createLettersFakeRuntime<FakeFriendsAction, FriendsRefusal | QuietRefusal>(
    (r) => statusForRefusal(r as FriendsRefusal),
    options.onMutated,
  );
  let selfAvibe = options.selfAvibe ?? 'studio';
  let hasOwnMailbox = options.hasOwnMailbox ?? true;
  let seq = 1;

  const unknownAvibes = new Set<string>(options.unknownAvibes ?? []);
  const removedPartners = new Set<string>(options.removedPartners ?? []);
  const sameOwnerByAvibe = new Map<string, boolean | null>(Object.entries(options.sameOwnerByAvibe ?? {}));
  const keyChangedByTarget = new Map<string, string>(Object.entries(options.keyChangedByTarget ?? {}));
  const rememberedEdits = new Map<string, { name: string | null; remark: string | null }>();
  const selfNameByFriendId = new Map<string, string | null>();
  const blockedFriendsById = new Map<string, LetterFriend>();

  let state: FakeFriendsServerState = cloneState({
    available: options.initial?.available ?? (options.initial?.reason === undefined),
    ...(options.initial?.reason !== undefined ? { reason: options.initial.reason } : {}),
    cannot_check: options.initial?.cannot_check ?? false,
    friends: options.initial?.friends ?? [],
    proposals: options.initial?.proposals ?? [],
    blocked: options.initial?.blocked ?? [],
    own: options.initial?.own ?? [],
    own_asks: options.initial?.own_asks ?? [],
    quietLetters: options.initial?.quietLetters ?? [],
    ...(options.initial?.strangerLetters ? { strangerLetters: options.initial.strangerLetters } : {}),
  });

  for (const f of state.friends) {
    if (!f.named && f.name) selfNameByFriendId.set(f.id, f.name);
  }

  /** As the server: there at once, whatever stood of that Avibe before, and nobody is asked. */
  const takeIn = (address: string, confirmed: boolean, name: string | undefined, by: LetterFriend['added_by'], remark?: string): LetterFriend => {
    const parsed = splitAddress(address);
    if (!parsed) throw makeError(422, { error: 'invalid_address' });
    const { avibe } = parsed;
    const whole = `${parsed.name}@${avibe}`;
    if (avibe === selfAvibe) throw makeError(422, { error: 'self' });
    const beside = state.friends.find((f) => f.avibe === avibe && f.state === 'friend' && !f.outside);
    if (!beside && !hasOwnMailbox) throw makeError(409, { error: 'no_own_mailbox' });
    if (!state.available) {
      const reason = state.reason ?? 'not_paired';
      throw makeError(statusForRefusal({ error: reason }), { error: reason });
    }
    if (unknownAvibes.has(avibe)) throw makeError(409, { error: 'unknown_avibe' });
    if (state.friends.some((f) => f.address === whole && f.state !== 'stopped')) throw makeError(409, { error: 'already_friend' });
    const keyChangedOn = keyChangedByTarget.get(whole) ?? keyChangedByTarget.get(avibe) ?? null;
    if (keyChangedOn && !confirmed) throw makeError(409, { error: 'confirm', key_changed_on: keyChangedOn });
    // Adding somebody who is blocked takes the block away.
    state.blocked = state.blocked.filter((b) => b.avibe !== avibe && b.address !== whole);
    state.proposals = state.proposals.filter((p) => p.address !== whole);
    const remembered = rememberedEdits.get(avibe);
    const called = name?.trim() || remembered?.name || null;
    const at = new Date(nowFn()).toISOString();
    const entry: LetterFriend = {
      id: `fr_${seq++}`, avibe, address: whole, name: called, named: called !== null, remark: remark?.trim() || remembered?.remark || null, since: at, key_since: beside?.key_since ?? at,
      added_by: by, state: 'friend', key_changed: null, same_owner: sameOwnerByAvibe.has(avibe) ? (sameOwnerByAvibe.get(avibe) ?? null) : false, same_owner_claim: false,
      with: [], last: null,
    };
    state.friends = [entry, ...state.friends.filter((f) => f.address !== whole)];
    rt.emitMutated();
    return cloneFriend(entry);
  };

  const client: FriendsClient = {
    fetchFile: async () => [],
    getCount: async () => {
      rt.checkRefusal('count', makeError);
      return toCountSnapshot(state);
    },
    // This fake keeps no letters; a test that opens one answers the path itself.
    getFriends: async () => {
      rt.checkRefusal('list', makeError);
      return toFriendsSnapshot(state);
    },
    findFriend: async ({ address }): Promise<FriendFindResult> => {
      rt.checkRefusal('find', makeError);
      const parsed = splitAddress(address);
      if (!parsed) throw makeError(422, { error: 'invalid_address' });
      const normalized = `${parsed.name}@${parsed.avibe}`;
      if (parsed.avibe === selfAvibe) return { result: 'self' };
      const existingFriend = state.friends.find((f) => f.address === normalized);
      if (existingFriend && existingFriend.state !== 'stopped') {
        return { result: 'known', kind: 'friend', id: existingFriend.id, name: existingFriend.name };
      }
      const existingBlocked = state.blocked.find((b) => b.address === normalized || b.avibe === parsed.avibe);
      if (existingBlocked) {
        return { result: 'known', kind: 'blocked', id: existingBlocked.id, name: existingBlocked.name };
      }
      if (!state.available) {
        const reason = state.reason ?? 'later';
        throw makeError(statusForRefusal({ error: reason }), { error: reason });
      }
      if (state.friends.some((f) => f.avibe === parsed.avibe && f.state === 'friend')) return { result: 'found', avibe: parsed.avibe, same_owner: false };
      if (!hasOwnMailbox) throw makeError(409, { error: 'no_own_mailbox' });
      if (unknownAvibes.has(parsed.avibe)) throw makeError(409, { error: 'unknown_avibe' });
      const sameOwner = sameOwnerByAvibe.has(parsed.avibe) ? (sameOwnerByAvibe.get(parsed.avibe) ?? null) : false;
      return { result: 'found', avibe: parsed.avibe, same_owner: sameOwner };
    },
    addFriend: async ({ address, name, remark, confirmed = false }) => {
      rt.checkRefusal('add', makeError);
      if (name !== undefined && (Array.from(name).length > FRIEND_NAME_MAX_LENGTH || hasControlChar(name))) {
        throw makeError(422, { error: 'invalid_request' });
      }
      if (remark !== undefined && (Array.from(remark).length > FRIEND_REMARK_MAX_LENGTH || hasControlChar(remark))) {
        throw makeError(422, { error: 'invalid_request' });
      }
      return takeIn(address, confirmed, name, { kind: 'owner', bot: null }, remark);
    },
    editFriend: async ({ id, name, remark, labels, partner }): Promise<FriendsEditOutcome> => {
      rt.checkRefusal('edit', makeError);
      if (name !== undefined && (Array.from(name).length > FRIEND_NAME_MAX_LENGTH || hasControlChar(name))) {
        throw makeError(422, { error: 'invalid_request' });
      }
      if (remark !== undefined && (Array.from(remark).length > FRIEND_REMARK_MAX_LENGTH || hasControlChar(remark))) {
        throw makeError(422, { error: 'invalid_request' });
      }
      const own = state.own?.find((o) => o.id === id);
      if (own) {
        // Of his own Avibes each partner is an entry; only a friend is one as a whole.
        const each = own.names.find((n) => n.name === partner);
        if (!each) throw partner === undefined ? makeError(422, { error: 'invalid_request' }) : makeError(409, { error: 'changed' });
        if (name !== undefined) each.called = name.trim() || null;
        if (remark !== undefined) each.remark = remark.trim() || null;
        if (labels !== undefined) each.labels = parseContactLabels(changeContactLabels(each.labels, labels));
        rt.emitMutated();
        return { kind: 'empty' };
      }
      const friendIndex = state.friends.findIndex((f) => f.id === id);
      if (friendIndex !== -1) {
        const cur = state.friends[friendIndex];
        let nextName = cur.name;
        let nextNamed = cur.named === true;
        if (name !== undefined) {
          const trimmed = name.trim();
          if (trimmed.length > 0) {
            nextName = trimmed;
            nextNamed = true;
          } else {
            nextName = selfNameByFriendId.get(id) ?? null;
            nextNamed = false;
          }
        }
        let nextRemark = cur.remark ?? null;
        if (remark !== undefined) {
          const trimmed = remark.trim();
          nextRemark = trimmed.length > 0 ? trimmed : null;
        }
        const updated: LetterFriend = {
          ...cur,
          name: nextName,
          named: nextNamed,
          remark: nextRemark,
          ...(labels !== undefined ? { labels: parseContactLabels(changeContactLabels(cur.labels, labels)) } : {}),
        };
        state.friends = state.friends.map((f, i) => (i === friendIndex ? updated : f));
        rt.emitMutated();
        return { kind: 'friend', entry: cloneFriend(updated) };
      }
      throw makeError(409, { error: 'changed' });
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
      return { kind: 'friend', entry: takeIn(prop.address, confirmed, undefined, { kind: 'bot', bot: prop.bot, ...(prop.bot_name ? { name: prop.bot_name } : {}) }) };
    },
    // As the server: a friend he had added himself is that friend again, any other is put out. 「是我的」 says nothing yet.
    answerOwn: async ({ id, answer }) => {
      rt.checkRefusal('answer', makeError);
      const held =
        [...(state.own ?? []), ...(state.own_asks ?? [])].find((item) => item.id === id) ??
        state.blocked.find((item) => item.id === id && item.was === 'own');
      if (!held) throw makeError(409, { error: 'changed' });
      state.own = state.own?.filter((item) => item.id !== id);
      state.own_asks = state.own_asks?.filter((item) => item.id !== id);
      state.blocked = state.blocked.filter((item) => item.id !== id);
      rt.emitMutated();
      if (answer === 'mine') return { kind: 'empty' };
      const at = new Date(nowFn()).toISOString();
      if ('friend' in held && held.friend) {
        const entry: LetterFriend = {
          id: state.friends.find((item) => item.avibe === held.avibe)?.id ?? id, avibe: held.avibe, address: `tom@${held.avibe}`, name: null, since: at,
          added_by: { kind: 'owner', bot: null }, state: 'friend', key_changed: null, same_owner: true, same_owner_claim: false, with: [], last: null,
        };
        state.friends = [entry, ...state.friends.filter((item) => item.id !== entry.id)];
        return { kind: 'friend', entry: cloneFriend(entry) };
      }
      const entry: LetterBlockedEntry = { id: `out-${held.avibe}`, avibe: held.avibe, address: `main@${held.avibe}`, name: null, at, was: 'own' };
      state.blocked = [entry, ...state.blocked];
      return { kind: 'blocked', entry: { ...entry } };
    },
    removeFriend: async (id) => {
      rt.checkRefusal('remove', makeError);
      const existing = state.friends.find((f) => f.id === id);
      if (!existing) throw makeError(409, { error: 'changed' });
      if (existing.named || existing.remark) {
        rememberedEdits.set(existing.avibe, {
          name: existing.named ? existing.name : null,
          remark: existing.remark ?? null,
        });
      }
      state.friends = state.friends.filter((f) => f.id !== id);
      rt.emitMutated();
    },
    blockFriend: async (id) => {
      rt.checkRefusal('block', makeError);
      const stranger = (state.strangerLetters ?? []).find((l) => l.id === id);
      if (stranger) {
        // As the server does it: the sender is blocked, and all its letters go to Junk.
        const own = (state.strangerLetters ?? []).filter((l) => l.address === stranger.address);
        const entry = `blocked-${stranger.address}`;
        state.strangerLetters = (state.strangerLetters ?? []).filter((l) => !own.includes(l));
        state.quietLetters = [
          ...own.map((l) => ({ ...l, reason: 'blocked' as const, senderId: entry })),
          ...(state.quietLetters ?? []),
        ];
        state.blocked = [
          {
            id: entry, avibe: stranger.avibe, address: stranger.address, name: null,
            at: new Date(nowFn()).toISOString(), was: 'request', quiet: own.length,
          },
          ...state.blocked,
        ];
        rt.emitMutated();
        return;
      }
      const existing = state.friends.find((f) => f.id === id);
      if (!existing || (existing.state !== 'friend' && existing.state !== 'stopped')) {
        throw makeError(409, { error: 'changed' });
      }
      blockedFriendsById.set(id, cloneFriend(existing));
      state.friends = state.friends.filter((f) => f.id !== id);
      const quietCount = (state.quietLetters ?? []).filter((l) => l.senderId === id).length;
      const blocked: LetterBlockedEntry = {
        id: existing.id,
        avibe: existing.avibe,
        address: existing.address,
        name: existing.name,
        at: new Date(nowFn()).toISOString(),
        was: 'friend',
        quiet: quietCount,
      };
      state.blocked = [blocked, ...state.blocked.filter((b) => b.id !== id)];
      rt.emitMutated();
    },
    reportLetter: async (id) => {
      rt.checkRefusal('report', makeError);
      // A stranger's letter, also once its writer is blocked. He may report one twice.
      const his = [...(state.strangerLetters ?? []), ...(state.quietLetters ?? []).filter((l) => l.senderId === `blocked-${l.address}`)];
      if (!his.some((l) => l.id === id)) throw makeError(409, { error: 'changed' });
    },
    unblockFriend: async (id) => {
      rt.checkRefusal('unblock', makeError);
      const entry = state.blocked.find((b) => b.id === id);
      if (!entry) throw makeError(409, { error: 'changed' });
      state.blocked = state.blocked.filter((b) => b.id !== id);
      if (entry.was === 'friend') {
        const restored = blockedFriendsById.get(id) ?? {
          id: entry.id,
          avibe: entry.avibe,
          address: entry.address,
          name: entry.name,
          named: Boolean(entry.name),
          remark: null,
          since: entry.at || new Date(nowFn()).toISOString(),
          key_since: (entry.at || new Date(nowFn()).toISOString()).slice(0, 10),
          added_by: { kind: 'owner', bot: null },
          state: 'friend',
          key_changed: null,
          same_owner: false,
          same_owner_claim: false,
          with: [],
          last: null,
        };
        blockedFriendsById.delete(id);
        state.friends = [restored, ...state.friends.filter((f) => f.id !== id)];
        state.quietLetters = (state.quietLetters ?? []).filter((l) => l.senderId !== id);
      }
      rt.emitMutated();
    },
  };

  const getQuiet = async (strangers = false): Promise<QuietSnapshot> => {
    rt.checkRefusal('quiet', makeQuietError);
    return toQuietSnapshot(state, strangers);
  };

  /** One letter as the thread it is here: in this server nobody answers anybody. */
  const toThread = (l: FakeQuietLetter, box: 'strangers' | 'junk') => ({
    id: l.id, subject: l.subject, partner: { bot: l.to.bot || null, name: l.to.name, address: l.to.bot ? `${l.to.bot}@studio` : l.to.name }, box,
    reason: l.reason ?? 'blocked', deleteOn: l.gone_at ?? `${l.gone_on}T00:00:00Z`, unread: false, count: 1, files: false, asks: null,
    people: [{ kind: l.reason === undefined ? 'friend' : 'stranger', id: box === 'junk' ? l.senderId : null, name: l.name, address: l.address, proven: true, known: null }],
    newest: { id: l.id, at: l.at, mine: false, text: l.text.slice(0, 300) },
  });
  const closed = () => {
    if (state.available) return;
    const reason = state.reason ?? 'not_paired';
    throw makeQuietError(statusForRefusal({ error: reason }), { error: reason });
  };

  /** 「邮件」 over the two boxes. Letters with friends are counted here and not kept, so none of them is listed. */
  const getThreadsPage = async (box: string, card: string | null, like: string | null) => {
    rt.checkRefusal('letters', makeQuietError);
    if (!state.available) return { available: false, reason: state.reason ?? 'not_paired' };
    if (box === 'strangers' && !state.strangerLetters) return { available: false, reason: 'not_offered' };
    const writer = like ? [...(state.quietLetters ?? []), ...(state.strangerLetters ?? [])].find((l) => l.id === like) : undefined;
    if (like && !writer) throw makeQuietError(409, { error: 'changed' });
    const at = box === 'junk' ? 'junk' : 'strangers';
    const threads = ((at === 'junk' ? state.quietLetters : state.strangerLetters) ?? [])
      .filter((l) => (!card || l.senderId === card) && (!writer || l.senderId === writer.senderId))
      .sort((a, b) => (a.at === b.at ? (a.id < b.id ? 1 : -1) : a.at < b.at ? 1 : -1)).map((l) => toThread(l, at));
    return { threads, more: false, tabs: { strangers: Boolean(state.strangerLetters) }, ...(writer ? { of: writer.address } : {}) };
  };

  const getThread = async (id: string) => {
    rt.checkRefusal('letter', makeQuietError);
    closed();
    const junk = (state.quietLetters ?? []).find((l) => l.id === id);
    const letter = junk ?? (state.strangerLetters ?? []).find((l) => l.id === id);
    if (!letter) throw makeQuietError(409, { error: 'changed' });
    const { count: _, files: __, asks: ___, newest, people, ...thread } = toThread(letter, junk ? 'junk' : 'strangers');
    return {
      ...thread, count: 1, asks: null, people, newest, last: id, earlier: null, blockable: !junk, addable: true,
      letters: [{ id, at: letter.at, mine: false, who: people[0], text: letter.text, files: [], later: [], missing: [], more_missing: 0, cut: false }],
    };
  };

  const handOverQuietLetter = async (id: string): Promise<void> => {
    rt.checkRefusal('hand_over', makeQuietError);
    const letters = state.quietLetters ?? [];
    const target = letters.find((l) => l.id === id);
    if (!target) throw makeQuietError(409, { error: 'changed' });
    if (removedPartners.has(target.to.bot)) throw makeQuietError(409, { error: 'no_partner' });
    state.quietLetters = letters.filter((l) => l.id !== id);
    rt.emitMutated();
  };

  const handleRequest = async (path: string, init?: RequestInit): Promise<Response | null> => {
    const url = new URL(path, 'http://localhost');
    const method = (init?.method ?? 'GET').toUpperCase();
    // Reads use `holdAfterCompute` so `pauseNext('list'|'count'|'quiet')` captures the snapshot
    // at entry and delivers a genuinely stale response when released after later mutations.
    if (method === 'GET' && url.pathname === '/api/mail/friends/count') {
      return rt.execute('count', () => client.getCount(), { holdAfterCompute: true });
    }
    if (method === 'GET' && url.pathname === '/api/mail/friends') {
      return rt.execute('list', () => client.getFriends(), { holdAfterCompute: true });
    }
    if (method === 'GET' && url.pathname === '/api/mail/threads') {
      return rt.execute('letters', () => getThreadsPage(url.searchParams.get('box') ?? 'all', url.searchParams.get('card'), url.searchParams.get('like')), { holdAfterCompute: true });
    }
    if (method === 'GET' && url.pathname === '/api/mail/threads/thread') {
      return rt.execute('letter', () => getThread(url.searchParams.get('id') ?? ''), { holdAfterCompute: true });
    }
    if (method === 'GET' && url.pathname === '/api/mail/quiet') {
      if (Array.from(url.searchParams.keys()).length > 0) {
        return new Response(JSON.stringify({ error: 'forbidden' }), {
          status: 403,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return rt.execute('quiet', () => getQuiet(), { holdAfterCompute: true });
    }
    if (method === 'GET' && url.pathname === '/api/mail/strangers') {
      return rt.execute('quiet', () => getQuiet(true), { holdAfterCompute: true });
    }
    if (method === 'POST' && url.pathname === '/api/mail/quiet/hand_over') {
      const body = parseRequestJsonBody(init);
      return rt.execute('hand_over', async () => {
        await handOverQuietLetter(String(body.id ?? ''));
        return {};
      });
    }
    if (method === 'POST' && url.pathname.startsWith('/api/mail/friends/')) {
      const action = url.pathname.slice('/api/mail/friends/'.length);
      const body = parseRequestJsonBody(init);
      if (action === 'find') {
        return rt.execute('find', () => client.findFriend({ address: String(body.address ?? '') }));
      }
      if (action === 'add') {
        return rt.execute('add', () => client.addFriend({
          address: String(body.address ?? ''),
          ...(typeof body.name === 'string' ? { name: body.name } : {}),
          ...(typeof body.remark === 'string' ? { remark: body.remark } : {}),
          ...(body.confirmed === true ? { confirmed: true } : {}),
        }));
      }
      if (action === 'edit') {
        return rt.execute('edit', async () => {
          const outcome = await client.editFriend({
            id: String(body.id ?? ''),
            ...(typeof body.name === 'string' ? { name: body.name } : {}),
            ...(typeof body.remark === 'string' ? { remark: body.remark } : {}),
            ...(body.labels ? { labels: body.labels as ContactLabelsChange } : {}),
            ...(typeof body.partner === 'string' ? { partner: body.partner } : {}),
          });
          return outcome.kind === 'empty' ? {} : outcome.entry;
        });
      }
      if (action === 'answer') {
        const id = String(body.id ?? '');
        const answer = String(body.answer ?? '');
        return rt.execute('answer', async () => {
          const outcome: FriendsAnswerOutcome = await client.answerProposal({ id, answer: answer as FriendProposalAnswer, ...(body.confirmed === true ? { confirmed: true } : {}) });
          return outcome.kind === 'empty' ? {} : outcome.entry;
        });
      }
      if (action === 'own') {
        return rt.execute('answer', async () => {
          const outcome = await client.answerOwn({ id: String(body.id ?? ''), answer: body.answer === 'mine' ? 'mine' : 'not_mine' });
          return outcome.kind === 'empty' ? {} : outcome.entry;
        });
      }
      if (action === 'remove') return rt.execute('remove', async () => { await client.removeFriend(String(body.id ?? '')); return {}; });
      if (action === 'block') return rt.execute('block', async () => { await client.blockFriend(String(body.id ?? '')); return {}; });
      if (action === 'report') return rt.execute('report', async () => { await client.reportLetter(String(body.id ?? '')); return { reported: true }; });
      if (action === 'unblock') return rt.execute('unblock', async () => { await client.unblockFriend(String(body.id ?? '')); return {}; });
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
    setSameOwner: (avibe: string, sameOwner: boolean | null) => {
      sameOwnerByAvibe.set(avibe, sameOwner);
    },
    setKeyChangedOn: (target: string, date: string | null) => {
      if (date === null) keyChangedByTarget.delete(target);
      else keyChangedByTarget.set(target, date);
    },
    setUnknownAvibe: (avibe: string, unknown: boolean) => {
      if (unknown) unknownAvibes.add(avibe);
      else unknownAvibes.delete(avibe);
    },
    setPartnerRemoved: (handle: string, removed: boolean) => {
      if (removed) removedPartners.add(handle);
      else removedPartners.delete(handle);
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
      '/api/mail/quiet': toQuietSnapshot(state),
    }),
  };
}

export const FRIENDS_SCENE_FIXTURES = {
  empty: { available: true, cannot_check: false, friends: [], proposals: [], blocked: [] } satisfies FriendsSnapshot,
  unpaired: { available: false, reason: 'not_paired', cannot_check: false, friends: [], proposals: [], blocked: [] } satisfies FriendsSnapshot,
  pairAgain: { available: false, reason: 'pair_again', cannot_check: false, friends: [], proposals: [], blocked: [] } satisfies FriendsSnapshot,
  notOffered: { available: false, reason: 'not_offered', cannot_check: false, friends: [], proposals: [], blocked: [] } satisfies FriendsSnapshot,
  later: { available: false, reason: 'later', cannot_check: false, friends: [], proposals: [], blocked: [] } satisfies FriendsSnapshot,
  waitingProposals: {
    available: true,
    cannot_check: false,
    friends: [{
      id: 'fr_existing_1', avibe: 'harbor', address: 'ops@harbor', name: null,
      named: false, remark: null, since: '2026-12-10T09:00:00Z', key_since: '2026-12-10T09:00:00Z',
      added_by: { kind: 'owner', bot: null }, state: 'friend', key_changed: null,
      same_owner: false, same_owner_claim: false, with: [], last: null,
    }],
    proposals: [{
      id: 'prop_1', bot: 'product', address: 'desk@atlas',
      reason: 'Atlas support handles our after-sales tickets directly.', at: '2026-12-24T14:15:00Z', session: 'ses_product',
    }, {
      id: 'prop_2', bot: 'money', address: 'books@nimbus', reason: '', at: '2026-12-24T13:00:00Z', session: null,
    }],
   
    blocked: [],
  } satisfies FriendsSnapshot,
  friendStates: {
    available: true,
    cannot_check: false,
    friends: [
      { id: 'fr_active', avibe: 'nimbus', address: 'books@nimbus', name: null, named: false, remark: null, since: '2026-12-12T08:00:00Z', key_since: '2026-12-12T08:00:00Z', added_by: { kind: 'owner', bot: null }, state: 'friend', key_changed: null, same_owner: false, same_owner_claim: false, with: [], last: null },
      { id: 'fr_paused', avibe: 'atlas', address: 'desk@atlas', name: null, named: false, remark: null, since: '2026-12-01T08:00:00Z', key_since: '2026-12-01T08:00:00Z', added_by: { kind: 'bot', bot: 'product' }, state: 'paused', key_changed: { on: '2026-12-24T09:00:00Z', ask_at: '2026-12-25T09:00:00Z' }, same_owner: false, same_owner_claim: false, with: [], last: null },
      { id: 'fr_stopped', avibe: 'oldlab', address: 'helper@oldlab', name: null, named: false, remark: null, since: '2026-11-15T08:00:00Z', key_since: '2026-11-15T08:00:00Z', added_by: { kind: 'owner', bot: null }, state: 'stopped', key_changed: null, same_owner: true, same_owner_claim: true, with: [], last: null },
    ],
   
    proposals: [],
   
    blocked: [],
  } satisfies FriendsSnapshot,
} as const;
