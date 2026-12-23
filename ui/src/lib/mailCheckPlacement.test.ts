import { describe, expect, it } from 'vitest';

import type { MailCheckCard, WorkbenchMessage } from '@/context/ApiContext';
import {
  isMailCheckBlockRetentionExpired,
  MAIL_CHECK_BLOCK_RETENTION_MS,
  placeMailChecks,
} from './mailCheckPlacement';

const msg = (id: string, created_at: string): WorkbenchMessage =>
  ({
    id,
    session_id: 'ses_release',
    author: 'agent',
    type: 'text',
    content: { text: id },
    metadata: {},
    created_at,
    updated_at: created_at,
    delivered_at: null,
    read_at: null,
  }) as unknown as WorkbenchMessage;

const check = (over: Partial<MailCheckCard> = {}): MailCheckCard => ({
  instance_id: 'inst-harbor',
  key_id: 'key-1',
  address: 'harbor.avibe.email',
  cause: 'key',
  can_confirm: true,
  state: 'open',
  letters: 2,
  placed_at: '2026-12-23T06:00:00Z',
  answered_at: null,
  bot: { handle: 'release', session_id: 'ses_release', name: 'Release lead' },
  ...over,
});

describe('placeMailChecks', () => {
  it('places checks at the end when the chat is empty or placed_at is after the last message', () => {
    const c1 = check({ instance_id: 'a', placed_at: '2026-12-23T06:00:00Z' });
    const c2 = check({ instance_id: 'b', placed_at: '2026-12-23T06:05:00Z' });
    const onEmpty = placeMailChecks([], [c2, c1]);
    expect(onEmpty.atEnd.map((c) => c.instance_id)).toEqual(['a', 'b']);

    const messages = [msg('m1', '2026-12-23T05:00:00Z'), msg('m2', '2026-12-23T05:30:00Z')];
    const placed = placeMailChecks(messages, [c2, c1]);
    expect(placed.atEnd.map((c) => c.instance_id)).toEqual(['a', 'b']);
    expect(placed.beforeFirst).toEqual([]);
    expect(placed.afterMessageId.size).toBe(0);
  });

  it('anchors a check immediately after the last message at or before placed_at', () => {
    const messages = [
      msg('m1', '2026-12-23T05:00:00Z'),
      msg('m2', '2026-12-23T05:30:00Z'),
      msg('m3', '2026-12-23T06:30:00Z'),
    ];
    const mid = check({ instance_id: 'mid', placed_at: '2026-12-23T05:45:00Z' });
    const placed = placeMailChecks(messages, [mid]);
    expect(placed.afterMessageId.get('m2')).toEqual([mid]);
    expect(placed.atEnd).toEqual([]);
    expect(placed.beforeFirst).toEqual([]);
  });

  it('places pre-window checks in beforeFirst when !hasOlder and in aboveWindowOpen for open cards when hasOlder', () => {
    const messages = [msg('m2', '2026-12-23T06:00:00Z'), msg('m3', '2026-12-23T06:30:00Z')];
    const openOld = check({ instance_id: 'open-old', state: 'open', placed_at: '2026-12-23T05:00:00Z' });
    const keptOld = check({ instance_id: 'kept-old', state: 'kept', placed_at: '2026-12-23T05:10:00Z' });

    const full = placeMailChecks(messages, [openOld, keptOld], { hasOlder: false });
    expect(full.beforeFirst.map((c) => c.instance_id)).toEqual(['open-old', 'kept-old']);
    expect(full.aboveWindowOpen).toEqual([]);

    const windowed = placeMailChecks(messages, [openOld, keptOld], { hasOlder: true });
    expect(windowed.beforeFirst).toEqual([]);
    expect(windowed.aboveWindowOpen.map((c) => c.instance_id)).toEqual(['open-old']);
  });
});

describe('isMailCheckBlockRetentionExpired', () => {
  it('expires exactly 14 days after answered_at', () => {
    const answeredAt = '2026-12-01T00:00:00Z';
    const answeredMs = Date.parse(answeredAt);
    expect(isMailCheckBlockRetentionExpired(null, answeredMs + MAIL_CHECK_BLOCK_RETENTION_MS)).toBe(false);
    expect(isMailCheckBlockRetentionExpired(answeredAt, answeredMs + MAIL_CHECK_BLOCK_RETENTION_MS - 1)).toBe(false);
    expect(isMailCheckBlockRetentionExpired(answeredAt, answeredMs + MAIL_CHECK_BLOCK_RETENTION_MS)).toBe(true);
  });
});
