/** @vitest-environment jsdom */
import { afterEach, beforeEach, describe, expect, it } from 'vitest';

import { setLocalSnapshotPrincipal } from './localSnapshots';
import {
  claimUnacknowledgedSends,
  rememberSend,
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
