import { afterEach, describe, expect, it, vi } from 'vitest';

const apiFetchMock = vi.hoisted(() => vi.fn<(path: string, init?: RequestInit) => Promise<Response>>());
vi.mock('@/lib/apiFetch', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/apiFetch')>();
  return {
    ...actual,
    apiFetch: (path: string, init?: RequestInit) => apiFetchMock(path, init),
  };
});

import { normalizeSessionInfo } from '@/lib/sessionInfo';

import {
  createPartnerMailboxClient,
  formatMailboxHeldUntil,
  hasAnyOpenMailbox,
  isLastOpenMailbox,
  parseMailboxRefusal,
  parsePartnerMailboxesSnapshot,
  validateMailboxName,
  type PartnerMailboxesSnapshot,
} from './partnerMailboxApi';

afterEach(() => {
  apiFetchMock.mockReset();
});

describe('letters flag in sessionInfo', () => {
  it('defaults letters off when absent and preserves true on local and authorized remote sessions', () => {
    const localOff = normalizeSessionInfo({ remote: false });
    expect(localOff.remote === false && localOff.letters).toBeUndefined();

    const localOn = normalizeSessionInfo({ remote: false, letters: true });
    expect(localOn.remote === false && localOn.letters).toBe(true);

    const remoteOn = normalizeSessionInfo({
      remote: true,
      authenticated: true,
      email: 'owner@example.com',
      authorization_state: 'current',
      instance_kind: 'personal',
      letters: true,
    });
    expect(remoteOn.remote === true && remoteOn.authenticated === true && remoteOn.authorization_state === 'current' && remoteOn.letters).toBe(true);

    const remoteRevoked = normalizeSessionInfo({
      remote: true,
      authenticated: true,
      email: 'owner@example.com',
      authorization_state: 'revoked',
      letters: true,
    });
    expect('letters' in remoteRevoked).toBe(false);
  });
});

describe('partnerMailboxApi parsing and validation', () => {
  it('parses GET /api/mail/mailboxes payloads, ignores unknown fields, and skips malformed entries', () => {
    const snapshot = parsePartnerMailboxesSnapshot({
      avibe: 'studio',
      registering: true,
      extra_future_field: { ignored: true },
      bots: [
        {
          bot: 'product',
          open: true,
          sent_open: 2,
          unknown_bot_flag: 'ignore',
          names: [
            {
              name: 'product',
              note: 'Main',
              writes_from: true,
              since: '2026-12-21T09:00:00Z',
              closed_at: null,
              back_until: null,
              returns: false,
              used: 3,
              unknown_name_field: 42,
            },
            { name: '', note: 'bad' },
            null,
          ],
        },
        { bot: '', open: true, names: [] },
      ],
    });

    expect(snapshot).toEqual({
      available: true,
      avibe: 'studio',
      registering: true,
      bots: [
        {
          bot: 'product',
          open: true,
          sent_open: 2,
          names: [
            {
              name: 'product',
              note: 'Main',
              writes_from: true,
              since: '2026-12-21T09:00:00Z',
              closed_at: null,
              back_until: null,
              returns: false,
              used: 3,
            },
          ],
        },
      ],
    });

    expect(
      parsePartnerMailboxesSnapshot({
        available: false,
        reason: 'pair_again',
        avibe: null,
        bots: [],
      }),
    ).toEqual({ available: false, reason: 'pair_again', avibe: null, bots: [] });

    // Unknown unavailable reason is ignored cleanly rather than inventing a reason.
    expect(
      parsePartnerMailboxesSnapshot({
        available: false,
        reason: 'future_unknown_reason',
        avibe: null,
        bots: [],
      }),
    ).toEqual({ available: false, avibe: null, bots: [] });
  });

  it('parses every refusal code from pages-api.md and treats 403 as forbidden', () => {
    expect(parseMailboxRefusal(403, { error: 'later' })).toEqual({ error: 'forbidden' });
    expect(parseMailboxRefusal(409, { error: 'name_taken', bot: 'main' })).toEqual({ error: 'name_taken', bot: 'main' });
    expect(parseMailboxRefusal(422, { error: 'name_reserved' })).toEqual({ error: 'name_reserved' });
    expect(parseMailboxRefusal(409, { error: 'name_kept', bot: 'product', until: '2027-01-23T00:00:00Z' })).toEqual({
      error: 'name_kept',
      bot: 'product',
      until: '2027-01-23T00:00:00Z',
    });
    expect(parseMailboxRefusal(422, { error: 'name_invalid', rule: 'chars' })).toEqual({ error: 'name_invalid', rule: 'chars' });
    expect(parseMailboxRefusal(422, { error: 'name_invalid', rule: 'length' })).toEqual({ error: 'name_invalid', rule: 'length' });
    expect(parseMailboxRefusal(422, { error: 'name_invalid', rule: 'hyphen' })).toEqual({ error: 'name_invalid', rule: 'hyphen' });
    expect(parseMailboxRefusal(409, { error: 'last_name' })).toEqual({ error: 'last_name' });
    expect(parseMailboxRefusal(409, { error: 'writes_from' })).toEqual({ error: 'writes_from' });
    expect(parseMailboxRefusal(409, { error: 'changed' })).toEqual({ error: 'changed' });
    expect(parseMailboxRefusal(409, { error: 'not_paired' })).toEqual({ error: 'not_paired' });
    expect(parseMailboxRefusal(409, { error: 'not_offered' })).toEqual({ error: 'not_offered' });
    expect(parseMailboxRefusal(409, { error: 'pair_again' })).toEqual({ error: 'pair_again' });
    expect(parseMailboxRefusal(409, { error: 'not_registered', why: 'allow' })).toEqual({ error: 'not_registered', why: 'allow' });
    expect(parseMailboxRefusal(409, { error: 'not_registered', why: 'a word of later' })).toEqual({ error: 'not_registered', why: 'later' });
    expect(parseMailboxRefusal(409, { error: 'later' })).toEqual({ error: 'later' });
    expect(parseMailboxRefusal(500, { error: 'unrecognized_future_code' })).toEqual({ error: 'unknown' });
  });

  it('validates names locally against syntax, reserved words, active names, and 30-day holds', () => {
    const now = Date.parse('2026-12-24T12:00:00Z');
    const snapshot: PartnerMailboxesSnapshot = {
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
              since: '2026-12-20T00:00:00Z',
              closed_at: null,
              back_until: null,
              returns: false,
            },
          ],
        },
        {
          bot: 'product',
          open: true,
          names: [
            {
              name: 'held-name',
              note: '',
              writes_from: false,
              since: '2026-12-01T00:00:00Z',
              closed_at: '2026-12-24T00:00:00Z',
              back_until: '2027-01-23T00:00:00Z',
              returns: false,
            },
            {
              name: 'expired-name',
              note: '',
              writes_from: false,
              since: '2026-10-01T00:00:00Z',
              closed_at: '2026-11-01T00:00:00Z',
              back_until: '2026-12-01T00:00:00Z',
              returns: false,
            },
          ],
        },
      ],
    };

    expect(validateMailboxName('', snapshot, 'scout', now)).toBeNull();
    expect(validateMailboxName('Bad_Name', snapshot, 'scout', now)).toEqual({ error: 'name_invalid', rule: 'chars' });
    expect(validateMailboxName('-lead', snapshot, 'scout', now)).toEqual({ error: 'name_invalid', rule: 'hyphen' });
    expect(validateMailboxName('tail-', snapshot, 'scout', now)).toEqual({ error: 'name_invalid', rule: 'hyphen' });
    expect(validateMailboxName('a', snapshot, 'scout', now)).toEqual({ error: 'name_invalid', rule: 'length' });
    expect(validateMailboxName('a'.repeat(33), snapshot, 'scout', now)).toEqual({ error: 'name_invalid', rule: 'length' });
    for (const reserved of ['postmaster', 'mailer-daemon', 'no-reply', 'do-not-reply', 'root', 'avibe-support', 'av-ibe']) {
      expect(validateMailboxName(reserved, snapshot, 'scout', now)).toEqual({ error: 'name_reserved' });
    }
    expect(validateMailboxName('support', snapshot, 'scout', now)).toBeNull();
    expect(validateMailboxName('helper', snapshot, 'scout', now)).toEqual({ error: 'name_taken', bot: 'main' });
    expect(validateMailboxName('held-name', snapshot, 'scout', now)).toEqual({
      error: 'name_kept',
      bot: 'product',
      until: '2027-01-23T00:00:00Z',
    });
    // Same Bot can reclaim its own held name; another Bot can take an expired one.
    expect(validateMailboxName('held-name', snapshot, 'product', now)).toBeNull();
    expect(validateMailboxName('expired-name', snapshot, 'scout', now)).toBeNull();
    expect(validateMailboxName('ok-name-2', snapshot, 'scout', now)).toBeNull();

    expect(hasAnyOpenMailbox(snapshot)).toBe(true);
    expect(isLastOpenMailbox(snapshot, 'main')).toBe(false);
    expect(isLastOpenMailbox({ available: true, avibe: 'studio', bots: [snapshot.bots[0]] }, 'main')).toBe(true);
  });

  it('formats held-until dates cleanly in local calendar date for zh and en', () => {
    const localMidday = new Date(2027, 0, 23, 12, 0, 0).toISOString();
    expect(formatMailboxHeldUntil(localMidday, 'zh')).toBe('1 月 23 日');
    expect(formatMailboxHeldUntil(localMidday, 'en')).toBe('Jan 23');
  });

  it('marks unstructured non-403 errors (502 HTML, bare 503, broken 200) as noServerAnswer, while keeping structured refusals as server answers', async () => {
    const client = createPartnerMailboxClient();

    apiFetchMock.mockResolvedValueOnce(new Response('<html>502 Bad Gateway</html>', { status: 502 }));
    await expect(client.openMailbox({ bot: 'main', name: 'main' })).rejects.toMatchObject({
      name: 'PartnerMailboxApiError',
      noServerAnswer: true,
    });

    apiFetchMock.mockResolvedValueOnce(new Response('', { status: 503 }));
    await expect(client.closeMailbox({ bot: 'main' })).rejects.toMatchObject({
      name: 'PartnerMailboxApiError',
      noServerAnswer: true,
    });

    apiFetchMock.mockResolvedValueOnce(new Response('not-json', { status: 200 }));
    await expect(client.changeName({ bot: 'main', name: 'main', writes_from: true })).rejects.toMatchObject({
      name: 'PartnerMailboxApiError',
      noServerAnswer: true,
    });

    apiFetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ error: 'later' }), { status: 503 }),
    );
    await expect(client.openMailbox({ bot: 'main', name: 'main' })).rejects.toMatchObject({
      name: 'PartnerMailboxApiError',
      refusal: { error: 'later' },
      noServerAnswer: false,
    });
  });
});
