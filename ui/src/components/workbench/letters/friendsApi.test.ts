import { afterEach, describe, expect, it, vi } from 'vitest';

const apiFetchMock = vi.hoisted(() => vi.fn<(path: string, init?: RequestInit) => Promise<Response>>());
vi.mock('@/lib/apiFetch', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/apiFetch')>();
  return {
    ...actual,
    apiFetch: (path: string, init?: RequestInit) => apiFetchMock(path, init),
  };
});

import { isApiFetchDeadlineAbort } from '@/lib/apiFetch';

import { createFriendsClient, exchangedLetterState, FriendsApiError, parseFriendDealing, parseFriendFindResult, parseFriendsAnswerOutcome, parseFriendsCountSnapshot, parseFriendsEditOutcome, parseFriendsRefusal, parseFriendsSnapshot } from './friendsApi';
import { LETTERS_POST_DEADLINE_MS } from './lettersWire';

afterEach(() => {
  vi.useRealTimers();
  apiFetchMock.mockReset();
});

describe('friendsApi parsing and refusal codes', () => {
  it('parses GET /api/mail/friends, ignores unknown fields, and keeps unknown states out', () => {
    const parsed = parseFriendsSnapshot({
      cannot_check: true,
      future_top_level: { ignored: true },
      friends: [
        {
          id: 'fr_1',
          avibe: 'nimbus',
          address: 'books@nimbus',
          name: null,
          since: '2026-12-12T08:00:00Z',
          added_by: { kind: 'owner', bot: null, extra: 1 },
          state: 'paused',
          key_changed: { on: '2026-12-24T09:00:00Z', ask_at: '2026-12-25T09:00:00Z', extra: true },
          same_owner_claim: false,
          unknown_friend_field: 'ignored',
        },
        {
          id: 'fr_unknown_state',
          avibe: 'future',
          address: 'x@future',
          name: null,
          since: '2026-12-12T08:00:00Z',
          added_by: { kind: 'owner', bot: null },
          state: 'quarantined_v9',
          key_changed: null,
          same_owner_claim: false,
        },
        {
          id: 'fr_bad_actor',
          avibe: 'future',
          address: 'y@future',
          name: null,
          since: '2026-12-12T08:00:00Z',
          added_by: { kind: 'alien', bot: null },
          state: 'friend',
          key_changed: null,
          same_owner_claim: false,
        },
      ],
      proposals: [
        {
          id: 'prop_1',
          bot: 'product',
          address: 'desk@atlas',
          reason: 'Support follow-up',
          at: '2026-12-24T12:00:00Z',
          session: 'ses_product',
          extra: 'ignored',
        },
      ],
    });

    expect(parsed).toEqual({
      available: true,
      cannot_check: true,
      friends: [
        {
          id: 'fr_1',
          avibe: 'nimbus',
          address: 'books@nimbus',
          name: null,
          named: false,
          remark: null,
          since: '2026-12-12T08:00:00Z',
          key_since: null,
          added_by: { kind: 'owner', bot: null },
          state: 'paused',
          key_changed: { on: '2026-12-24T09:00:00Z', ask_at: '2026-12-25T09:00:00Z' },
          same_owner: null,
          same_owner_claim: false,
          with: [],
          last: null,
        },
      ],
      proposals: [
        {
          id: 'prop_1',
          bot: 'product',
          address: 'desk@atlas',
          reason: 'Support follow-up',
          at: '2026-12-24T12:00:00Z',
          session: 'ses_product',
        },
      ],
      blocked: [],
    });
  });

  it('parses second-reading fields ({bot, name}, with, key_since, same_owner, added_by.them, blocked, find, edit)', () => {
    const parsed = parseFriendsSnapshot({
      cannot_check: false,
      friends: [
        {
          id: 'fr_2',
          avibe: 'harbor',
          address: 'qa@harbor',
          name: 'Harbor QA',
          named: true,
          remark: 'Release sign-off partner',
          since: '2026-12-01T08:00:00Z',
          key_since: '2026-11-20T08:00:00Z',
          added_by: { kind: 'them', bot: null },
          state: 'friend',
          key_changed: null,
          same_owner: false,
          with: [{ bot: 'product', name: 'Product Bot', letters: 4, last: '2026-12-24T14:00:00Z' }],
          last: '2026-12-24T14:00:00Z',
        },
      ],
      proposals: [
        {
          id: 'prop_2',
          bot: { bot: 'product', name: 'Product Partner' },
          address: 'desk@atlas',
          reason: 'Tickets',
          at: '2026-12-24T12:10:00Z',
          session: 'ses_product',
        },
        {
          id: 'prop_removed',
          bot: 'retired_bot',
          name: 'Retired Partner',
          address: 'ops@meadow',
          reason: 'Legacy sync',
          at: '2026-12-24T12:15:00Z',
          session: null,
        },
      ],
      blocked: [
        {
          id: 'blk_1',
          avibe: 'bulk',
          address: 'deals@bulk',
          name: 'Bulk Deals',
          at: '2026-12-20T10:00:00Z',
        },
      ],
    });

    expect(parsed?.friends[0]).toMatchObject({
      name: 'Harbor QA',
      named: true,
      remark: 'Release sign-off partner',
      key_since: '2026-11-20T08:00:00Z',
      added_by: { kind: 'them', bot: null },
      same_owner: false,
      with: [{ bot: 'product', name: 'Product Bot', letters: 4, last: '2026-12-24T14:00:00Z' }],
      last: '2026-12-24T14:00:00Z',
    });
    expect(parsed?.proposals[0]).toMatchObject({ bot: 'product', bot_name: 'Product Partner' });
    expect(parsed?.proposals[1]).toMatchObject({ bot: 'retired_bot', bot_name: 'Retired Partner' });
    expect(parsed?.blocked).toEqual([
      { id: 'blk_1', avibe: 'bulk', address: 'deals@bulk', name: 'Bulk Deals', at: '2026-12-20T10:00:00Z' },
    ]);

    expect(parseFriendFindResult({ result: 'found', avibe: 'harbor', same_owner: null })).toEqual({
      result: 'found',
      avibe: 'harbor',
      same_owner: null,
    });
    expect(parseFriendFindResult({ result: 'known', kind: 'blocked', id: 'blk_1', name: null })).toEqual({
      result: 'known',
      kind: 'blocked',
      id: 'blk_1',
      name: null,
    });
    expect(parseFriendFindResult({ result: 'self' })).toEqual({ result: 'self' });
    expect(parseFriendFindResult({ result: 'known', kind: 'stranger', id: 'x' })).toBeNull();
    expect(parseFriendsAnswerOutcome({ id: 'blk_1', avibe: 'bulk', address: 'deals@bulk', name: null, at: '2026-12-24T10:00:00Z' })).toEqual({
      kind: 'blocked',
      entry: { id: 'blk_1', avibe: 'bulk', address: 'deals@bulk', name: null, at: '2026-12-24T10:00:00Z' },
    });
    expect(parseFriendsEditOutcome({})).toEqual({ kind: 'empty' });
  });

  it('rejects broken 200 payloads on GET /friends, GET /friends/count, and POST endpoints', async () => {
    expect(parseFriendsSnapshot(null)).toBeNull();
    expect(parseFriendsSnapshot({})).toBeNull();
    expect(parseFriendsSnapshot({ friends: [], proposals: [] })).toBeNull();
    expect(parseFriendsSnapshot({ cannot_check: false, friends: 'bad', proposals: [] })).toBeNull();
    expect(parseFriendsCountSnapshot(null)).toBeNull();
    expect(parseFriendsCountSnapshot({ waiting: -1 })).toBeNull();
    expect(parseFriendsCountSnapshot({ waiting: 1.5 })).toBeNull();
    expect(parseFriendsCountSnapshot({ waiting: '2' })).toBeNull();

    // Unavailable 200 payloads parse cleanly for both endpoints.
    expect(parseFriendsSnapshot({ available: false, reason: 'not_paired' })).toEqual({
      available: false,
      reason: 'not_paired',
      cannot_check: false,
      friends: [],
      proposals: [],
      blocked: [],
    });
    expect(parseFriendsCountSnapshot({ available: false, reason: 'later' })).toEqual({
      available: false,
      reason: 'later',
      waiting: 0,
    });
    expect(parseFriendsCountSnapshot({ waiting: 3, extra: true })).toEqual({
      available: true,
      waiting: 3,
    });

    const client = createFriendsClient();
    apiFetchMock.mockResolvedValueOnce(new Response('not-json', { status: 200 }));
    await expect(client.getFriends()).rejects.toMatchObject({
      name: 'FriendsApiError',
      refusal: { error: 'later' },
    });

    apiFetchMock.mockResolvedValueOnce(new Response(JSON.stringify({ wrong: true }), { status: 200 }));
    await expect(client.getCount()).rejects.toMatchObject({
      name: 'FriendsApiError',
      refusal: { error: 'later' },
    });

    apiFetchMock.mockResolvedValueOnce(new Response(JSON.stringify({ id: 's1', bad: true }), { status: 200 }));
    await expect(client.addFriend({ address: 'books@nimbus' })).rejects.toBeInstanceOf(FriendsApiError);

    apiFetchMock.mockResolvedValueOnce(new Response('[]', { status: 200 }));
    await expect(client.removeFriend('s1')).rejects.toBeInstanceOf(FriendsApiError);
  });

  it('parses every refusal code from pages-api.md and answer outcomes including {} and unknown future states', () => {
    expect(parseFriendsRefusal(403, { error: 'later' })).toEqual({ error: 'forbidden' });
    expect(parseFriendsRefusal(422, { error: 'invalid_address' })).toEqual({ error: 'invalid_address' });
    expect(parseFriendsRefusal(422, { error: 'invalid_request' })).toEqual({ error: 'invalid_request' });
    expect(parseFriendsRefusal(409, { error: 'unknown_avibe' })).toEqual({ error: 'unknown_avibe' });
    expect(parseFriendsRefusal(422, { error: 'self' })).toEqual({ error: 'self' });
    expect(parseFriendsRefusal(409, { error: 'already_friend' })).toEqual({ error: 'already_friend' });
    expect(parseFriendsRefusal(409, { error: 'limit', retry_after: 120 })).toEqual({ error: 'limit', retry_after: 120 });
    expect(parseFriendsRefusal(409, { error: 'no_own_mailbox' })).toEqual({ error: 'no_own_mailbox' });
    expect(parseFriendsRefusal(409, { error: 'confirm', key_changed_on: '2026-12-23' })).toEqual({
      error: 'confirm',
      key_changed_on: '2026-12-23',
    });
    expect(parseFriendsRefusal(409, { error: 'confirm' })).toEqual({ error: 'unknown' });
    expect(parseFriendsRefusal(409, { error: 'confirm', key_changed_on: '   ' })).toEqual({ error: 'unknown' });
    expect(parseFriendsRefusal(409, { error: 'changed' })).toEqual({ error: 'changed' });
    expect(parseFriendsRefusal(409, { error: 'not_paired' })).toEqual({ error: 'not_paired' });
    expect(parseFriendsRefusal(409, { error: 'pair_again' })).toEqual({ error: 'pair_again' });
    expect(parseFriendsRefusal(409, { error: 'not_offered' })).toEqual({ error: 'not_offered' });
    expect(parseFriendsRefusal(503, { error: 'later' })).toEqual({ error: 'later' });
    expect(parseFriendsRefusal(503, null)).toEqual({ error: 'later' });
    expect(parseFriendsRefusal(409, { error: 'brand_new_code' })).toEqual({ error: 'unknown' });

    expect(parseFriendsAnswerOutcome({})).toEqual({ kind: 'empty' });
    expect(parseFriendsAnswerOutcome({ ignored_meta: true })).toEqual({ kind: 'empty' });
    expect(
      parseFriendsAnswerOutcome({
        id: 'x1',
        avibe: 'nimbus',
        address: 'books@nimbus',
        state: 'future_state_v2',
      }),
    ).toEqual({ kind: 'empty' });
    expect(parseFriendsAnswerOutcome({ id: 'broken_without_state' })).toBeNull();
  });

  it('enforces the 30s POST deadline across both fetch and hanging response body reads (P2-5)', async () => {
    vi.useFakeTimers();
    const client = createFriendsClient();

    // 1. Hanging fetch rejects at LETTERS_POST_DEADLINE_MS (30s) with a deadline abort.
    apiFetchMock.mockImplementationOnce(() => new Promise<Response>(() => {}));
    const hangingFetch = client.addFriend({ address: 'books@nimbus' }).catch((err: unknown) => err);
    await vi.advanceTimersByTimeAsync(LETTERS_POST_DEADLINE_MS - 1);
    let settled = false;
    void hangingFetch.then(() => {
      settled = true;
    });
    await Promise.resolve();
    expect(settled).toBe(false);
    await vi.advanceTimersByTimeAsync(1);
    expect(isApiFetchDeadlineAbort(await hangingFetch)).toBe(true);

    // 2. Response headers arrive quickly, but `res.json()` stalls past 30s -> still aborts at 30s.
    apiFetchMock.mockImplementationOnce(
      async () =>
        ({
          ok: true,
          status: 200,
          json: () => new Promise<unknown>(() => {}),
        }) as unknown as Response,
    );
    const hangingBody = client.removeFriend('s1').catch((err: unknown) => err);
    await vi.advanceTimersByTimeAsync(LETTERS_POST_DEADLINE_MS);
    expect(isApiFetchDeadlineAbort(await hangingBody)).toBe(true);
  });
});

describe('how far a letter of ours got', () => {
  it('says that they have not added us only where the server heard it', () => {
    expect(exchangedLetterState('left', 'not_added', false)).toBe('notAdded');
    expect(exchangedLetterState('left', null, false)).toBe('left');
    expect(exchangedLetterState('accepted', 'not_added', false)).toBe('accepted');
  });

  it('takes a letter whose files go before it for one that still waits: only that keeps its card looking again', () => {
    expect(exchangedLetterState('files', null, false)).toBe('waiting');
    for (const reason of ['file_changed', 'file_is_ours', 'takes_no_files', 'files_full', 'files_missing', 'not_up']) {
      expect(exchangedLetterState('failed', reason, false)).toBe('notSent');
    }
  });

  it('parses positive late counts on a contact dealing and omits zero or invalid values', () => {
    expect(parseFriendDealing({ bot: 'release', name: '发布负责人', letters: 5, last: '2026-12-31T10:00:00Z', late: 2 })).toEqual({
      bot: 'release',
      name: '发布负责人',
      letters: 5,
      last: '2026-12-31T10:00:00Z',
      late: 2,
    });
    for (const rawLate of [undefined, null, 0, -1, 1.5, '2']) {
      expect(parseFriendDealing({ bot: 'release', name: '发布负责人', letters: 5, last: null, late: rawLate })).toEqual({
        bot: 'release',
        name: '发布负责人',
        letters: 5,
        last: null,
      });
    }
  });
});

describe('the face of a partner elsewhere', () => {
  const friend = (avatar: unknown) => parseFriendsSnapshot({
    cannot_check: false, proposals: [], blocked: [], own_asks: [],
    friends: [{ id: 'fr_1', avibe: 'nimbus', address: 'pm@nimbus', name: 'PM', added_by: { kind: 'owner', bot: null }, state: 'friend', avatar }],
    own: [{ id: 'own_1', avibe: 'harbor', state: 'friend', names: [{ name: 'main', display: null, avatar }] }],
  });

  it.each([
    [{ kind: 'mascot' }, { kind: 'mascot' }],
    [{ kind: 'emoji', emoji: '🦊', hue: 30 }, { kind: 'emoji', emoji: '🦊', hue: 30 }],
    [{ kind: 'image', url: '/api/mail/face?id=1' }, { kind: 'image', url: '/api/mail/face?id=1' }],
    // A picture comes from this Avibe alone, never from an address that somebody else has named.
    [{ kind: 'image', url: 'https://elsewhere.example/a.png' }, null],
    [{ kind: 'image', url: '//elsewhere.example/api/mail/face?id=1' }, null],
    [{ kind: 'emoji', emoji: '🦊' }, null],
    [{ kind: 'something new' }, null],
    [undefined, null],
  ])('takes %j as %j', (raw, face) => {
    const parsed = friend(raw);
    expect(parsed?.friends[0].avatar ?? null).toEqual(face);
    expect(parsed?.own?.[0].names[0].avatar ?? null).toEqual(face);
  });
});
