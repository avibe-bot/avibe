import { afterEach, describe, expect, it, vi } from 'vitest';

const apiFetchMock = vi.hoisted(() => vi.fn<(path: string, init?: RequestInit) => Promise<Response>>());
vi.mock('@/lib/apiFetch', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/apiFetch')>();
  return {
    ...actual,
    apiFetch: (path: string, init?: RequestInit) => apiFetchMock(path, init),
  };
});

import {
  createQuietMailClient,
  parseQuietLetter,
  parseQuietRefusal,
  parseQuietSnapshot,
  QuietMailApiError,
} from './quietMailApi';

afterEach(() => {
  apiFetchMock.mockReset();
});

describe('quietMailApi parsing and refusals', () => {
  it('parses GET /api/mail/quiet, drops unknown reasons/bad rows, and handles unavailable payloads', () => {
    const parsed = parseQuietSnapshot({
      count: 3,
      senders: [
        {
          id: 'fr_1',
          avibe: 'cedar',
          address: 'ops@cedar',
          name: 'Cedar Ops',
          to: [{ bot: 'release', name: 'Release lead' }],
          letters: 2,
          last: '2026-12-24T14:40:00Z',
          reason: 'blocked',
          newest: 'ql_2',
          extra: true,
        },
        {
          id: 'fr_unknown_reason',
          avibe: 'future',
          address: 'x@future',
          name: null,
          to: [{ bot: 'main', name: 'Avibe' }],
          letters: 1,
          last: '2026-12-24T12:00:00Z',
          reason: 'future_reason',
          newest: 'ql_3',
        },
      ],
    });
    expect(parsed).toEqual({
      available: true,
      count: 3,
      senders: [
        {
          id: 'fr_1',
          avibe: 'cedar',
          address: 'ops@cedar',
          name: 'Cedar Ops',
          to: [{ bot: 'release', name: 'Release lead' }],
          letters: 2,
          last: '2026-12-24T14:40:00Z',
          reason: 'blocked',
          newest: 'ql_2',
        },
      ],
    });

    expect(parseQuietSnapshot({ available: false, reason: 'not_paired' })).toEqual({
      available: false,
      reason: 'not_paired',
      count: 0,
      senders: [],
    });
    expect(parseQuietSnapshot({ count: -1, senders: [] })).toBeNull();
  });

  it('parses GET /api/mail/quiet/letter and refusal codes including no_partner and changed', async () => {
    const letter = parseQuietLetter({
      id: 'ql_1',
      address: 'ops@cedar',
      name: 'Cedar Ops',
      to: { bot: 'release', name: 'Release lead' },
      at: '2026-12-24T14:40:00Z',
      reason: 'blocked',
      friend: true,
      verified: true,
      first: true,
      subject: 'Hello',
      text: 'Body text',
      more: 2,
      older: 'ql_0',
      gone_at: '2027-01-23T14:40:00Z',
      gone_on: '2027-01-23',
    });
    expect(letter).toEqual({
      id: 'ql_1',
      address: 'ops@cedar',
      name: 'Cedar Ops',
      to: { bot: 'release', name: 'Release lead' },
      at: '2026-12-24T14:40:00Z',
      reason: 'blocked',
      friend: true,
      verified: true,
      first: true,
      subject: 'Hello',
      text: 'Body text',
      more: 2,
      older: 'ql_0',
      gone_at: '2027-01-23T14:40:00Z',
      gone_on: '2027-01-23',
    });
    expect(parseQuietLetter({ id: 'ql_bad' })).toBeNull();

    expect(parseQuietRefusal(409, { error: 'no_partner' })).toEqual({ error: 'no_partner' });
    expect(parseQuietRefusal(409, { error: 'changed' })).toEqual({ error: 'changed' });
    expect(parseQuietRefusal(403, { error: 'later' })).toEqual({ error: 'forbidden' });
    expect(parseQuietRefusal(503, null)).toEqual({ error: 'later' });

    const client = createQuietMailClient();
    apiFetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ error: 'no_partner' }), { status: 409 }),
    );
    await expect(client.handOver('ql_1')).rejects.toMatchObject({
      name: 'QuietMailApiError',
      refusal: { error: 'no_partner' },
      noServerAnswer: false,
    });
    apiFetchMock.mockResolvedValueOnce(new Response('<html>502 Bad Gateway</html>', { status: 502 }));
    await expect(client.handOver('ql_1')).rejects.toMatchObject({
      name: 'QuietMailApiError',
      noServerAnswer: true,
    });
    apiFetchMock.mockResolvedValueOnce(new Response('not-json', { status: 200 }));
    await expect(client.handOver('ql_1')).rejects.toMatchObject({
      name: 'QuietMailApiError',
      noServerAnswer: true,
    });
    apiFetchMock.mockResolvedValueOnce(new Response('not-json', { status: 200 }));
    await expect(client.getQuiet()).rejects.toBeInstanceOf(QuietMailApiError);
  });
});
