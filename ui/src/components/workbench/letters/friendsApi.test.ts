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

import {
  createFriendsClient,
  FriendsApiError,
  parseFriendsAnswerOutcome,
  parseFriendsCountSnapshot,
  parseFriendsRefusal,
  parseFriendsSnapshot,
} from './friendsApi';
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
      requests: [
        {
          id: 'req_1',
          avibe: 'north',
          address: 'ops@north',
          name: 'Harbor Ops',
          wants: 'main',
          note: 'Hello',
          at: '2026-12-24T10:00:00Z',
          same_owner_claim: true,
          warning: { kind: 'other_avibe', friend: 'ops@harbor', extra: 1 },
          key_changed_on: '2026-12-23T12:00:00Z',
          future_field: 42,
        },
        {
          id: 'req_unknown_warning',
          avibe: 'south',
          address: 'desk@south',
          name: null,
          wants: null,
          note: '',
          at: '2026-12-24T11:00:00Z',
          same_owner_claim: false,
          warning: { kind: 'unrecognized_warning', friend: 'a@b' },
          key_changed_on: null,
        },
        {
          id: 'req_missing_warning_friend',
          avibe: 'west',
          address: 'desk@west',
          name: null,
          wants: null,
          note: '',
          at: '2026-12-24T11:05:00Z',
          same_owner_claim: false,
          warning: { kind: 'other_avibe', friend: '' },
          key_changed_on: null,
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
      sent: [
        {
          id: 'sent_1',
          avibe: 'cedar',
          address: 'team@cedar',
          note: '',
          at: '2026-12-24T13:00:00Z',
          by: { kind: 'bot', bot: 'product' },
          state: 'held_back',
          extra: true,
        },
        {
          id: 'sent_unknown_state',
          avibe: 'cedar',
          address: 'x@cedar',
          note: '',
          at: '2026-12-24T13:00:00Z',
          by: { kind: 'owner', bot: null },
          state: 'future_state',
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
          since: '2026-12-12T08:00:00Z',
          added_by: { kind: 'owner', bot: null },
          state: 'paused',
          key_changed: { on: '2026-12-24T09:00:00Z', ask_at: '2026-12-25T09:00:00Z' },
          same_owner_claim: false,
        },
      ],
      requests: [
        {
          id: 'req_1',
          avibe: 'north',
          address: 'ops@north',
          name: 'Harbor Ops',
          wants: 'main',
          note: 'Hello',
          at: '2026-12-24T10:00:00Z',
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
          reason: 'Support follow-up',
          at: '2026-12-24T12:00:00Z',
          session: 'ses_product',
        },
      ],
      sent: [
        {
          id: 'sent_1',
          avibe: 'cedar',
          address: 'team@cedar',
          note: '',
          at: '2026-12-24T13:00:00Z',
          by: { kind: 'bot', bot: 'product' },
          state: 'held_back',
        },
      ],
    });
  });

  it('rejects broken 200 payloads on GET /friends, GET /friends/count, and POST endpoints', async () => {
    expect(parseFriendsSnapshot(null)).toBeNull();
    expect(parseFriendsSnapshot({})).toBeNull();
    expect(parseFriendsSnapshot({ friends: [], requests: [], proposals: [], sent: [] })).toBeNull();
    expect(parseFriendsSnapshot({ cannot_check: false, friends: 'bad', requests: [], proposals: [], sent: [] })).toBeNull();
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
      requests: [],
      proposals: [],
      sent: [],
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
    await expect(client.withdrawSent('s1')).rejects.toBeInstanceOf(FriendsApiError);
  });

  it('parses every refusal code from pages-api.md and answer outcomes including {} and unknown future states', () => {
    expect(parseFriendsRefusal(403, { error: 'later' })).toEqual({ error: 'forbidden' });
    expect(parseFriendsRefusal(422, { error: 'invalid_address' })).toEqual({ error: 'invalid_address' });
    expect(parseFriendsRefusal(422, { error: 'invalid_request' })).toEqual({ error: 'invalid_request' });
    expect(parseFriendsRefusal(409, { error: 'unknown_avibe' })).toEqual({ error: 'unknown_avibe' });
    expect(parseFriendsRefusal(422, { error: 'self' })).toEqual({ error: 'self' });
    expect(parseFriendsRefusal(409, { error: 'already_friend' })).toEqual({ error: 'already_friend' });
    expect(parseFriendsRefusal(409, { error: 'already_asked' })).toEqual({ error: 'already_asked' });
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
    const hangingBody = client.withdrawSent('s1').catch((err: unknown) => err);
    await vi.advanceTimersByTimeAsync(LETTERS_POST_DEADLINE_MS);
    expect(isApiFetchDeadlineAbort(await hangingBody)).toBe(true);
  });
});
