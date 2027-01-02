/* @vitest-environment jsdom */
import 'fake-indexeddb/auto';

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { OWNER_INSTANCE_CAPABILITIES, type SessionInfo } from './sessionInfo';

const HOME_A = 'hm1.aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa';
const HOME_B = 'hm1.bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb';

const remoteSession = (homeMark: string, sub: string): SessionInfo => ({
  remote: true,
  authenticated: true,
  email: `${sub}@example.com`,
  sub,
  author_id: `remote:${sub}`,
  home_mark: homeMark,
  instance_kind: 'personal',
  instance_role: 'owner',
  capabilities: OWNER_INSTANCE_CAPABILITIES,
  authorization_state: 'current',
  session_expires_at: Math.floor(Date.now() / 1000) + 3600,
});

function setDocumentHomeMark(mark: string | null): void {
  for (const el of document.querySelectorAll('meta[name="avibe-home-mark"]')) {
    el.remove();
  }
  if (mark !== null) {
    const meta = document.createElement('meta');
    meta.setAttribute('name', 'avibe-home-mark');
    meta.setAttribute('content', mark);
    document.head.appendChild(meta);
  }
}

/** Load fresh module instances simulating a newly loaded document for ``homeMark``. */
async function freshDocument(homeMark: string | null) {
  vi.resetModules();
  setDocumentHomeMark(homeMark);
  const [
    homeIdentity,
    bootSession,
    localSnapshots,
    draftCache,
    draftPersistence,
    unacked,
    voiceStore,
    apiFetchMod,
    avibeFetchMod,
    voiceConsent,
    pendingTopic,
  ] = await Promise.all([
    import('./homeIdentity'),
    import('./bootSession'),
    import('./localSnapshots'),
    import('./sessionDraftLocalCache'),
    import('./sessionDraftPersistence'),
    import('./unacknowledgedSends'),
    import('./voiceTakeStore'),
    import('./apiFetch'),
    import('./avibeFetch'),
    import('./voiceConsent'),
    import('./pendingTopicCreate'),
  ]);
  return {
    homeIdentity,
    bootSession,
    localSnapshots,
    draftCache,
    draftPersistence,
    unacked,
    voiceStore,
    apiFetchMod,
    avibeFetchMod,
    voiceConsent,
    pendingTopic,
  };
}

beforeEach(async () => {
  window.localStorage.clear();
  window.sessionStorage.clear();
  setDocumentHomeMark(null);
  const { localSnapshots } = await freshDocument(null);
  await localSnapshots.clearLocalSnapshots();
});

afterEach(() => {
  setDocumentHomeMark(null);
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('H3 home + person identity contract', () => {
  it('treats document home mark as early veto on bootSession and iOS avibeReplayedShell, never on setup LAN hosts', async () => {
    const docA = await freshDocument(HOME_A);
    const root = document.createElement('html');
    const sessA = remoteSession(HOME_A, 'alice');
    docA.bootSession.recordBootSession(sessA);

    // Matching document mark allows early showing (replayed shell).
    expect(docA.bootSession.readBootSession()?.home_mark).toBe(HOME_A);
    docA.bootSession.declareReplayedShell(true, root);
    expect(root.dataset.avibeReplayedShell).toBe('1');

    // Mismatched document mark (Home B at same address) vetoes BEFORE paint and does not delete record.
    const docB = await freshDocument(HOME_B);
    expect(docB.bootSession.readBootSession()).toBeNull();
    docB.bootSession.declareReplayedShell(true, root);
    expect(root.dataset.avibeReplayedShell).toBeUndefined();
    expect(window.localStorage.getItem('avibe.boot-session.v1')).not.toBeNull();

    // Missing document mark (cached/old document) vetoes showing for remote v3 boot record.
    const docNone = await freshDocument(null);
    expect(docNone.bootSession.readBootSession()).toBeNull();

    // Setup LAN host (remote: false, author_id: null) is NEVER treated as local.
    expect(docNone.homeIdentity.homeIdentityFromSession({ remote: false, instance_kind: null, author_id: null })).toBeNull();
    expect(docNone.homeIdentity.homeIdentityFromSession({ remote: false, instance_kind: null, author_id: 'local' })).toEqual({
      homeMark: docNone.homeIdentity.LOCAL_HOME_MARK,
      principal: 'local',
    });
  });

  it('isolates marked drafts across homes (same and different account), sends both wire headers, and stops on server mismatch', async () => {
    const docA = await freshDocument(HOME_A);
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );

    const persistenceA = new docA.draftPersistence.SessionDraftPersistence(
      new docA.draftCache.SessionDraftLocalCache(window.localStorage),
    );
    persistenceA.cache('ses_main', 'secret draft for home A');
    persistenceA.flushLocalCache('ses_main');

    const storedKeys = Object.keys(window.localStorage).filter((k) =>
      k.startsWith(docA.draftCache.SESSION_DRAFT_MARKED_MUTATION_PREFIX),
    );
    expect(storedKeys.length).toBe(1);
    const raw = JSON.parse(window.localStorage.getItem(storedKeys[0]!)!);
    expect(raw.homeMark).toBe(HOME_A);
    expect(raw.principal).toBe('remote:alice');

    expect(docA.homeIdentity.originHeadersFor({ homeMark: HOME_A, principal: 'remote:alice' })).toEqual({
      [docA.homeIdentity.ORIGIN_INSTANCE_HEADER]: HOME_A,
      [docA.homeIdentity.ORIGIN_PRINCIPAL_HEADER]: 'remote:alice',
    });
    expect(docA.homeIdentity.originHeadersFor(null)).toEqual({});
    expect(docA.homeIdentity.originHeadersFor({ homeMark: docA.homeIdentity.LOCAL_HOME_MARK, principal: 'local' })).toEqual({});

    // Switch to Home B with the SAME account (remote:alice): Home A's draft is invisible, never sent, never deleted.
    const docB = await freshDocument(HOME_B);
    docB.homeIdentity.recordLiveAuthSession(remoteSession(HOME_B, 'alice'));
    docB.localSnapshots.setLocalSnapshotPrincipal(
      docB.homeIdentity.ownerKeyOf({ homeMark: HOME_B, principal: 'remote:alice' }),
    );
    const persistenceB = new docB.draftPersistence.SessionDraftPersistence(
      new docB.draftCache.SessionDraftLocalCache(window.localStorage),
    );
    const putSpy = vi.fn().mockResolvedValue({ ok: true });
    expect(persistenceB.peek('ses_main')).toBeNull();
    await persistenceB.retryAll(putSpy);
    expect(putSpy).not.toHaveBeenCalled();
    expect(window.localStorage.getItem(storedKeys[0]!)).not.toBeNull();

    // Back on Home A: server origin-mismatch refusal stops retry for good in Home A without deleting storage.
    const docA2 = await freshDocument(HOME_A);
    docA2.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    docA2.localSnapshots.setLocalSnapshotPrincipal(
      docA2.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    const persistenceA2 = new docA2.draftPersistence.SessionDraftPersistence(
      new docA2.draftCache.SessionDraftLocalCache(window.localStorage),
    );
    const refuseSpy = vi.fn().mockResolvedValue({ ok: false, originMismatch: true });
    await persistenceA2.retryAll(refuseSpy);
    expect(refuseSpy).toHaveBeenCalledTimes(1);
    expect(refuseSpy.mock.calls[0]?.[1]?.origin).toEqual({ homeMark: HOME_A, principal: 'remote:alice' });
    await persistenceA2.retryAll(refuseSpy);
    expect(refuseSpy).toHaveBeenCalledTimes(1);
    expect(window.localStorage.getItem(storedKeys[0]!)).not.toBeNull();
  });

  it('preserves null provenance when editing and acknowledging an unmarked legacy draft without leaving duplicate v1/v2 records (Codex P2)', async () => {
    window.localStorage.setItem(
      'avibe.session-draft.v1.ses_main',
      JSON.stringify({
        version: 1,
        text: 'old unsaved draft',
        serverUpdatedAt: null,
        dirty: true,
        mutationId: 'legacy-m1',
        savedAt: Date.now() - 5000,
      }),
    );
    const docA = await freshDocument(HOME_A);
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );

    const persistence = new docA.draftPersistence.SessionDraftPersistence(
      new docA.draftCache.SessionDraftLocalCache(window.localStorage),
    );
    expect(persistence.peek('ses_main')).toBe('old unsaved draft');

    // Editing an existing unmarked legacy draft MUST preserve null provenance on v1 (never create a shadow v2).
    persistence.cache('ses_main', 'old unsaved draft edited');
    persistence.flushLocalCache('ses_main');
    expect(Object.keys(window.localStorage).some((k) => k.startsWith('avibe.session-draft-mutation.v2.'))).toBe(false);

    const writes: Array<{ text: string; origin: unknown }> = [];
    await persistence.retryAll(async (_sid, draft) => {
      writes.push({ text: draft.text, origin: draft.origin });
      return { ok: true, server: { text: draft.text, updatedAt: 'rev-1' } };
    });
    expect(writes).toEqual([{ text: 'old unsaved draft edited', origin: undefined }]);
    // Clearing/sending removes the v1 draft cleanly with no stale dirty v1 left behind.
    persistence.cache('ses_main', '');
    await persistence.retryAll(async () => ({ ok: true, server: { text: '', updatedAt: 'rev-2' } }));
    expect(persistence.peek('ses_main')).toBeNull();
  });

  it('invalidates confirmed remote identity in capture phase on visibility resume and online reconnect', async () => {
    const docA = await freshDocument(HOME_A);
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    expect(docA.homeIdentity.getConfirmedHomeIdentity()).toEqual({ homeMark: HOME_A, principal: 'remote:alice' });
    expect(docA.homeIdentity.canSendWorkForOrigin({ homeMark: HOME_A, principal: 'remote:alice' })).toBe(true);

    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    document.dispatchEvent(new Event('visibilitychange'));
    expect(docA.homeIdentity.getConfirmedHomeIdentity()).toBeNull();
    expect(docA.homeIdentity.canSendWorkForOrigin({ homeMark: HOME_A, principal: 'remote:alice' })).toBe(false);

    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    expect(docA.homeIdentity.getConfirmedHomeIdentity()).toEqual({ homeMark: HOME_A, principal: 'remote:alice' });
    window.dispatchEvent(new Event('online'));
    expect(docA.homeIdentity.getConfirmedHomeIdentity()).toBeNull();
    expect(docA.homeIdentity.canSendWorkForOrigin({ homeMark: HOME_A, principal: 'remote:alice' })).toBe(false);
  });

  it('isolates snapshots, voice takes, and unacknowledged sends across homes without deleting other homes', async () => {
    const docA = await freshDocument(HOME_A);
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );

    await docA.localSnapshots.writeLocalSnapshot('inbox:first-page', 1, ['home-a-chat']);
    expect(
      await docA.voiceStore.saveVoiceTake({
        id: 'take-a',
        target: 'ses_main',
        intent: 'send',
        createdAt: Date.now(),
        updatedAt: Date.now(),
        status: 'pending',
        segments: [{ sequence: 0, final: true, durationMs: 1200 }],
      }),
    ).toBe(true);
    docA.unacked.rememberSend({ sessionId: 'ses_main', clientId: 'cid-a', text: 'in flight on A', attachments: [] });
    expect(Object.keys(window.localStorage).some((k) => k.startsWith(docA.unacked.UNACKNOWLEDGED_SEND_MARKED_PREFIX))).toBe(true);

    // Switch to Home B with SAME account alice: sees NONE of Home A's snapshots, voice takes, or sends, and deletes NONE.
    const docB = await freshDocument(HOME_B);
    docB.homeIdentity.recordLiveAuthSession(remoteSession(HOME_B, 'alice'));
    docB.localSnapshots.setLocalSnapshotPrincipal(
      docB.homeIdentity.ownerKeyOf({ homeMark: HOME_B, principal: 'remote:alice' }),
    );

    expect(await docB.localSnapshots.readLocalSnapshot('inbox:first-page', 1, (v) => v)).toBeNull();
    expect(await docB.voiceStore.readVoiceTakes('ses_main')).toEqual([]);
    expect(await docB.unacked.unacknowledgedSends('ses_main')).toEqual([]);
    expect(Object.keys(window.localStorage).some((k) => k.startsWith(docB.unacked.UNACKNOWLEDGED_SEND_MARKED_PREFIX))).toBe(true);
    expect(Object.keys(window.localStorage).some((k) => k.startsWith(docB.unacked.UNACKNOWLEDGED_SEND_PREFIX))).toBe(false);

    // Return to Home A: all of Home A's stored items are still intact.
    const docA2 = await freshDocument(HOME_A);
    docA2.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    docA2.localSnapshots.setLocalSnapshotPrincipal(
      docA2.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    expect(await docA2.localSnapshots.readLocalSnapshot('inbox:first-page', 1, (v) => v)).toEqual(['home-a-chat']);
    const takesA = await docA2.voiceStore.readVoiceTakes('ses_main');
    expect(takesA.map((t) => t.id)).toEqual(['take-a']);
    expect(takesA[0]?.origin).toEqual({ homeMark: HOME_A, principal: 'remote:alice' });
  });

  it('keeps provisional remote drafts out of unmarked v1 storage so Home B never uploads them', async () => {
    const docA = await freshDocument(HOME_A);
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    expect(docA.homeIdentity.getConfirmedHomeIdentity()).toBeNull();

    const persistence = new docA.draftPersistence.SessionDraftPersistence(
      new docA.draftCache.SessionDraftLocalCache(window.localStorage),
    );
    persistence.cache('ses_main', 'typed while provisional on A');
    persistence.flushLocalCache('ses_main');

    expect(Object.keys(window.localStorage).some((k) => k.startsWith('avibe.session-draft-mutation.v1.'))).toBe(false);
    expect(Object.keys(window.localStorage).some((k) => k.startsWith(docA.draftCache.SESSION_DRAFT_MARKED_MUTATION_PREFIX))).toBe(true);

    const docB = await freshDocument(HOME_B);
    docB.homeIdentity.recordLiveAuthSession(remoteSession(HOME_B, 'alice'));
    docB.localSnapshots.setLocalSnapshotPrincipal(
      docB.homeIdentity.ownerKeyOf({ homeMark: HOME_B, principal: 'remote:alice' }),
    );
    const persistenceB = new docB.draftPersistence.SessionDraftPersistence(
      new docB.draftCache.SessionDraftLocalCache(window.localStorage),
    );
    const spy = vi.fn().mockResolvedValue({ ok: true });
    expect(persistenceB.peek('ses_main')).toBeNull();
    await persistenceB.retryAll(spy);
    expect(spy).not.toHaveBeenCalled();
  });

  it('rechecks origin headers inside apiFetch after async CSRF preparation and returns transient pause code (never permanently quarantining)', async () => {
    const docA = await freshDocument(HOME_A);
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    let resolveCsrf!: (res: Response) => void;
    const fetchMock = vi.fn((input: RequestInfo | URL) => {
      if (String(input) === '/api/csrf-token') {
        return new Promise<Response>((resolve) => { resolveCsrf = resolve; });
      }
      return Promise.resolve(new Response(JSON.stringify({ ok: true }), { status: 200 }));
    });
    vi.stubGlobal('fetch', fetchMock);
    document.cookie = 'vibe_csrf_token=; Max-Age=0; Path=/';

    const pending = docA.apiFetchMod.apiFetch('/api/sessions/ses_main/draft', {
      method: 'PUT',
      headers: {
        'Content-Type': 'application/json',
        ...docA.homeIdentity.originHeadersFor({ homeMark: HOME_A, principal: 'remote:alice' }),
      },
      body: JSON.stringify({ text: 'secret from A' }),
    });

    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledWith('/api/csrf-token', expect.anything()));
    docA.homeIdentity.invalidateConfirmedHomeIdentity();
    resolveCsrf(new Response(JSON.stringify({ csrf_token: 'csrf-tok-1' }), { status: 200 }));

    const res = await pending;
    expect(res.status).toBe(409);
    const body = (await res.json()) as { code: string };
    // Transient revalidation pause is distinct from authoritative server mismatch!
    expect(body.code).toBe('origin_revalidation_paused');
    expect(docA.homeIdentity.isOriginMismatchRejection(res.status, body.code)).toBe(false);
    expect(fetchMock.mock.calls.some(([url]) => String(url).includes('/draft'))).toBe(false);
  });

  it('rechecks voice originGuard inside direct-cloud avibeFetch after async token acquisition', async () => {
    const docA = await freshDocument(HOME_A);
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    docA.voiceConsent.noteVoiceStatus({ consent: 'granted', available: true });

    let resolveToken!: (res: Response) => void;
    const fetchMock = vi.fn((input: RequestInfo | URL) => {
      if (String(input) === '/api/cloud/token') {
        return new Promise<Response>((resolve) => { resolveToken = resolve; });
      }
      return Promise.resolve(new Response(JSON.stringify({ text: 'should never upload' }), { status: 200 }));
    });
    vi.stubGlobal('fetch', fetchMock);

    const origin = { homeMark: HOME_A, principal: 'remote:alice' };
    const upload = docA.avibeFetchMod.avibeFetch('/api/cloud/voice/dictations', {
      method: 'POST',
      body: new FormData(),
      originGuard: () => docA.homeIdentity.canSendWorkForOrigin(origin),
    });

    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledWith('/api/cloud/token', expect.anything()));
    // Invalidate identity while cloud token mint is still in flight.
    docA.homeIdentity.invalidateConfirmedHomeIdentity();
    resolveToken(
      new Response(
        JSON.stringify({
          token: 'tok-1',
          base_url: 'https://avibe.bot',
          expires_at: Math.floor(Date.now() / 1000) + 300,
          capabilities: [],
        }),
        { status: 200 },
      ),
    );

    await expect(upload).rejects.toThrow(/origin mismatch/);
    expect(fetchMock.mock.calls.some(([url]) => String(url).includes('/api/cloud/voice/dictations'))).toBe(false);
  });

  it('retains departing owner on sign-out forget so marked v2 drafts are cleared while other homes stay intact', async () => {
    const docB = await freshDocument(HOME_B);
    docB.homeIdentity.recordLiveAuthSession(remoteSession(HOME_B, 'bob'));
    docB.localSnapshots.setLocalSnapshotPrincipal(
      docB.homeIdentity.ownerKeyOf({ homeMark: HOME_B, principal: 'remote:bob' }),
    );
    const cacheB = new docB.draftCache.SessionDraftLocalCache(window.localStorage);
    cacheB.writeDirty('ses_main', 'home B draft', null, undefined, false, undefined, {
      homeMark: HOME_B,
      principal: 'remote:bob',
    });

    const docA = await freshDocument(HOME_A);
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    const persistenceA = new docA.draftPersistence.SessionDraftPersistence(
      new docA.draftCache.SessionDraftLocalCache(window.localStorage),
    );
    persistenceA.cache('ses_main', 'home A secret draft');
    persistenceA.flushLocalCache('ses_main');

    const stop = docA.localSnapshots.subscribeLocalSnapshotForget((departingOwner) => {
      persistenceA.discardAll(departingOwner);
    });
    try {
      await docA.localSnapshots.forgetLocalSnapshots();
    } finally {
      stop();
    }

    const encA = encodeURIComponent(HOME_A);
    const encB = encodeURIComponent(HOME_B);
    expect(
      Object.keys(window.localStorage).some(
        (k) => k.startsWith('avibe.session-draft') && k.includes(encA),
      ),
    ).toBe(false);
    expect(
      Object.keys(window.localStorage).some(
        (k) => k.startsWith('avibe.session-draft') && k.includes(encB),
      ),
    ).toBe(true);
  });

  it('flushes coalesced edits before dropping in-memory state on identity change', async () => {
    const docA = await freshDocument(HOME_A);
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );

    const persistence = new docA.draftPersistence.SessionDraftPersistence(
      new docA.draftCache.SessionDraftLocalCache(window.localStorage),
    );
    persistence.cache('ses_main', 'first edit');
    persistence.cache('ses_main', 'second coalesced edit');

    persistence.dropInMemoryForIdentityChange();
    expect(new docA.draftCache.SessionDraftLocalCache(window.localStorage).read('ses_main')?.text).toBe(
      'second coalesced edit',
    );
  });

  it('seals an already-open document of Home A permanently when live /api/session answers Home B', async () => {
    const docA = await freshDocument(HOME_A);
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    expect(docA.homeIdentity.isDocumentHomeMismatched()).toBe(false);

    expect(docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_B, 'alice'))).toBeNull();
    expect(docA.homeIdentity.isDocumentHomeMismatched()).toBe(true);
    expect(docA.homeIdentity.getConfirmedHomeIdentity()).toBeNull();
    expect(docA.homeIdentity.canSendWorkForOrigin({ homeMark: HOME_B, principal: 'remote:alice' })).toBe(false);
    expect(docA.homeIdentity.canSendWorkForOrigin({ homeMark: HOME_A, principal: 'remote:alice' })).toBe(false);
  });

  it('clears the departing reader marked v2 unacknowledged sends on sign-out while preserving other homes', async () => {
    const docB = await freshDocument(HOME_B);
    docB.homeIdentity.recordLiveAuthSession(remoteSession(HOME_B, 'bob'));
    docB.localSnapshots.setLocalSnapshotPrincipal(
      docB.homeIdentity.ownerKeyOf({ homeMark: HOME_B, principal: 'remote:bob' }),
    );
    docB.unacked.rememberSend({ sessionId: 'ses_main', clientId: 'cid-b', text: 'bob on B', attachments: [] });

    const docA = await freshDocument(HOME_A);
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    docA.unacked.rememberSend({ sessionId: 'ses_main', clientId: 'cid-a', text: 'alice on A', attachments: [] });

    await docA.localSnapshots.forgetLocalSnapshots();

    const encA = encodeURIComponent(HOME_A);
    const encB = encodeURIComponent(HOME_B);
    expect(Object.keys(window.localStorage).some((k) => k.startsWith(docA.unacked.UNACKNOWLEDGED_SEND_MARKED_PREFIX) && k.includes(encA))).toBe(false);
    expect(Object.keys(window.localStorage).some((k) => k.startsWith(docA.unacked.UNACKNOWLEDGED_SEND_MARKED_PREFIX) && k.includes(encB))).toBe(true);
  });

  it('awaits live revalidation before failing pending topic creation on a resuming remote tab', async () => {
    const docA = await freshDocument(HOME_A);
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    let resolveReval!: (id: { homeMark: string; principal: string } | null) => void;
    docA.homeIdentity.registerLiveSessionRevalidator(
      () => new Promise((resolve) => { resolveReval = resolve; }),
    );
    const createdSession = {
      id: 'ses_new_1',
      scope_id: null,
      project_id: null,
      title: 'New',
      agent_name: 'main',
      agent_backend: 'vibey',
      status: 'active',
    };
    const createSession = vi.fn().mockResolvedValue(createdSession);
    const entry = docA.pendingTopic.startPendingTopicCreate({
      api: { createSession, discardEmptySession: vi.fn() },
      partner: 'main',
      projectId: null,
    });
    expect(entry.status).toBe('creating');
    expect(createSession).not.toHaveBeenCalled();

    // Live /api/session confirms Home A + alice -> pending creation proceeds with clean 2-arg call!
    const confirmed = docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    resolveReval(confirmed);
    const settled = await entry.promise;
    expect(settled?.id).toBe('ses_new_1');
    expect(createSession).toHaveBeenCalledWith(
      { partner: 'main', project_id: null, reuse_empty: true },
      { quiet: true },
    );
  });

  it('persists marked v2 send recovery records while remote confirmation is paused and uses localized fallback error when account changes', async () => {
    const docA = await freshDocument(HOME_A);
    // Display owner known (resuming tab), live confirmation still paused.
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    expect(docA.homeIdentity.getConfirmedHomeIdentity()).toBeNull();

    // Pressing Send while resuming still persists a marked v2 recovery record under Alice + Home A.
    docA.unacked.rememberSend({ sessionId: 'ses_main', clientId: 'cid-paused', text: 'sent while resuming', attachments: [] });
    const encA = encodeURIComponent(HOME_A);
    const encAlice = encodeURIComponent('remote:alice');
    expect(
      Object.keys(window.localStorage).some(
        (k) => k.startsWith(`${docA.unacked.UNACKNOWLEDGED_SEND_MARKED_PREFIX}${encA}:${encAlice}:`),
      ),
    ).toBe(true);

    // If revalidation confirms a DIFFERENT account (Bob on Home A), Alice's pending topic creation
    // refuses cleanly using the caller's localized fallbackError (zero hardcoded English).
    docA.homeIdentity.registerLiveSessionRevalidator(async () =>
      docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'bob')),
    );
    const createSession = vi.fn();
    const entry = docA.pendingTopic.startPendingTopicCreate({
      api: { createSession, discardEmptySession: vi.fn() },
      partner: 'main',
      projectId: null,
      fallbackError: '无法开始对话',
    });
    await entry.promise;
    expect(createSession).not.toHaveBeenCalled();
    expect(entry.status).toBe('failed');
    expect(entry.error).toBe('无法开始对话');
  });

  it('preserves Home A retained voice takes when signing out on Home B', async () => {
    const docA = await freshDocument(HOME_A);
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    expect(
      await docA.voiceStore.saveVoiceTake({
        id: 'take-a-keep',
        target: 'ses_main',
        intent: 'send',
        createdAt: Date.now(),
        updatedAt: Date.now(),
        status: 'pending',
        segments: [{ sequence: 0, final: true, durationMs: 1200 }],
      }),
    ).toBe(true);

    // Switch to Home B, save a Home B take, then explicitly sign out of Home B.
    const docB = await freshDocument(HOME_B);
    docB.homeIdentity.recordLiveAuthSession(remoteSession(HOME_B, 'bob'));
    docB.localSnapshots.setLocalSnapshotPrincipal(
      docB.homeIdentity.ownerKeyOf({ homeMark: HOME_B, principal: 'remote:bob' }),
    );
    expect(
      await docB.voiceStore.saveVoiceTake({
        id: 'take-b-drop',
        target: 'ses_main',
        intent: 'send',
        createdAt: Date.now(),
        updatedAt: Date.now(),
        status: 'pending',
        segments: [{ sequence: 0, final: true, durationMs: 1200 }],
      }),
    ).toBe(true);
    await docB.localSnapshots.forgetLocalSnapshots();

    // Sign back into Home B -> Home B's take is gone.
    const docB2 = await freshDocument(HOME_B);
    docB2.homeIdentity.recordLiveAuthSession(remoteSession(HOME_B, 'bob'));
    docB2.localSnapshots.setLocalSnapshotPrincipal(
      docB2.homeIdentity.ownerKeyOf({ homeMark: HOME_B, principal: 'remote:bob' }),
    );
    expect(await docB2.voiceStore.readVoiceTakes('ses_main')).toEqual([]);

    // Return to Home A -> Home A's take survived Home B's sign-out and is still readable!
    const docA2 = await freshDocument(HOME_A);
    docA2.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    docA2.localSnapshots.setLocalSnapshotPrincipal(
      docA2.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    const remainingA = await docA2.voiceStore.readVoiceTakes('ses_main');
    expect(remainingA.map((t) => t.id)).toEqual(['take-a-keep']);
  });
});
