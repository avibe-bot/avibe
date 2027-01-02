/** @vitest-environment jsdom */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { setLocalSnapshotPrincipal } from './localSnapshots';
import {
  claimUnacknowledgedSends,
  isChatOpen,
  onSendReleased,
  rememberSend,
  releaseSend,
  settleSend,
  UNACKNOWLEDGED_SEND_PREFIX,
  unacknowledgedSends,
  type UnacknowledgedSend,
} from './unacknowledgedSends';

const SESSION = 'ses_legacy_record';

beforeEach(() => {
  window.localStorage.clear();
  setLocalSnapshotPrincipal('remote:user-a');
});

afterEach(() => {
  setLocalSnapshotPrincipal(null);
  window.localStorage.clear();
});

describe('unacknowledgedSends legacy boundReply compatibility', () => {
  it('parses an old stored record carrying boundReply, strips boundReply, and keeps its text and attachments', async () => {
    const key = `${UNACKNOWLEDGED_SEND_PREFIX}${encodeURIComponent(SESSION)}:${encodeURIComponent('cli_old_1')}`;
    const attachment = {
      token: 'tok_1',
      name: 'notes.md',
      mime: 'text/markdown',
      size: 1200,
      kind: 'file' as const,
      url: '/api/media/tok_1',
    };
    window.localStorage.setItem(key, JSON.stringify({
      version: 1,
      sessionId: SESSION,
      clientId: 'cli_old_1',
      principal: 'remote:user-a',
      text: '写前四项，第五项并进第二项。',
      attachments: [attachment],
      sentAt: 1_766_400_000_000,
      boundReply: {
        sessionId: SESSION,
        messageId: 'm2',
        subject: '2.4 的更新公告写哪几项',
        revision: 'c'.repeat(64),
        operationId: 'op-old-123',
      },
    }));

    const records = await unacknowledgedSends(SESSION);
    expect(records).toEqual([
      {
        version: 1,
        sessionId: SESSION,
        clientId: 'cli_old_1',
        principal: 'remote:user-a',
        text: '写前四项，第五项并进第二项。',
        attachments: [attachment],
        sentAt: 1_766_400_000_000,
      },
    ]);
    expect('boundReply' in records[0]!).toBe(false);

    const claimed: UnacknowledgedSend[] = [];
    await claimUnacknowledgedSends(SESSION, (send) => {
      claimed.push(send);
      return true;
    });
    expect(claimed).toHaveLength(1);
    expect('boundReply' in claimed[0]!).toBe(false);
    expect(claimed[0]!.text).toBe('写前四项，第五项并进第二项。');
    expect(window.localStorage.getItem(key)).toBeNull();
  });

  it('tolerates a malformed legacy boundReply field without losing the draft words', async () => {
    const key = `${UNACKNOWLEDGED_SEND_PREFIX}${encodeURIComponent(SESSION)}:${encodeURIComponent('cli_old_2')}`;
    window.localStorage.setItem(key, JSON.stringify({
      version: 1,
      sessionId: SESSION,
      clientId: 'cli_old_2',
      principal: 'remote:user-a',
      text: 'keep these words',
      attachments: [],
      sentAt: 1_766_400_000_001,
      boundReply: { broken: true },
    }));

    const records = await unacknowledgedSends(SESSION);
    expect(records).toHaveLength(1);
    expect(records[0]!.text).toBe('keep these words');
    expect('boundReply' in records[0]!).toBe(false);
  });

  it('never writes boundReply when remembering a new send', () => {
    const extra = {
      sessionId: SESSION,
      clientId: 'cli_new_1',
      text: 'ordinary message',
      attachments: [],
      boundReply: { messageId: 'm2' },
    } as Parameters<typeof rememberSend>[0];

    rememberSend(extra);
    try {
      const key = `${UNACKNOWLEDGED_SEND_PREFIX}${encodeURIComponent(SESSION)}:${encodeURIComponent('cli_new_1')}`;
      const stored = JSON.parse(window.localStorage.getItem(key) ?? '{}') as Record<string, unknown>;
      expect(stored.text).toBe('ordinary message');
      expect('boundReply' in stored).toBe(false);
    } finally {
      settleSend(SESSION, 'cli_new_1');
    }
  });
});

describe('a send that did not go and that the composer cannot take back', () => {
  it('is no longer taken for one still out, and keeps its words and passages', async () => {
    const passage = { message_id: 'm1', text: '> this' } as never;
    rememberSend({ sessionId: SESSION, clientId: 'cli_kept', text: 'the first one', attachments: [], passages: [passage] });
    expect(await unacknowledgedSends(SESSION)).toEqual([]);
    const told = vi.fn();
    const other = vi.fn();
    const stop = onSendReleased(SESSION, told);
    const stopOther = onSendReleased('ses_other', other);
    expect(releaseSend(SESSION, 'cli_kept')).toBe(true);
    await vi.waitFor(() => expect(told).toHaveBeenCalledTimes(1));
    expect(other).not.toHaveBeenCalled();
    expect(isChatOpen(SESSION)).toBe(true);
    stop();
    stopOther();
    expect(isChatOpen(SESSION)).toBe(false);
    expect(await unacknowledgedSends(SESSION)).toMatchObject([{ clientId: 'cli_kept', text: 'the first one', passages: [passage] }]);
  });

  it('says so when nothing of it was kept', () => {
    setLocalSnapshotPrincipal(null);
    rememberSend({ sessionId: SESSION, clientId: 'cli_none', text: 'the first one', attachments: [] });
    expect(releaseSend(SESSION, 'cli_none')).toBe(false);
  });
});

describe('a send left by a page that is gone', () => {
  // The browser's own lock manager, which all its pages share.
  const held = new Set<string>();
  const request = async (name: string, options: unknown, callback?: (lock: unknown) => unknown) => {
    const run = callback ?? (options as (lock: unknown) => unknown);
    if (callback && held.has(name)) return run(null);
    held.add(name);
    try {
      return await run({ name });
    } finally {
      held.delete(name);
    }
  };
  const key = `${UNACKNOWLEDGED_SEND_PREFIX}${encodeURIComponent(SESSION)}:cli_1`;
  const record = JSON.stringify({ version: 1, sessionId: SESSION, clientId: 'cli_1', principal: 'remote:user-a', text: 'Only once', attachments: [], sentAt: 1 });

  beforeEach(() => {
    vi.useFakeTimers();
    vi.stubGlobal('navigator', { locks: { request, query: async () => ({ held: [], pending: [] }) } });
    window.localStorage.setItem(key, record);
  });
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    held.clear();
  });

  it('is given back once, also to a page that still reads the record after it was deleted', async () => {
    const first = vi.fn(() => true);
    const second = vi.fn(() => true);
    await claimUnacknowledgedSends(SESSION, first);
    // Another process: its copy of the storage has not heard of the deletion yet.
    window.localStorage.setItem(key, record);
    await claimUnacknowledgedSends(SESSION, second);
    expect(first).toHaveBeenCalledTimes(1);
    expect(second).not.toHaveBeenCalled();
    // Held for a while only: a lock keeps a page out of the browser's Back memory.
    vi.advanceTimersByTime(60_000);
    await vi.waitFor(() => expect(held.size).toBe(0));
  });

  it.each([
    ['could not take it', () => false],
    ['failed on it', () => { throw new Error('no composer'); }],
  ])('stays for the next page when this one %s', async (_name, decide) => {
    await claimUnacknowledgedSends(SESSION, decide).catch(() => undefined);
    await vi.waitFor(() => expect(held.size).toBe(0));
    const next = vi.fn(() => true);
    await claimUnacknowledgedSends(SESSION, next);
    expect(next).toHaveBeenCalledTimes(1);
    expect(window.localStorage.getItem(key)).toBeNull();
  });
});
