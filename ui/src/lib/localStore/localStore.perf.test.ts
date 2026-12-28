// @vitest-environment jsdom
import 'fake-indexeddb/auto';

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const platform = vi.hoisted(() => ({ standalone: false, ios: false }));
vi.mock('../platform', () => ({ isStandalonePwa: () => platform.standalone, isIosDevice: () => platform.ios }));

import type { WorkbenchMessage, WorkbenchSession } from '../../context/ApiContext';
import { clearLocalSnapshots, setLocalSnapshotPrincipal } from '../localSnapshots';
import {
  beginLocalStoreRead,
  knownLocalStoreChat,
  noteLocalStoreStreamGap,
  noteLocalStoreStreamState,
  readLocalStoreChat,
  readLocalStoreWindow,
  recordLocalStorePage,
  recordLocalStoreStreamRow,
  type LocalStoreChatChrome,
} from '.';

const at = (n: number) => `2026-11-05T00:${String(Math.floor(n / 60)).padStart(2, '0')}:${String(n % 60).padStart(2, '0')}.000000Z`;
const row = (n: number, extra: Partial<WorkbenchMessage> = {}, sessionId = 'ses_a'): WorkbenchMessage => ({
  id: `msg_${sessionId}_${String(n).padStart(3, '0')}`,
  scope_id: null,
  session_id: sessionId,
  platform: 'avibe',
  author: 'agent',
  type: 'result',
  source: 'agent',
  author_id: null,
  author_name: null,
  native_message_id: null,
  parent_native_message_id: null,
  text: `row ${n}`,
  content: {},
  metadata: {},
  created_at: at(n),
  updated_at: at(n),
  delivered_at: null,
  read_at: null,
  ...extra,
});
const rows = (from: number, to: number, sessionId = 'ses_a') =>
  Array.from({ length: to - from + 1 }, (_, i) => row(from + i, {}, sessionId));
const session = (id = 'ses_a', lastActive = 1) =>
  ({ id, title: id, status: 'active', pinned: false, last_active_at: at(lastActive), updated_at: at(lastActive) }) as WorkbenchSession;
const chrome: LocalStoreChatChrome = {
  agents: [{ id: 'agent-vibey', name: 'vibey' }],
  default_agent_name: 'vibey',
  can_chat: true,
  chat_message_font_size: 16,
};
const SETTLE = { timeout: 10_000, interval: 25 };

beforeEach(() => {
  setLocalSnapshotPrincipal('remote:alice');
  noteLocalStoreStreamState(true);
});

afterEach(async () => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  setLocalSnapshotPrincipal(null);
  await clearLocalSnapshots();
  window.localStorage.clear();
});

describe('localStore IndexedDB I/O optimizations', () => {
  it('drops a row that was taken away from memory in the moment it leaves the disk, a read under way included', async () => {
    await recordLocalStorePage(
      beginLocalStoreRead('ses_a'),
      { kind: 'tail' },
      { messages: rows(1, 5), next_before_id: null },
      session('ses_a', 5),
      chrome,
    );
    await vi.waitFor(() => expect(knownLocalStoreChat('ses_a')?.messages).toHaveLength(5), SETTLE);
    const known = () => knownLocalStoreChat('ses_a')?.messages.map((message) => message.id);
    // A read of the whole chat goes out just before.
    const reading = readLocalStoreChat('ses_a');
    await recordLocalStoreStreamRow({ id: row(3).id, session_id: 'ses_a', removed: true } as WorkbenchMessage);
    const left = [1, 2, 4, 5].map((n) => row(n).id);
    expect(known()).toEqual(left);
    await reading;
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(known()).toEqual(left);
  });

  it('patches hot RAM cache incrementally and coalesces rapid stream writes into one transaction without loadHot cursor reads', async () => {
    await recordLocalStorePage(
      beginLocalStoreRead('ses_a'),
      { kind: 'tail' },
      { messages: rows(1, 49), next_before_id: null },
      session('ses_a', 49),
      chrome,
    );
    await vi.waitFor(() => expect(knownLocalStoreChat('ses_a')?.messages).toHaveLength(49), SETTLE);
    expect(knownLocalStoreChat('ses_a')?.next_before_id).toBeNull();

    const openCursorSpy = vi.spyOn(IDBIndex.prototype, 'openCursor');
    const txSpy = vi.spyOn(IDBDatabase.prototype, 'transaction');

    // Burst: row 50 created then updated 4 times, plus row 51 pushing past the 50-row hot window.
    await Promise.all([
      recordLocalStoreStreamRow(row(50, { text: 'draft 1' })),
      recordLocalStoreStreamRow(row(50, { text: 'draft 2' })),
      recordLocalStoreStreamRow(row(50, { text: 'draft 3' })),
      recordLocalStoreStreamRow(row(50, { text: 'final 50' })),
      recordLocalStoreStreamRow(row(51, { text: 'final 51' })),
    ]);

    // Zero loadHot cursor reads on the hot-cache hit path.
    expect(openCursorSpy).not.toHaveBeenCalled();
    // All 5 rapid stream events coalesced into a single readwrite transaction.
    const writeTxs = txSpy.mock.calls.filter(([, mode]) => mode === 'readwrite');
    expect(writeTxs).toHaveLength(1);

    const hot = knownLocalStoreChat('ses_a');
    expect(hot?.messages).toHaveLength(50);
    expect(hot?.messages[0]?.id).toBe(row(2).id);
    expect(hot?.messages[48]?.text).toBe('final 50');
    expect(hot?.messages[49]?.text).toBe('final 51');
    // Window overflowed past 50 rows, so next_before_id now points to the oldest in-window row.
    expect(hot?.next_before_id).toBe(row(2).id);

    // Explicit read immediately flushes a queued stream write without waiting for the batch timer.
    void recordLocalStoreStreamRow(row(52, { text: 'flushed on read' }));
    const window = await readLocalStoreWindow('ses_a', { limit: 5 });
    expect(window?.messages.at(-1)?.text).toBe('flushed on read');

    // A stream gap makes the next streamed row non-contiguous, dropping it from the hot cache.
    noteLocalStoreStreamGap();
    await recordLocalStoreStreamRow(row(55, { text: 'after gap' }));
    expect(knownLocalStoreChat('ses_a')).toBeNull();
  });

  it('reuses inReach rows in recordLocalStorePage without redundant messages.get round-trips', async () => {
    const pageRows = rows(1, 50);
    await recordLocalStorePage(
      beginLocalStoreRead('ses_a'),
      { kind: 'tail' },
      { messages: pageRows, next_before_id: null },
      session('ses_a', 50),
      chrome,
    );
    await vi.waitFor(() => expect(knownLocalStoreChat('ses_a')?.messages).toHaveLength(50), SETTLE);

    const origGet = IDBObjectStore.prototype.get;
    let messageGets = 0;
    vi.spyOn(IDBObjectStore.prototype, 'get').mockImplementation(function (this: IDBObjectStore, ...args) {
      if (this.name === 'messages') messageGets += 1;
      return origGet.apply(this, args);
    });

    await recordLocalStorePage(
      beginLocalStoreRead('ses_a'),
      { kind: 'tail' },
      { messages: pageRows.map((m) => ({ ...m, text: `${m.text} updated` })), next_before_id: null },
      session('ses_a', 50),
      chrome,
    );

    expect(messageGets).toBe(0);
    const window = await readLocalStoreWindow('ses_a', { limit: 50 });
    expect(window?.messages[0]?.text).toBe('row 1 updated');
    expect(window?.messages[49]?.text).toBe('row 50 updated');
  });

  it('eagerly fills only the top recent sessions at boot and defers older sessions to idle', async () => {
    for (let i = 1; i <= 10; i += 1) {
      const sid = `ses_${String(i).padStart(2, '0')}`;
      await recordLocalStorePage(
        beginLocalStoreRead(sid),
        { kind: 'tail' },
        { messages: [row(i, {}, sid)], next_before_id: null },
        session(sid, i),
        chrome,
      );
    }

    const idleQueue: Array<() => void> = [];
    vi.stubGlobal('requestIdleCallback', (cb: () => void) => {
      idleQueue.push(cb);
      return idleQueue.length;
    });
    vi.stubGlobal('cancelIdleCallback', () => {});

    vi.resetModules();
    const freshSnapshots = await import('../localSnapshots');
    const freshStore = await import('.');
    freshSnapshots.setLocalSnapshotPrincipal('remote:alice');

    // Top 6 most recent (ses_05..ses_10) are loaded eagerly; older ones wait for idle.
    await vi.waitFor(() => expect(freshStore.knownLocalStoreChat('ses_10')).not.toBeNull(), SETTLE);
    for (let i = 5; i <= 10; i += 1) {
      expect(freshStore.knownLocalStoreChat(`ses_${String(i).padStart(2, '0')}`)).not.toBeNull();
    }
    for (let i = 1; i <= 4; i += 1) {
      expect(freshStore.knownLocalStoreChat(`ses_${String(i).padStart(2, '0')}`)).toBeNull();
    }
    expect(idleQueue.length).toBeGreaterThan(0);

    // Running idle callbacks backfills the deferred sessions.
    while (idleQueue.length > 0) {
      idleQueue.shift()!();
      await new Promise((resolve) => setTimeout(resolve, 20));
    }
    await vi.waitFor(() => expect(freshStore.knownLocalStoreChat('ses_01')).not.toBeNull(), SETTLE);
    for (let i = 1; i <= 10; i += 1) {
      expect(freshStore.knownLocalStoreChat(`ses_${String(i).padStart(2, '0')}`)).not.toBeNull();
    }
    freshSnapshots.setLocalSnapshotPrincipal(null);
  });

  it('preserves fresh page removals and chrome updates in hot cache when a stream row arrives during page write', async () => {
    await recordLocalStorePage(
      beginLocalStoreRead('ses_a', Date.now() - 2000),
      { kind: 'tail' },
      { messages: rows(1, 3), next_before_id: null },
      session('ses_a', 3),
      chrome,
    );
    await vi.waitFor(() => expect(knownLocalStoreChat('ses_a')?.messages).toHaveLength(3), SETTLE);

    // Queue a newer stream row right when recordLocalStorePage opens its write
    // transaction, so the page's refreshHot -> readAsReader flushes row 4 right
    // before reading the updated page from disk.
    const origTx = IDBDatabase.prototype.transaction;
    let streamWrite: Promise<void> | null = null;
    vi.spyOn(IDBDatabase.prototype, 'transaction').mockImplementation(function (this: IDBDatabase, storeNames, mode, options) {
      if (!streamWrite && mode === 'readwrite' && Array.isArray(storeNames) && storeNames.includes('messages')) {
        streamWrite = recordLocalStoreStreamRow(row(4, { text: 'streamed 4' }));
      }
      return origTx.call(this, storeNames, mode, options);
    });

    await recordLocalStorePage(
      beginLocalStoreRead('ses_a', Date.now() - 500),
      { kind: 'tail' },
      { messages: [row(1), row(3)], next_before_id: null },
      { ...session('ses_a', 3), title: 'updated title' },
      { ...chrome, default_agent_name: 'claude' },
    );
    expect(streamWrite).not.toBeNull();
    await streamWrite;

    await vi.waitFor(() => {
      const hot = knownLocalStoreChat('ses_a');
      expect(hot?.session.title).toBe('updated title');
      expect(hot?.chrome.default_agent_name).toBe('claude');
      expect(hot?.messages.map((m) => m.id)).toEqual([row(1).id, row(3).id, row(4).id]);
    }, SETTLE);
  });

  it('preserves tail coverage for a row that arrived on a live stream right before a disconnect within the flush window', async () => {
    await recordLocalStorePage(
      beginLocalStoreRead('ses_a'),
      { kind: 'tail' },
      { messages: rows(1, 3), next_before_id: null },
      session('ses_a', 3),
      chrome,
    );
    await vi.waitFor(() => expect(knownLocalStoreChat('ses_a')?.messages).toHaveLength(3), SETTLE);

    // Row 4 arrives while the stream is still live, then the stream drops
    // before the 50ms coalescing timer fires.
    const arrivedBeforeDrop = recordLocalStoreStreamRow(row(4, { text: 'before drop' }));
    noteLocalStoreStreamState(false);
    await arrivedBeforeDrop;

    const window = await readLocalStoreWindow('ses_a', { limit: 10 });
    expect(window?.messages.map((m) => m.id)).toEqual(rows(1, 4).map((m) => m.id));
    expect(window?.contiguous).toBe(true);
    expect(knownLocalStoreChat('ses_a')?.messages.map((m) => m.id)).toEqual(rows(1, 4).map((m) => m.id));
  });

  it('bounds explicit flushStreamRows to already-queued writes so continuous stream arrivals do not starve reads', async () => {
    await recordLocalStorePage(
      beginLocalStoreRead('ses_a'),
      { kind: 'tail' },
      { messages: [row(1, {}, 'ses_a')], next_before_id: null },
      session('ses_a', 1),
      chrome,
    );
    await recordLocalStorePage(
      beginLocalStoreRead('ses_b'),
      { kind: 'tail' },
      { messages: [row(1, {}, 'ses_b')], next_before_id: null },
      session('ses_b', 1),
      chrome,
    );
    await vi.waitFor(() => {
      expect(knownLocalStoreChat('ses_a')).not.toBeNull();
      expect(knownLocalStoreChat('ses_b')).not.toBeNull();
    }, SETTLE);

    const origTx = IDBDatabase.prototype.transaction;
    let streamWriteTxsBeforeRead = 0;
    let readOpened = false;
    let extraEnqueued = 0;
    vi.spyOn(IDBDatabase.prototype, 'transaction').mockImplementation(function (this: IDBDatabase, storeNames, mode, options) {
      if (mode === 'readonly' && Array.isArray(storeNames) && storeNames.includes('messages')) {
        readOpened = true;
      }
      if (!readOpened && mode === 'readwrite' && Array.isArray(storeNames) && storeNames.includes('messages')) {
        streamWriteTxsBeforeRead += 1;
        // Simulate continuous arrivals in an unrelated session while the flush tx is running.
        if (extraEnqueued < 3) {
          extraEnqueued += 1;
          void recordLocalStoreStreamRow(row(10 + extraEnqueued, { text: `late ${extraEnqueued}` }, 'ses_b'));
        }
      }
      return origTx.call(this, storeNames, mode, options);
    });

    const first = recordLocalStoreStreamRow(row(2, { text: 'queued before read' }, 'ses_b'));
    const window = await readLocalStoreWindow('ses_a', { limit: 10 });
    expect(window?.messages).toHaveLength(1);
    // Only the single batch already queued before the read flushed ahead of it;
    // the later arrivals stayed deferred instead of blocking the read loop.
    expect(streamWriteTxsBeforeRead).toBe(1);
    await first;
    // The deferred late arrivals still commit on the next scheduled batch.
    await vi.waitFor(async () => {
      const bWindow = await readLocalStoreWindow('ses_b', { limit: 10 });
      expect(bWindow?.messages.map((m) => m.id)).toContain(row(11, {}, 'ses_b').id);
    }, SETTLE);
  });
});
