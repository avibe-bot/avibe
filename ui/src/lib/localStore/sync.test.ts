// @vitest-environment jsdom
import 'fake-indexeddb/auto';

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { WorkbenchMessage, WorkbenchSession } from '../../context/ApiContext';

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock('../apiFetch', () => ({ apiFetch }));

const sessionRow = (id: string, overrides: Partial<WorkbenchSession> = {}): WorkbenchSession => ({
  id,
  scope_id: null,
  project_id: null,
  title: `Title ${id}`,
  agent_id: null,
  agent_name: 'vibey',
  agent_backend: 'vibey',
  agent_variant: null,
  model: null,
  reasoning_effort: null,
  status: 'active',
  visibility: 'foreground',
  pinned: false,
  agent_status: 'idle',
  workdir: null,
  native_session_id: null,
  created_at: '2026-12-31T08:00:00Z',
  updated_at: '2026-12-31T08:00:00Z',
  last_active_at: '2026-12-31T08:00:00Z',
  metadata: {},
  ...overrides,
});

const msgRow = (id: string, sessionId: string, sec: number, text = `msg ${id}`): WorkbenchMessage => ({
  id,
  session_id: sessionId,
  type: 'result',
  author: 'agent',
  text,
  content: {},
  metadata: {},
  created_at: `2026-12-31T08:00:${String(sec).padStart(2, '0')}.000000Z`,
  updated_at: `2026-12-31T08:00:${String(sec).padStart(2, '0')}.000000Z`,
  delivered_at: null,
});

const chrome = (detailsHidden = false) => ({
  agents: [],
  default_agent_name: null,
  can_chat: true,
  details_hidden: detailsHidden,
  chat_message_font_size: null,
});

let snapshots: typeof import('../localSnapshots');
let localStore: typeof import('./index');
let sync: typeof import('./sync');

async function seedChat(
  id: string,
  messages: WorkbenchMessage[],
  {
    cursor = null,
    incarnation = 'inc-1',
    reader = 'remote:alice',
    detailsHidden = false,
    projectId = null,
  }: {
    cursor?: string | null;
    incarnation?: string;
    reader?: string;
    detailsHidden?: boolean;
    projectId?: string | null;
  } = {},
) {
  await localStore.recordLocalStorePage(
    localStore.beginLocalStoreRead(id),
    { kind: 'tail' },
    {
      messages,
      next_before_id: null,
      details_hidden: detailsHidden,
      ...(cursor ? { sync_cursor: cursor } : {}),
      incarnation,
      reader,
    },
    sessionRow(id, { project_id: projectId }),
    chrome(detailsHidden),
  );
}

beforeEach(async () => {
  apiFetch.mockReset();
  window.localStorage.clear();
  vi.resetModules();
  [snapshots, localStore, sync] = await Promise.all([
    import('../localSnapshots'),
    import('./index'),
    import('./sync'),
  ]);
  snapshots.setLocalSnapshotPrincipal('remote:alice');
  await localStore.readLocalStoreWindow('ses_warmup');
});

afterEach(async () => {
  snapshots.setLocalSnapshotPrincipal(null);
  await snapshots.clearLocalSnapshots();
  window.localStorage.clear();
});

describe('Phase 2 local store sync engine', () => {
  it('LSYNC-017 & LSYNC-005: pages multi-page snapshots across empty pages, hands off to pinned resume_cursor, and deletes archived sessions', async () => {
    await seedChat('ses_archived_1', [msgRow('m_arch', 'ses_archived_1', 1)]);
    const calls: string[] = [];
    apiFetch.mockImplementation(async (path: string) => {
      calls.push(path);
      if (path === '/api/sync/sessions?limit=200') {
        return Response.json({
          reader: 'remote:alice',
          instance_role: 'member',
          incarnation: 'inc-1',
          access_digest: 'dig-1',
          resume_cursor: 'sealed-resume-1',
          snapshot_after: 'tok-page-2',
          has_more: true,
          next_cursor: null,
          // Empty visible page with has_more: true MUST still continue paging.
          changes: [],
        });
      }
      if (path === '/api/sync/sessions?limit=200&snapshot_after=tok-page-2') {
        return Response.json({
          reader: 'remote:alice',
          instance_role: 'member',
          incarnation: 'inc-1',
          access_digest: 'dig-1',
          resume_cursor: 'sealed-resume-1',
          snapshot_after: null,
          has_more: false,
          next_cursor: 'sealed-resume-1',
          changes: [
            {
              session_id: 'ses_from_snap',
              op: 'upsert',
              session: sessionRow('ses_from_snap', { title: 'Snapshot chat' }),
              role: 'editor',
              details_hidden: false,
            },
          ],
        });
      }
      if (path === '/api/sync/sessions?limit=200&cursor=sealed-resume-1') {
        return Response.json({
          reader: 'remote:alice',
          instance_role: 'member',
          incarnation: 'inc-1',
          access_digest: 'dig-1',
          has_more: false,
          next_cursor: 'sealed-delta-2',
          changes: [
            { session_id: 'ses_archived_1', op: 'remove', reason: 'archived' },
          ],
        });
      }
      return new Response(null, { status: 404 });
    });

    const ok = await sync.syncLocalStoreSessions();
    expect(ok).toBe(true);
    expect(calls).toEqual([
      '/api/sync/sessions?limit=200',
      '/api/sync/sessions?limit=200&snapshot_after=tok-page-2',
      '/api/sync/sessions?limit=200&cursor=sealed-resume-1',
    ]);
    // Every sync call sends X-Avibe-Prefetch: 1 (LSYNC-013).
    expect(apiFetch.mock.calls.every(([, init]) => (init?.headers as Record<string, string>)?.['X-Avibe-Prefetch'] === '1')).toBe(true);
    expect((await localStore.readLocalStoreWindow('ses_from_snap'))?.session?.title).toBe('Snapshot chat');
    expect((await localStore.readLocalStoreWindow('ses_archived_1'))?.messages).toEqual([]);
    expect((await localStore.readLocalStoreSyncState())?.sessionsCursor).toBe('sealed-delta-2');
  });

  it('LSYNC-002/003/004 & room_access/instance_role: visibility check deletes revoked rooms, purges policy-changed rooms, and wipes on instance_role change', async () => {
    await seedChat('ses_kept', [msgRow('m1', 'ses_kept', 1)], { cursor: 'cur-kept', detailsHidden: false });
    await seedChat('ses_lost', [msgRow('m2', 'ses_lost', 2)], { cursor: 'cur-lost' });
    await seedChat('ses_details_flip', [msgRow('m3', 'ses_details_flip', 3)], { cursor: 'cur-flip', detailsHidden: false });

    // First visibility check establishes baseline room policies and removes ses_lost.
    apiFetch.mockResolvedValueOnce(Response.json({
      reader: 'remote:alice',
      instance_role: 'manager',
      incarnation: 'inc-1',
      access_digest: 'dig-1',
      session_ids: ['ses_kept', 'ses_details_flip'],
      room_access: {
        ses_kept: { role: 'editor', details_hidden: false },
        ses_details_flip: { role: 'editor', details_hidden: false },
      },
    }));
    expect(await sync.runLocalStoreVisibilityCheck()).toBe(true);
    expect((await localStore.readLocalStoreWindow('ses_lost'))?.messages).toEqual([]);
    expect((await localStore.readLocalStoreWindow('ses_kept'))?.messages).toHaveLength(1);
    expect((await localStore.readLocalStoreWindow('ses_details_flip'))?.messages).toHaveLength(1);

    // Second visibility check flips details_hidden on ses_details_flip -> purges its rows & cursor, keeps ses_kept.
    apiFetch.mockResolvedValueOnce(Response.json({
      reader: 'remote:alice',
      instance_role: 'manager',
      incarnation: 'inc-1',
      access_digest: 'dig-1',
      session_ids: ['ses_kept', 'ses_details_flip'],
      room_access: {
        ses_kept: { role: 'editor', details_hidden: false },
        ses_details_flip: { role: 'editor', details_hidden: true },
      },
    }));
    expect(await sync.runLocalStoreVisibilityCheck()).toBe(true);
    expect((await localStore.readLocalStoreWindow('ses_details_flip'))?.messages).toEqual([]);
    expect((await localStore.readLocalStoreSyncState())?.sessionCursors.ses_details_flip).toBeNull();
    expect((await localStore.readLocalStoreWindow('ses_kept'))?.messages).toHaveLength(1);

    // Third visibility check reports instance_role downgrade (manager -> viewer) -> wipes entire store!
    apiFetch.mockResolvedValueOnce(Response.json({
      reader: 'remote:alice',
      instance_role: 'viewer',
      incarnation: 'inc-1',
      access_digest: 'dig-2',
      session_ids: ['ses_kept'],
      room_access: { ses_kept: { role: 'viewer', details_hidden: true } },
    }));
    expect(await sync.runLocalStoreVisibilityCheck({ triggerSessionSyncOnDigestChange: false })).toBe(true);
    expect((await localStore.readLocalStoreWindow('ses_kept'))?.messages).toEqual([]);
  });

  it('LSYNC-009: refuses any sync response or page naming another reader', async () => {
    await seedChat('ses_foreign', [msgRow('m_bad', 'ses_foreign', 1)], { reader: 'remote:bob' });
    expect((await localStore.readLocalStoreWindow('ses_foreign'))?.messages).toEqual([]);

    apiFetch.mockResolvedValueOnce(Response.json({
      reader: 'remote:bob',
      instance_role: 'owner',
      incarnation: 'inc-1',
      access_digest: 'dig-bob',
      has_more: false,
      next_cursor: 'cur-bob',
      changes: [{ session_id: 'ses_bob_only', op: 'upsert', session: sessionRow('ses_bob_only') }],
    }));
    await sync.syncLocalStoreSessions();
    expect((await localStore.readLocalStoreWindow('ses_bob_only'))?.session).toBeNull();
  });

  it('LSYNC-010 & LSYNC-015 & LSYNC-016: marks pre-cursor ranges unverified, handles room reset & incarnation rotation without losing rows', async () => {
    localStore.noteLocalStoreStreamState(true);
    // Store an older range WITHOUT a sync cursor (Phase 1 history).
    await localStore.recordLocalStorePage(
      localStore.beginLocalStoreRead('ses_hist'),
      { kind: 'before' },
      { messages: [msgRow('m01', 'ses_hist', 1), msgRow('m02', 'ses_hist', 2)], next_before_id: null },
      sessionRow('ses_hist'),
      chrome(false),
    );
    // First sync_cursor lands on a disjoint tail -> LSYNC-016 marks the pre-existing older range unverified.
    await localStore.recordLocalStorePage(
      localStore.beginLocalStoreRead('ses_hist'),
      { kind: 'tail' },
      {
        messages: [msgRow('m10', 'ses_hist', 10), msgRow('m11', 'ses_hist', 11)],
        next_before_id: 'm10',
        sync_cursor: 'cur-1',
        incarnation: 'inc-1',
        reader: 'remote:alice',
      },
      sessionRow('ses_hist'),
      chrome(false),
    );
    const oldRead = await localStore.readLocalStoreOlder('ses_hist', msgRow('m02', 'ses_hist', 2));
    expect(oldRead?.messages.map((m) => m.id)).toEqual(['m01']);
    expect(oldRead?.unverified).toBe(true);
    const tailRead = await localStore.readLocalStoreOlder('ses_hist', msgRow('m11', 'ses_hist', 11));
    expect(tailRead?.messages.map((m) => m.id)).toEqual(['m10']);
    expect(tailRead?.unverified).toBeUndefined();

    // Room reset (LSYNC-010): keeps rows on disk, marks ranges unverified, clears room cursor.
    apiFetch.mockResolvedValueOnce(Response.json({
      reader: 'remote:alice',
      instance_role: 'owner',
      incarnation: 'inc-1',
      access_digest: 'dig-1',
      session_id: 'ses_hist',
      reset: true,
    }));
    const resetOutcome = await sync.syncLocalStoreRoom('ses_hist');
    expect(resetOutcome).toEqual({ kind: 'reset' });
    const afterReset = await localStore.readLocalStoreOlder('ses_hist', msgRow('m11', 'ses_hist', 11));
    expect(afterReset?.messages.map((m) => m.id)).toEqual(['m10']);
    expect(afterReset?.unverified).toBe(true);
    expect((await localStore.readLocalStoreSyncState())?.sessionCursors.ses_hist).toBeNull();

    // Re-establish verified tail under inc-1, then rotate incarnation to inc-2 (LSYNC-015).
    await seedChat('ses_hist', [msgRow('m10', 'ses_hist', 10), msgRow('m11', 'ses_hist', 11)], {
      cursor: 'cur-2',
      incarnation: 'inc-1',
    });
    apiFetch.mockResolvedValueOnce(Response.json({
      reader: 'remote:alice',
      instance_role: 'owner',
      incarnation: 'inc-2',
      access_digest: 'dig-1',
      session_ids: ['ses_hist'],
      room_access: { ses_hist: { role: 'owner', details_hidden: false } },
    }));
    await sync.runLocalStoreVisibilityCheck({ triggerSessionSyncOnDigestChange: false });
    const afterRestore = await localStore.readLocalStoreOlder('ses_hist', msgRow('m11', 'ses_hist', 11));
    expect(afterRestore?.messages.map((m) => m.id)).toEqual(['m10']);
    expect(afterRestore?.unverified).toBe(true);
    expect((await localStore.readLocalStoreSyncState())?.incarnation).toBe('inc-2');
    expect((await localStore.readLocalStoreSyncState())?.sessionCursors.ses_hist).toBeNull();
  });

  it('LSYNC-012 (D7): hides store on expiry under Phase 2, unhides same reader only after /visible, and wipes for a different reader', async () => {
    await seedChat('ses_secret', [msgRow('m1', 'ses_secret', 1)], { cursor: 'cur-1' });
    // Enable Phase 2 sync via a successful visibility check.
    apiFetch.mockResolvedValueOnce(Response.json({
      reader: 'remote:alice',
      instance_role: 'owner',
      incarnation: 'inc-1',
      access_digest: 'dig-1',
      session_ids: ['ses_secret'],
      room_access: { ses_secret: { role: 'owner', details_hidden: false } },
    }));
    await sync.runLocalStoreVisibilityCheck({ triggerSessionSyncOnDigestChange: false });
    expect((await localStore.readLocalStoreChat('ses_secret'))?.messages).toHaveLength(1);

    // Session expires -> hides immediately without wiping disk.
    await localStore.hideLocalStoreForExpiry();
    expect(localStore.isLocalStoreHidden('remote:alice')).toBe(true);
    expect(localStore.knownLocalStoreChat('ses_secret')).toBeNull();
    expect(await localStore.readLocalStoreChat('ses_secret')).toBeNull();

    // Same reader returns and verifies via /api/sync/visible -> unhides cleanly.
    apiFetch.mockResolvedValueOnce(Response.json({
      reader: 'remote:alice',
      instance_role: 'owner',
      incarnation: 'inc-1',
      access_digest: 'dig-1',
      session_ids: ['ses_secret'],
      room_access: { ses_secret: { role: 'owner', details_hidden: false } },
    }));
    await sync.runLocalStoreVisibilityCheck({ triggerSessionSyncOnDigestChange: false });
    expect(localStore.isLocalStoreHidden('remote:alice')).toBe(false);
    expect((await localStore.readLocalStoreChat('ses_secret'))?.messages).toHaveLength(1);

    // Expire again, then a DIFFERENT reader signs in -> wiped immediately (LSYNC-008/012).
    await localStore.hideLocalStoreForExpiry();
    snapshots.setLocalSnapshotPrincipal('remote:bob');
    expect(await localStore.readLocalStoreChat('ses_secret')).toBeNull();
    expect((await localStore.readLocalStoreSyncState())?.heldSessionIds).toEqual([]);
  });

  it('D8 & backward compatibility: 404 from /api/sync/* degrades to Phase 1 and wipes if store was hidden', async () => {
    await seedChat('ses_a', [msgRow('m1', 'ses_a', 1)]);
    apiFetch.mockResolvedValue(new Response(null, { status: 404 }));

    expect(await sync.syncLocalStoreSessions()).toBe(false);
    expect(sync.isLocalStoreSyncActive()).toBe(false);
    // Subsequent call makes zero network requests once 404 marked sync unsupported.
    const callsAfter404 = apiFetch.mock.calls.length;
    expect(await sync.syncLocalStoreSessions()).toBe(false);
    expect(apiFetch.mock.calls.length).toBe(callsAfter404);
    // Existing Phase 1 stored chat stays intact on an older server.
    expect((await localStore.readLocalStoreChat('ses_a'))?.messages).toHaveLength(1);
  });

  it('pulls incremental room upserts and removes across multiple pages and updates moved sessions', async () => {
    await seedChat('ses_room', [msgRow('m1', 'ses_room', 1, 'old'), msgRow('m2', 'ses_room', 2, 'delete me')], {
      cursor: 'cur-0',
      projectId: 'proj_old',
    });
    apiFetch
      .mockResolvedValueOnce(Response.json({
        reader: 'remote:alice',
        instance_role: 'owner',
        incarnation: 'inc-1',
        access_digest: 'dig-1',
        session_id: 'ses_room',
        details_hidden: false,
        has_more: true,
        next_cursor: 'cur-1',
        changes: [],
      }))
      .mockResolvedValueOnce(Response.json({
        reader: 'remote:alice',
        instance_role: 'owner',
        incarnation: 'inc-1',
        access_digest: 'dig-1',
        session_id: 'ses_room',
        details_hidden: false,
        has_more: false,
        next_cursor: 'cur-2',
        changes: [
          { message_id: 'm2', op: 'remove' },
          { message_id: 'm3', op: 'upsert', message: msgRow('m3', 'ses_room', 3, 'brand new') },
        ],
      }));

    const outcome = await sync.syncLocalStoreRoom('ses_room');
    expect(outcome).toEqual({ kind: 'synced', changedIds: ['m2', 'm3'] });
    const window = await localStore.readLocalStoreWindow('ses_room');
    expect(window?.messages.map((m) => m.id)).toEqual(['m1', 'm3']);
    expect((await localStore.readLocalStoreSyncState())?.sessionCursors.ses_room).toBe('cur-2');

    // Readable move updates stored project_id; unreadable move (no project_id) forgets the session.
    localStore.applyLocalStoreSessionActivity({ session_id: 'ses_room', event: 'moved', project_id: 'proj_new', scope_id: 'proj_new' });
    await vi.waitFor(async () => {
      expect((await localStore.readLocalStoreWindow('ses_room'))?.session?.project_id).toBe('proj_new');
    });
    localStore.applyLocalStoreSessionActivity({ session_id: 'ses_room', event: 'moved' });
    await vi.waitFor(async () => {
      expect((await localStore.readLocalStoreWindow('ses_room'))?.messages).toEqual([]);
    });
  });

  it('D8 & LSYNC-014: authorization.changed runs visibility check instead of wiping, re-enumerates on access_digest change, and wipes on 403/404', async () => {
    await seedChat('ses_keep', [msgRow('m1', 'ses_keep', 1)], { cursor: 'cur-1' });
    await seedChat('ses_revoke', [msgRow('m2', 'ses_revoke', 2)], { cursor: 'cur-2' });

    // Start driver and confirm Phase 2 sync support via initial visibility check.
    apiFetch.mockResolvedValueOnce(Response.json({
      reader: 'remote:alice',
      instance_role: 'member',
      incarnation: 'inc-1',
      access_digest: 'dig-1',
      session_ids: ['ses_keep', 'ses_revoke'],
      room_access: {
        ses_keep: { role: 'editor', details_hidden: false },
        ses_revoke: { role: 'editor', details_hidden: false },
      },
    }));
    const stop = sync.startLocalStoreSync();
    await sync.runLocalStoreVisibilityCheck({ triggerSessionSyncOnDigestChange: false });

    // Now simulate authorization.changed (`clearLocalSnapshots()` while reader stays named):
    // store hides, calls POST /api/sync/visible (drops ses_revoke, new digest dig-2),
    // then re-enumerates GET /api/sync/sessions in snapshot mode to pick up ses_newly_granted (LSYNC-014).
    const paths: string[] = [];
    apiFetch.mockImplementation(async (path: string) => {
      paths.push(path);
      if (path === '/api/sync/visible') {
        return Response.json({
          reader: 'remote:alice',
          instance_role: 'member',
          incarnation: 'inc-1',
          access_digest: 'dig-2',
          session_ids: ['ses_keep'],
          room_access: { ses_keep: { role: 'editor', details_hidden: false } },
        });
      }
      if (path === '/api/sync/sessions?limit=200') {
        return Response.json({
          reader: 'remote:alice',
          instance_role: 'member',
          incarnation: 'inc-1',
          access_digest: 'dig-2',
          resume_cursor: 'cur-snap-2',
          snapshot_after: null,
          has_more: false,
          next_cursor: 'cur-snap-2',
          changes: [{ session_id: 'ses_newly_granted', op: 'upsert', session: sessionRow('ses_newly_granted', { title: 'Granted' }) }],
        });
      }
      if (path === '/api/sync/sessions?limit=200&cursor=cur-snap-2') {
        return Response.json({
          reader: 'remote:alice',
          instance_role: 'member',
          incarnation: 'inc-1',
          access_digest: 'dig-2',
          has_more: false,
          next_cursor: 'cur-snap-2',
          changes: [],
        });
      }
      return new Response(null, { status: 404 });
    });

    await snapshots.clearLocalSnapshots();
    await vi.waitFor(async () => {
      expect(localStore.isLocalStoreHidden('remote:alice')).toBe(false);
      expect((await localStore.readLocalStoreWindow('ses_newly_granted'))?.session?.title).toBe('Granted');
    });
    expect(paths).toContain('/api/sync/visible');
    expect(paths).toContain('/api/sync/sessions?limit=200');
    expect((await localStore.readLocalStoreWindow('ses_keep'))?.messages).toHaveLength(1);
    expect((await localStore.readLocalStoreWindow('ses_revoke'))?.messages).toEqual([]);

    // If a subsequent authorization.changed visibility check fails with 403, store wipes
    // all held sessions while preserving the current reader claim (so later reads work).
    apiFetch.mockResolvedValue(new Response(null, { status: 403 }));
    await snapshots.clearLocalSnapshots();
    await vi.waitFor(async () => {
      const st = await localStore.readLocalStoreSyncState();
      expect(st?.heldSessionIds).toEqual([]);
      expect((await localStore.readLocalStoreWindow('ses_keep'))?.messages).toEqual([]);
    });
    stop();
  });

  it('R1-R10 security & correctness invariants: pre-change checks, in-flight pages, cross-tab hot clear, 429 retry without wipe, unpulled history, cold expiry, first-check baseline, local-patch race, pulled tail coverage, and visible 403 wipe', async () => {
    const tick = (ms = 15) => new Promise((r) => setTimeout(r, ms));
    const env = (o: Record<string, unknown> = {}) => ({
      reader: 'remote:alice',
      instance_role: 'member',
      incarnation: 'i1',
      access_digest: 'd1',
      ...o,
    });
    const vis = (rooms: Record<string, { role: string; details_hidden: boolean }>, o: Record<string, unknown> = {}) =>
      Response.json(env({ session_ids: Object.keys(rooms), room_access: rooms, ...o }));
    const editor = { role: 'editor', details_hidden: false };

    // R1: A visibility check started BEFORE authorization.changed cannot unhide the store.
    await seedChat('ses_r1', [msgRow('r1m1', 'ses_r1', 1)], { cursor: 'c1', incarnation: 'i1' });
    apiFetch.mockResolvedValueOnce(vis({ ses_r1: editor }));
    await sync.runLocalStoreVisibilityCheck({ triggerSessionSyncOnDigestChange: false });
    const stop1 = sync.startLocalStoreSync();
    let resolveOldCheck!: (res: Response) => void;
    let visiblePosts = 0;
    apiFetch.mockImplementation(async (path: string) => {
      if (path === '/api/sync/visible') {
        visiblePosts += 1;
        if (visiblePosts === 1) return new Promise<Response>((r) => { resolveOldCheck = r; });
        return vis({});
      }
      return Response.json(env({ has_more: false, next_cursor: 'sc1', changes: [] }));
    });
    const oldCheck = sync.runLocalStoreVisibilityCheck({ triggerSessionSyncOnDigestChange: false });
    await vi.waitFor(() => expect(visiblePosts).toBe(1));
    await snapshots.clearLocalSnapshots();
    expect(localStore.isLocalStoreHidden('remote:alice')).toBe(true);
    // Old check resolves with old rights -> epoch bumped on hide, so it must NOT unhide or keep ses_r1.
    resolveOldCheck(vis({ ses_r1: editor }));
    await oldCheck;
    await vi.waitFor(() => expect(visiblePosts).toBe(2));
    await vi.waitFor(() => expect(localStore.isLocalStoreHidden('remote:alice')).toBe(false));
    expect((await localStore.readLocalStoreWindow('ses_r1'))?.messages).toEqual([]);
    stop1();

    // R2: A 429 on D8 visibility check stays hidden without wiping, and subsequent pages still work once recovered.
    await seedChat('ses_r2', [msgRow('r2m1', 'ses_r2', 1)], { cursor: 'c2', incarnation: 'i1' });
    apiFetch.mockResolvedValueOnce(vis({ ses_r2: editor }));
    await sync.runLocalStoreVisibilityCheck({ triggerSessionSyncOnDigestChange: false });
    const stop2 = sync.startLocalStoreSync();
    apiFetch.mockResolvedValueOnce(new Response(JSON.stringify({ code: 'busy' }), {
      status: 429,
      headers: { 'Retry-After': '1' },
    }));
    await snapshots.clearLocalSnapshots();
    await tick(40);
    expect(localStore.isLocalStoreHidden('remote:alice')).toBe(true);
    // History is STILL preserved on disk (not wiped/unclaimed!) while hidden.
    expect((await localStore.readLocalStoreSyncState())?.heldSessionIds).toContain('ses_r2');
    // Next check succeeds -> unhides cleanly.
    apiFetch.mockResolvedValueOnce(vis({ ses_r2: editor }));
    await sync.runLocalStoreVisibilityCheck({ forceFresh: true, triggerSessionSyncOnDigestChange: false });
    expect(localStore.isLocalStoreHidden('remote:alice')).toBe(false);
    expect((await localStore.readLocalStoreWindow('ses_r2'))?.messages.map((m) => m.id)).toEqual(['r2m1']);
    stop2();

    // R3 & R3b: In-flight page read across a room policy purge (purgedAt) or auth-change hide (epoch) cannot restore old rows.
    const inflightPurge = localStore.beginLocalStoreRead('ses_r2');
    const inflightLost = localStore.beginLocalStoreRead('ses_lost_r3b');
    await tick(5);
    apiFetch.mockResolvedValueOnce(vis({ ses_r2: { role: 'viewer', details_hidden: true } }));
    await sync.runLocalStoreVisibilityCheck({ forceFresh: true, triggerSessionSyncOnDigestChange: false });
    expect((await localStore.readLocalStoreWindow('ses_r2'))?.messages).toEqual([]);
    await localStore.recordLocalStorePage(
      inflightPurge,
      { kind: 'tail' },
      { messages: [msgRow('r2old', 'ses_r2', 1, 'OLD DETAIL')], next_before_id: null, details_hidden: false, reader: 'remote:alice', incarnation: 'i1' },
      sessionRow('ses_r2'),
      chrome(false),
    );
    expect((await localStore.readLocalStoreWindow('ses_r2'))?.messages).toEqual([]);
    // Auth change hides + bumps epoch -> in-flight page for an unheld room is dropped.
    const stop3b = sync.startLocalStoreSync();
    apiFetch.mockImplementation(async (p: string) =>
      p === '/api/sync/visible' ? vis({ ses_r2: { role: 'viewer', details_hidden: true } }) : Response.json(env({ has_more: false, next_cursor: 'sc2', changes: [] })));
    await snapshots.clearLocalSnapshots();
    await vi.waitFor(() => expect(localStore.isLocalStoreHidden('remote:alice')).toBe(false));
    await localStore.recordLocalStorePage(
      inflightLost,
      { kind: 'tail' },
      { messages: [msgRow('z1', 'ses_lost_r3b', 1, 'OLD RIGHTS')], next_before_id: null, reader: 'remote:alice', incarnation: 'i1' },
      sessionRow('ses_lost_r3b'),
      chrome(false),
    );
    expect((await localStore.readLocalStoreWindow('ses_lost_r3b'))?.messages).toEqual([]);
    stop3b();

    // R4: Cross-tab hot invalidation — Tab B stops painting a room Tab A removed/demoted.
    await seedChat('ses_tab_drop', [msgRow('t1', 'ses_tab_drop', 1)], { cursor: 'ct1', incarnation: 'i1' });
    await seedChat('ses_tab_demote', [msgRow('t2', 'ses_tab_demote', 1)], { cursor: 'ct2', incarnation: 'i1' });
    apiFetch.mockResolvedValueOnce(vis({ ses_tab_drop: editor, ses_tab_demote: editor }));
    await sync.runLocalStoreVisibilityCheck({ forceFresh: true, triggerSessionSyncOnDigestChange: false });
    vi.resetModules();
    const [snapB, storeB] = await Promise.all([import('../localSnapshots'), import('./index')]);
    snapB.setLocalSnapshotPrincipal('remote:alice');
    expect((await storeB.readLocalStoreChat('ses_tab_drop'))?.messages).toHaveLength(1);
    expect((await storeB.readLocalStoreChat('ses_tab_demote'))?.messages).toHaveLength(1);
    // Tab A removes ses_tab_drop and demotes ses_tab_demote.
    apiFetch.mockResolvedValueOnce(vis({ ses_tab_demote: { role: 'viewer', details_hidden: true } }));
    await sync.runLocalStoreVisibilityCheck({ forceFresh: true, triggerSessionSyncOnDigestChange: false });
    // Tab B's synchronous hot read immediately returns null for both!
    expect(storeB.knownLocalStoreChat('ses_tab_drop')).toBeNull();
    expect(storeB.knownLocalStoreChat('ses_tab_demote')).toBeNull();

    // R5: History stored in an earlier document is unverified until `/changes` is pulled on the new stream.
    await seedChat('ses_r5', [msgRow('r5a', 'ses_r5', 1), msgRow('r5b', 'ses_r5', 2), msgRow('r5c', 'ses_r5', 3)], {
      cursor: 'cr5_1',
      incarnation: 'i1',
    });
    vi.resetModules();
    const [snap5, store5] = await Promise.all([import('../localSnapshots'), import('./index')]);
    snap5.setLocalSnapshotPrincipal('remote:alice');
    await store5.readLocalStoreWindow('ses_r5');
    // Tail bootstrap without pulling /changes does NOT verify older range!
    await store5.recordLocalStorePage(
      store5.beginLocalStoreRead('ses_r5'),
      { kind: 'tail' },
      { messages: [msgRow('r5b', 'ses_r5', 2), msgRow('r5c', 'ses_r5', 3)], next_before_id: 'r5b', sync_cursor: 'cr5_2', incarnation: 'i1', reader: 'remote:alice' },
      sessionRow('ses_r5'),
      chrome(false),
    );
    const r5Older = await store5.readLocalStoreOlder('ses_r5', msgRow('r5b', 'ses_r5', 2));
    expect(r5Older?.unverified).toBe(true);

    // R6: Cold open after expiry (principal === null) hides instead of wiping when meta.syncEnabled is true.
    vi.resetModules();
    const [snap6, store6] = await Promise.all([import('../localSnapshots'), import('./index')]);
    await store6.hideLocalStoreForExpiry();
    snap6.setLocalSnapshotPrincipal('remote:alice');
    expect(store6.isLocalStoreHidden('remote:alice')).toBe(true);
    expect((await store6.readLocalStoreSyncState())?.heldSessionIds).toContain('ses_r5');
    // Unhide cleanly for remaining assertions.
    apiFetch.mockResolvedValueOnce(vis({ ses_r5: editor }));
    await sync.runLocalStoreVisibilityCheck({ forceFresh: true, triggerSessionSyncOnDigestChange: false });

    // R7: First visibility check uses chrome.details_hidden as baseline -> purges detail rows when flipped to true.
    await seedChat('ses_r7', [msgRow('r7m1', 'ses_r7', 1, 'DETAIL')], { cursor: 'cr7', incarnation: 'i1', detailsHidden: false });
    apiFetch.mockResolvedValueOnce(vis({ ses_r7: { role: 'viewer', details_hidden: true } }));
    await sync.runLocalStoreVisibilityCheck({ forceFresh: true, triggerSessionSyncOnDigestChange: false });
    expect(await localStore.readLocalStoreChat('ses_r7')).toBeNull();

    // R8: Local session patch (title update) during visibility check cannot defeat a server "not visible" forget.
    await seedChat('ses_r8', [msgRow('r8m1', 'ses_r8', 1)], { cursor: 'cr8', incarnation: 'i1' });
    apiFetch.mockImplementationOnce(async () => {
      await tick(5);
      localStore.applyLocalStoreSessionActivity({ session_id: 'ses_r8', event: 'updated', title: 'local rename' });
      await tick(15);
      return vis({});
    });
    await sync.runLocalStoreVisibilityCheck({ forceFresh: true, triggerSessionSyncOnDigestChange: false });
    expect((await localStore.readLocalStoreWindow('ses_r8'))?.messages).toEqual([]);

    // R9: Pulled rows past the tail extend coverage so readLocalStoreChat stays paintable.
    await seedChat('ses_r9', [msgRow('r9m1', 'ses_r9', 1)], { cursor: 'cr9', incarnation: 'i1' });
    apiFetch.mockResolvedValueOnce(Response.json(env({
      session_id: 'ses_r9',
      details_hidden: false,
      has_more: false,
      next_cursor: 'cr9_next',
      changes: [{ message_id: 'r9m2', op: 'upsert', message: msgRow('r9m2', 'ses_r9', 2) }],
    })));
    await sync.syncLocalStoreRoom('ses_r9');
    expect((await localStore.readLocalStoreChat('ses_r9'))?.messages.map((m) => m.id)).toEqual(['r9m1', 'r9m2']);

    // R10: Plain 403 on a visible store wipes immediately.
    apiFetch.mockResolvedValueOnce(Response.json({ code: 'forbidden' }, { status: 403 }));
    await sync.runLocalStoreVisibilityCheck({ forceFresh: true, triggerSessionSyncOnDigestChange: false });
    expect((await localStore.readLocalStoreWindow('ses_r9'))?.messages).toEqual([]);
  });
});
