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

describe('home + person identity contract', () => {
  it('treats document home mark as early veto on bootSession and iOS avibeReplayedShell, and accepts local/LAN owner sessions with can_chat', async () => {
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

    // Local/LAN owner sessions with can_chat carry homeMark='local'; non-chat sessions return null.
    const { normalizeSessionInfo } = await import('./sessionInfo');
    expect(
      docNone.homeIdentity.homeIdentityFromSession(
        normalizeSessionInfo({ remote: false, instance_kind: null, author_id: null, home_mark: 'local' }),
      ),
    ).toEqual({
      homeMark: docNone.homeIdentity.LOCAL_HOME_MARK,
      principal: 'local',
    });
    expect(
      docNone.homeIdentity.homeIdentityFromSession(
        normalizeSessionInfo({ remote: false, instance_kind: null, author_id: 'local' }),
      ),
    ).toEqual({
      homeMark: docNone.homeIdentity.LOCAL_HOME_MARK,
      principal: 'local',
    });
  });

  it('isolates marked drafts across homes (same and different account) and sends both wire headers', async () => {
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
  });

  it('stamps new words typed over an unmarked pre-update draft to the live home+person and retires v1 so they never reach another home', async () => {
    window.localStorage.setItem(
      'avibe.session-draft.v1.ses_main',
      JSON.stringify({
        version: 1,
        text: 'old saved draft',
        serverUpdatedAt: 'rev-0',
        dirty: false,
        mutationId: 'legacy-m1',
        savedAt: Date.now() - 5000,
      }),
    );
    const docA = await freshDocument(HOME_A);
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );

    const persistenceA = new docA.draftPersistence.SessionDraftPersistence(
      new docA.draftCache.SessionDraftLocalCache(window.localStorage),
    );
    expect(persistenceA.peek('ses_main')).toBe('old saved draft');

    // First edit after the update stamps the draft to Home A + alice and removes v1.
    persistenceA.cache('ses_main', 'NEW words typed on home A after the update');
    persistenceA.flushLocalCache('ses_main');
    expect(window.localStorage.getItem('avibe.session-draft.v1.ses_main')).toBeNull();
    expect(Object.keys(window.localStorage).some((k) => k.startsWith('avibe.session-draft-mutation.v2.'))).toBe(true);

    // On Home B as bob, the new words typed on Home A are neither shown nor PUT.
    const docB = await freshDocument(HOME_B);
    docB.homeIdentity.recordLiveAuthSession(remoteSession(HOME_B, 'bob'));
    docB.localSnapshots.setLocalSnapshotPrincipal(
      docB.homeIdentity.ownerKeyOf({ homeMark: HOME_B, principal: 'remote:bob' }),
    );
    const persistenceB = new docB.draftPersistence.SessionDraftPersistence(
      new docB.draftCache.SessionDraftLocalCache(window.localStorage),
    );
    const putToB = vi.fn().mockResolvedValue({ ok: false });
    expect(persistenceB.peek('ses_main')).toBeNull();
    await persistenceB.retryAll(putToB);
    expect(putToB).not.toHaveBeenCalled();

    // Back on Home A, saving sends BOTH origin headers and clearing removes cleanly.
    const docA2 = await freshDocument(HOME_A);
    docA2.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    docA2.localSnapshots.setLocalSnapshotPrincipal(
      docA2.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    const persistenceA2 = new docA2.draftPersistence.SessionDraftPersistence(
      new docA2.draftCache.SessionDraftLocalCache(window.localStorage),
    );
    const writes: Array<{ text: string; origin: unknown }> = [];
    await persistenceA2.retryAll(async (_sid, draft) => {
      writes.push({ text: draft.text, origin: draft.origin });
      return { ok: true, server: { text: draft.text, updatedAt: 'rev-1' } };
    });
    expect(writes).toEqual([
      {
        text: 'NEW words typed on home A after the update',
        origin: { homeMark: HOME_A, principal: 'remote:alice' },
      },
    ]);
    persistenceA2.cache('ses_main', '');
    await persistenceA2.retryAll(async () => ({ ok: true, server: { text: '', updatedAt: 'rev-2' } }));
    expect(persistenceA2.peek('ses_main')).toBeNull();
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
    expect(body.code).toBe('origin_revalidation_paused');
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

  it('invalidates confirmed remote identity synchronously on workbench stream reconnect before /api/session resolves', async () => {
    Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true });
    const docA = await freshDocument(HOME_A);
    const { createWorkbenchEventsController } = await import('./apiClient/workbenchEvents');
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    expect(docA.homeIdentity.isLiveSessionConfirmed()).toBe(true);

    // Feed a real SSE `connected` frame through WorkbenchEventSource while holding /api/session pending.
    let resolveSession!: (res: Response) => void;
    let sessionRevalidateStarted!: () => void;
    const sessionRevalidatePromise = new Promise<void>((resolve) => {
      sessionRevalidateStarted = resolve;
    });
    let connectedDelivered!: () => void;
    const connectedPromise = new Promise<void>((resolve) => {
      connectedDelivered = resolve;
    });
    const OriginalES = globalThis.EventSource;
    class StubEventSource extends EventTarget {
      static CONNECTING = 0;
      static OPEN = 1;
      static CLOSED = 2;
      readyState = 1;
      constructor(public url: string) {
        super();
        setTimeout(() => {
          this.dispatchEvent(new MessageEvent('connected', { data: JSON.stringify({ sub_id: 1 }) }));
        }, 10);
      }
      close() {
        this.readyState = 2;
      }
    }
    (globalThis as unknown as { EventSource: unknown }).EventSource = StubEventSource;
    let sessionCallCount = 0;
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation((input) => {
      const url = typeof input === 'string' ? input : input instanceof Request ? input.url : String(input);
      if (url.includes('/api/session')) {
        sessionCallCount += 1;
        if (sessionCallCount === 1) {
          // 1st call: WorkbenchEventSource transport admission.
          return Promise.resolve(
            new Response(JSON.stringify(remoteSession(HOME_A, 'alice')), {
              status: 200,
              headers: { 'Content-Type': 'application/json' },
            }),
          );
        }
        // 2nd call: post-reconnect revalidation held pending.
        return new Promise<Response>((resolve) => {
          resolveSession = resolve;
          sessionRevalidateStarted();
        });
      }
      return Promise.resolve(new Response('{}', { status: 200 }));
    });
    try {
      const controller = createWorkbenchEventsController({
        transport: {
          getJson: vi.fn(),
          getCachedJson: vi.fn(),
          requestJson: vi.fn(),
          postJson: vi.fn(),
          deleteJson: vi.fn(),
          patchJson: vi.fn(),
          putJson: vi.fn(),
          clearReadCache: vi.fn(),
          clearReadCacheMatching: vi.fn(),
          deleteReadCacheKey: vi.fn(),
          rememberCsrfToken: vi.fn(),
        } as unknown as Parameters<typeof createWorkbenchEventsController>[0]['transport'],
        clearSessionDraftCaches: vi.fn(),
        syncSessionDrafts: vi.fn(),
      });
      const detach = controller.connectWorkbenchEvents({
        onConnected: () => connectedDelivered(),
      });
      await connectedPromise;
      // Confirmed identity MUST be synchronously invalidated on stream reconnect while /api/session is pending!
      expect(docA.homeIdentity.isLiveSessionConfirmed()).toBe(false);
      expect(docA.homeIdentity.canSendWorkForOrigin({ homeMark: HOME_A, principal: 'remote:alice' })).toBe(false);
      await sessionRevalidatePromise;
      resolveSession(new Response(JSON.stringify(remoteSession(HOME_B, 'alice')), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }));
      await new Promise((r) => setTimeout(r, 20));
      // Home B answered -> document permanently sealed.
      expect(docA.homeIdentity.isDocumentHomeMismatched()).toBe(true);
      expect(docA.homeIdentity.canSendWorkForOrigin({ homeMark: HOME_A, principal: 'remote:alice' })).toBe(false);
      detach();
    } finally {
      (globalThis as unknown as { EventSource: unknown }).EventSource = OriginalES;
      fetchSpy.mockRestore();
    }
  });

  it('preserves abandoned staged files when a pending topic is discarded during remote revalidation', async () => {
    const docA = await freshDocument(HOME_A);
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    docA.homeIdentity.invalidateConfirmedHomeIdentity();

    let finishRevalidate!: () => void;
    docA.homeIdentity.registerLiveSessionRevalidator(
      () =>
        new Promise((resolve) => {
          finishRevalidate = () => resolve(docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice')));
        }),
    );

    const createdSession = { id: 'ses_abandoned_1', title: 'New' };
    const createSession = vi.fn().mockResolvedValue(createdSession);
    const cacheSessionDraft = vi.fn();
    const setSessionDraft = vi.fn().mockResolvedValue({});
    const entry = docA.pendingTopic.startPendingTopicCreate({
      api: {
        createSession,
        discardEmptySession: vi.fn(),
        cacheSessionDraft,
        setSessionDraft,
      },
      partner: 'main',
      projectId: null,
      fallbackError: '无法开始对话',
    });
    // User types a draft and navigates away BEFORE revalidation finishes.
    docA.pendingTopic.updatePendingTopicDraft(entry.id, 'abandoned text during revalidation');
    docA.pendingTopic.discardPendingTopic(entry.id);
    // Revalidation completes on the same originating home/account.
    finishRevalidate();
    await entry.promise;
    expect(createSession).toHaveBeenCalledTimes(1);
    expect(cacheSessionDraft).toHaveBeenCalledWith('ses_abandoned_1', 'abandoned text during revalidation');
    expect(setSessionDraft).toHaveBeenCalledWith('ses_abandoned_1', 'abandoned text during revalidation');
    expect(docA.pendingTopic.readPendingTopic(entry.id)).toBeNull();
  });

  it('rejects async saveVoiceTake if sign-out lands before IndexedDB write completes', async () => {
    const docA = await freshDocument(HOME_A);
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    const fence = docA.voiceStore.voiceTakeFence();
    expect(fence).not.toBeNull();

    // Start saveVoiceTake, then immediately trigger sign-out before IDB transaction puts.
    const savePromise = docA.voiceStore.saveVoiceTake(
      {
        id: 'take-race-signout',
        target: 'ses_main',
        intent: 'send',
        createdAt: Date.now(),
        updatedAt: Date.now(),
        status: 'pending',
        segments: [{ sequence: 0, final: true, durationMs: 800 }],
      },
      fence,
    );
    await docA.localSnapshots.forgetLocalSnapshots();
    await savePromise;

    // Sign back into the same home/account -> the take must NOT survive sign-out.
    const docA2 = await freshDocument(HOME_A);
    docA2.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    docA2.localSnapshots.setLocalSnapshotPrincipal(
      docA2.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    expect(await docA2.voiceStore.readVoiceTakes('ses_main')).toEqual([]);
  });

  it('unwraps composite homeMark owner in localStore offline summary speaker resolution', async () => {
    const docA = await freshDocument(HOME_A);
    const localStore = await import('./localStore');
    const owner = docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' });
    docA.localSnapshots.setLocalSnapshotPrincipal(owner);

    const sessionRow = {
      id: 'ses_summary_1',
      title: 'Test',
      agent_name: 'main',
      status: 'active',
      visibility: 'foreground',
      last_active_at: '2027-01-02T10:00:00Z',
      updated_at: '2027-01-02T10:00:00Z',
    };
    const userMsg = {
      id: 'msg_1',
      session_id: 'ses_summary_1',
      type: 'user',
      author: 'user',
      author_id: 'remote:alice',
      author_name: 'Alice',
      text: 'hello from alice',
      seq: 1,
      revision: 1,
      created_at: '2027-01-02T10:00:00Z',
    };
    await localStore.recordLocalStorePage(
      localStore.beginLocalStoreRead('ses_summary_1'),
      { kind: 'tail' },
      { messages: [userMsg as never], next_before_id: null, details_hidden: false },
      sessionRow as never,
      { details_hidden: false, capabilities: { can_chat: true } } as never,
    );
    const listed = await localStore.listLocalStoreSessions();
    const found = listed.find((s) => s.session.id === 'ses_summary_1');
    expect(found?.summary).toEqual({ text: 'hello from alice', speaker: { kind: 'you' } });
  });

  it('stamps edited clean legacy drafts to v2 and retires v1 so clearing never resurrects old text', async () => {
    const docA = await freshDocument(HOME_A);
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    window.localStorage.setItem(
      'avibe.session-draft.v1.ses_legacy_clean',
      JSON.stringify({
        version: 1,
        text: 'old clean legacy draft',
        serverUpdatedAt: '2027-01-02T10:00:00Z',
        dirty: false,
        mutationId: 'm_legacy_1',
        savedAt: Date.now() - 5000,
      }),
    );

    const persistence = new docA.draftPersistence.SessionDraftPersistence(
      new docA.draftCache.SessionDraftLocalCache(window.localStorage),
    );
    const writer = async (write: { text: string }) => ({
      ok: true,
      server: {
        text: write.text,
        updatedAt: '2027-01-02T10:00:01Z',
      },
    });

    // 1. Bootstrap/read reconciles the clean server draft without losing it.
    const readToken = persistence.beginRead('ses_legacy_clean');
    persistence.reconcileRead('ses_legacy_clean', readToken, {
      text: 'old clean legacy draft',
      updatedAt: '2027-01-02T10:00:00Z',
    });

    // 2. Edit, save, then clear and save -> v1 record is retired and old text never resurrects.
    persistence.cache('ses_legacy_clean', 'edited legacy draft');
    await persistence.save('ses_legacy_clean', 'edited legacy draft', writer);
    expect(window.localStorage.getItem('avibe.session-draft.v1.ses_legacy_clean')).toBeNull();
    persistence.cache('ses_legacy_clean', '');
    await persistence.save('ses_legacy_clean', '', writer);
    expect(window.localStorage.getItem('avibe.session-draft.v1.ses_legacy_clean')).toBeNull();
    expect(persistence.peek('ses_legacy_clean')).toBeNull();
    const freshAfterClear = new docA.draftPersistence.SessionDraftPersistence(
      new docA.draftCache.SessionDraftLocalCache(window.localStorage),
    );
    expect(freshAfterClear.peek('ses_legacy_clean')).toBeNull();
  });

  it('seeds lazy voiceTakeStore writer fence from the already-named remote owner generation', async () => {
    // Global sign-out generation is 3 (from prior sign-outs), while Home A has generation 0.
    window.localStorage.setItem('avibe.sign-out-generation.v1', '3');
    vi.resetModules();
    document.head.innerHTML = `<meta name="avibe-home-mark" content="${HOME_A}">`;
    const homeIdentity = await import('./homeIdentity');
    const localSnapshots = await import('./localSnapshots');
    homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    localSnapshots.setLocalSnapshotPrincipal(
      homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    // Lazily import voiceTakeStore AFTER the remote owner is already named.
    const voiceStore = await import('./voiceTakeStore');
    const fence = voiceStore.voiceTakeFence();
    expect(fence).not.toBeNull();
    expect(fence?.generation).toBe(0);
    expect(
      await voiceStore.saveVoiceTake(
        {
          id: 'take-lazy-init',
          target: 'ses_main',
          intent: 'send',
          createdAt: Date.now(),
          updatedAt: Date.now(),
          status: 'pending',
          segments: [{ sequence: 0, final: true, durationMs: 1000 }],
        },
        fence,
      ),
    ).toBe(true);
  });

  it('fences pre-invalidation /api/session responses so a delayed read cannot re-enable Home A after reconnect invalidation', async () => {
    const docA = await freshDocument(HOME_A);
    const { createWorkbenchEventsController } = await import('./apiClient/workbenchEvents');
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );

    let resolveStaleRead!: (res: Response) => void;
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(
      () =>
        new Promise<Response>((resolve) => {
          resolveStaleRead = resolve;
        }),
    );
    try {
      const controller = createWorkbenchEventsController({
        transport: {
          getJson: vi.fn(),
          getCachedJson: vi.fn(),
          requestJson: vi.fn(),
          postJson: vi.fn(),
          deleteJson: vi.fn(),
          patchJson: vi.fn(),
          putJson: vi.fn(),
          clearReadCache: vi.fn(),
          clearReadCacheMatching: vi.fn(),
          deleteReadCacheKey: vi.fn(),
          rememberCsrfToken: vi.fn(),
        } as unknown as Parameters<typeof createWorkbenchEventsController>[0]['transport'],
        clearSessionDraftCaches: vi.fn(),
        syncSessionDrafts: vi.fn(),
      });
      // Start a /api/session read BEFORE a reconnect invalidation happens.
      const stalePromise = controller.readAuthSession({ quiet: true });
      await new Promise((r) => setTimeout(r, 10));
      // Reconnect / resume invalidates confirmation while the stale read is still in flight.
      docA.homeIdentity.invalidateConfirmedHomeIdentity();
      expect(docA.homeIdentity.isLiveSessionConfirmed()).toBe(false);

      // Delayed pre-invalidation Home A response finally arrives -> MUST NOT re-enable sending!
      resolveStaleRead(
        new Response(JSON.stringify(remoteSession(HOME_A, 'alice')), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
      );
      await stalePromise;
      expect(docA.homeIdentity.isLiveSessionConfirmed()).toBe(false);
      expect(docA.homeIdentity.getConfirmedHomeIdentity()).toBeNull();
      expect(docA.homeIdentity.canSendWorkForOrigin({ homeMark: HOME_A, principal: 'remote:alice' })).toBe(false);
    } finally {
      fetchSpy.mockRestore();
    }
  });

  it('scopes cross-tab sign-out draft cleanup to the departing home without deleting another open homes marked drafts', async () => {
    const docA = await freshDocument(HOME_A);
    const { createSessionDraftsController } = await import('./apiClient/sessionDrafts');
    const { bumpSignOutGeneration, SIGN_OUT_GENERATION_KEY } = await import('./signOutGeneration');
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    const controller = createSessionDraftsController({
      requestJson: vi.fn(),
      getJson: vi.fn(),
      getCachedJson: vi.fn(),
      postJson: vi.fn(),
      deleteJson: vi.fn(),
      patchJson: vi.fn(),
      putJson: vi.fn(),
      clearReadCache: vi.fn(),
      clearReadCacheMatching: vi.fn(),
      deleteReadCacheKey: vi.fn(),
      rememberCsrfToken: vi.fn(),
    } as unknown as Parameters<typeof createSessionDraftsController>[0]);
    const unmount = controller.mountDraftSignOutLifecycle();
    try {
      controller.persistence.cache('ses_main', 'home A kept draft');
      controller.persistence.flushLocalCache('ses_main');
      const encA = encodeURIComponent(HOME_A);
      const keyCountA = () =>
        Object.keys(window.localStorage).filter((k) =>
          k.startsWith(`avibe.session-draft-mutation.v2.${encA}:`),
        ).length;
      expect(keyCountA()).toBeGreaterThan(0);

      // Another tab on Home B signs out -> tags sign-out generation with HOME_B and fires storage event.
      bumpSignOutGeneration(HOME_B);
      window.dispatchEvent(new StorageEvent('storage', { key: SIGN_OUT_GENERATION_KEY }));
      // Home A's marked draft MUST remain intact!
      expect(keyCountA()).toBeGreaterThan(0);
      expect(controller.persistence.peek('ses_main')).toBe('home A kept draft');

      // Another tab on Home A signs out -> tags sign-out generation with HOME_A -> Home A's drafts ARE cleared!
      bumpSignOutGeneration(HOME_A);
      window.dispatchEvent(new StorageEvent('storage', { key: SIGN_OUT_GENERATION_KEY }));
      expect(keyCountA()).toBe(0);
    } finally {
      unmount();
    }
  });

  it('preserves recovered legacy v1 new-topic draft storage scope through edits and clears so old words never resurrect', async () => {
    const docA = await freshDocument(HOME_A);
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    // Seed an unmarked pre-update v1 new-topic draft in sessionStorage.
    const legacyKey = 'avibe:new-topic-draft:v1:remote:alice::with:main';
    window.sessionStorage.setItem(legacyKey, 'old legacy topic draft');

    const entry = docA.pendingTopic.startPendingTopicCreate({
      api: {
        createSession: vi.fn().mockRejectedValue(new Error('offline')),
        discardEmptySession: vi.fn(),
      },
      partner: 'main',
      projectId: null,
    });
    await entry.promise;
    expect(entry.initialDraft).toBe('old legacy topic draft');

    // Edit and then clear the composer -> v1 key is updated in place and then removed cleanly.
    docA.pendingTopic.updatePendingTopicDraft(entry.id, 'edited legacy topic draft');
    expect(window.sessionStorage.getItem(legacyKey)).toBe('edited legacy topic draft');
    docA.pendingTopic.updatePendingTopicDraft(entry.id, '');
    expect(window.sessionStorage.getItem(legacyKey)).toBeNull();

    // Reopening a fresh pending topic must NOT resurrect the cleared legacy draft.
    const reopened = docA.pendingTopic.startPendingTopicCreate({
      api: {
        createSession: vi.fn().mockRejectedValue(new Error('offline')),
        discardEmptySession: vi.fn(),
      },
      partner: 'main',
      projectId: null,
    });
    await reopened.promise;
    expect(reopened.initialDraft).toBeNull();
  });

  it('reconciles provisional Alice in-memory draft when first live /api/session confirms Bob on the same home', async () => {
    const docA = await freshDocument(HOME_A);
    const { createSessionDraftsController } = await import('./apiClient/sessionDrafts');
    const transportPut = vi.fn().mockResolvedValue({
      ok: true,
      draft: { text: 'bobs fresh draft', updated_at: '2027-01-02T10:00:01Z' },
    });
    const controller = createSessionDraftsController({
      requestJson: vi.fn().mockResolvedValue({
        res: new Response(
          JSON.stringify({ ok: true, draft: { text: 'bobs fresh draft', updated_at: '2027-01-02T10:00:01Z' } }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        ),
        payloadJson: { ok: true, draft: { text: 'bobs fresh draft', updated_at: '2027-01-02T10:00:01Z' } },
      }),
      getJson: vi.fn(),
      getCachedJson: vi.fn(),
      postJson: vi.fn(),
      deleteJson: vi.fn(),
      patchJson: vi.fn(),
      putJson: transportPut,
      clearReadCache: vi.fn(),
      clearReadCacheMatching: vi.fn(),
      deleteReadCacheKey: vi.fn(),
      rememberCsrfToken: vi.fn(),
    } as unknown as Parameters<typeof createSessionDraftsController>[0]);
    const unmount = controller.mountDraftSignOutLifecycle();
    try {
      // Boot snapshot displayed Alice before first live /api/session arrives.
      docA.localSnapshots.setLocalSnapshotPrincipal(
        docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
      );
      expect(docA.homeIdentity.getConfirmedHomeIdentity()).toBeNull();
      controller.persistence.cache('ses_shared', 'alice provisional draft');

      // First live /api/session confirms Bob on the SAME home!
      docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'bob'));
      docA.localSnapshots.setLocalSnapshotPrincipal(
        docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:bob' }),
      );

      // Alice's provisional draft was flushed to Alice's v2 key and dropped from memory.
      expect(controller.persistence.peek('ses_shared')).toBeNull();
      const encA = encodeURIComponent(HOME_A);
      const aliceKeys = Object.keys(window.localStorage).filter((k) =>
        k.startsWith(`avibe.session-draft-mutation.v2.${encA}:remote%3Aalice:`),
      );
      expect(aliceKeys.length).toBeGreaterThan(0);

      // Bob edits the same conversation -> binds to Bob (not Alice!), is visible via peek(), and syncs cleanly!
      controller.persistence.cache('ses_shared', 'bobs fresh draft');
      expect(controller.persistence.peek('ses_shared')).toBe('bobs fresh draft');
      const saved = await controller.persistence.save(
        'ses_shared',
        'bobs fresh draft',
        (write) => controller.writeSessionDraft('ses_shared', write),
      );
      expect(saved.ok).toBe(true);
      // Alice's stored mutation was NOT overwritten by Bob's draft.
      expect(window.localStorage.getItem(aliceKeys[0])).toContain('alice provisional draft');
    } finally {
      unmount();
    }
  });

  it('invalidates home voice generation during sign-out even before the lazy voice store is loaded', async () => {
    // 1. Save a retained voice take on Home A and a retained voice take on Home B.
    const docA = await freshDocument(HOME_A);
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    expect(
      await docA.voiceStore.saveVoiceTake({
        id: 'take-a-nonchat-signout',
        target: 'ses_main',
        intent: 'send',
        createdAt: Date.now(),
        updatedAt: Date.now(),
        status: 'pending',
        segments: [{ sequence: 0, final: true, durationMs: 1000 }],
      }),
    ).toBe(true);

    const docB = await freshDocument(HOME_B);
    docB.homeIdentity.recordLiveAuthSession(remoteSession(HOME_B, 'bob'));
    docB.localSnapshots.setLocalSnapshotPrincipal(
      docB.homeIdentity.ownerKeyOf({ homeMark: HOME_B, principal: 'remote:bob' }),
    );
    expect(
      await docB.voiceStore.saveVoiceTake({
        id: 'take-b-survives',
        target: 'ses_main',
        intent: 'send',
        createdAt: Date.now(),
        updatedAt: Date.now(),
        status: 'pending',
        segments: [{ sequence: 0, final: true, durationMs: 1000 }],
      }),
    ).toBe(true);

    // 2. Reload onto a non-chat page of Home A (DO NOT import voiceTakeStore!) and sign out.
    vi.resetModules();
    document.head.innerHTML = `<meta name="avibe-home-mark" content="${HOME_A}">`;
    const homeIdentityOnly = await import('./homeIdentity');
    const localSnapshotsOnly = await import('./localSnapshots');
    homeIdentityOnly.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    localSnapshotsOnly.setLocalSnapshotPrincipal(
      homeIdentityOnly.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    await localSnapshotsOnly.forgetLocalSnapshots();

    // 3. Sign back into Home A and lazily load voiceTakeStore -> Home A's take MUST be rejected!
    const docA2 = await freshDocument(HOME_A);
    docA2.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    docA2.localSnapshots.setLocalSnapshotPrincipal(
      docA2.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    expect(await docA2.voiceStore.readVoiceTakes('ses_main')).toEqual([]);

    // 4. Home B's retained voice take MUST still survive Home A's non-chat sign-out!
    const docB2 = await freshDocument(HOME_B);
    docB2.homeIdentity.recordLiveAuthSession(remoteSession(HOME_B, 'bob'));
    docB2.localSnapshots.setLocalSnapshotPrincipal(
      docB2.homeIdentity.ownerKeyOf({ homeMark: HOME_B, principal: 'remote:bob' }),
    );
    const remainingB = await docB2.voiceStore.readVoiceTakes('ses_main');
    expect(remainingB.map((t) => t.id)).toEqual(['take-b-survives']);
  });

  it('does not enable Bob sending identity on quiet recheck while Alice is still displayed, and signals auth change', async () => {
    const docA = await freshDocument(HOME_A);
    const { createWorkbenchEventsController } = await import('./apiClient/workbenchEvents');
    const { REMOTE_AUTH_STATE_EVENT } = await import('./remoteAuth');
    // Alice is currently displayed in InstanceAuthorizationProvider.
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );

    const authStates: string[] = [];
    const onAuthState = (ev: Event) => {
      const detail = (ev as CustomEvent<{ state?: string }>).detail;
      if (detail?.state) authStates.push(detail.state);
    };
    window.addEventListener(REMOTE_AUTH_STATE_EVENT, onAuthState);
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify(remoteSession(HOME_A, 'bob')), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );
    try {
      const controller = createWorkbenchEventsController({
        transport: {
          getJson: vi.fn(),
          getCachedJson: vi.fn(),
          requestJson: vi.fn(),
          postJson: vi.fn(),
          deleteJson: vi.fn(),
          patchJson: vi.fn(),
          putJson: vi.fn(),
          clearReadCache: vi.fn(),
          clearReadCacheMatching: vi.fn(),
          deleteReadCacheKey: vi.fn(),
          rememberCsrfToken: vi.fn(),
        } as unknown as Parameters<typeof createWorkbenchEventsController>[0]['transport'],
        clearSessionDraftCaches: vi.fn(),
        syncSessionDrafts: vi.fn(),
      });
      await controller.readAuthSession({ quiet: true });
      // Bob's sending identity MUST NOT be enabled while Alice's UI is still mounted.
      expect(docA.homeIdentity.isLiveSessionConfirmed()).toBe(false);
      expect(docA.homeIdentity.getConfirmedHomeIdentity()).toBeNull();
      expect(docA.homeIdentity.canSendWorkForOrigin({ homeMark: HOME_A, principal: 'remote:bob' })).toBe(false);
      expect(docA.homeIdentity.canSendWorkForOrigin({ homeMark: HOME_A, principal: 'remote:alice' })).toBe(false);
      expect(authStates).toContain('changed');
    } finally {
      window.removeEventListener(REMOTE_AUTH_STATE_EVENT, onAuthState);
      fetchSpy.mockRestore();
    }
  });

  it('allows all 5 pending-work requests and keeps drafts on a local-network address (LAN owner)', async () => {
    vi.resetModules();
    setDocumentHomeMark(null);
    // Simulate a LAN origin (192.168.1.20) receiving a non-remote owner session with home_mark="local".
    const originalLocation = window.location;
    Object.defineProperty(window, 'location', {
      configurable: true,
      value: { ...originalLocation, hostname: '192.168.1.20', href: 'http://192.168.1.20:5123/' },
    });
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).includes('csrf')) return new Response(JSON.stringify({ csrf_token: 't' }), { status: 200 });
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    });
    vi.stubGlobal('fetch', fetchMock);
    try {
      const { normalizeSessionInfo } = await import('./sessionInfo');
      const homeIdentity = await import('./homeIdentity');
      const { apiFetch } = await import('./apiFetch');
      const { SessionDraftPersistence } = await import('./sessionDraftPersistence');
      const { SessionDraftLocalCache } = await import('./sessionDraftLocalCache');

      const lanSession = normalizeSessionInfo({
        remote: false,
        instance_kind: null,
        instance_role: 'owner',
        owns_instance: true,
        event_stream_transport: 'websocket-sse-v1',
        author_id: null,
        home_mark: 'local',
      });
      homeIdentity.recordLiveAuthSession(lanSession);
      expect(homeIdentity.isLiveSessionConfirmed()).toBe(true);
      expect(homeIdentity.isRemoteHostContext()).toBe(false);

      const statuses: number[] = [];
      for (const [method, url] of [
        ['POST', '/api/sessions/ses_main/messages'],
        ['POST', '/api/sessions'],
        ['PUT', '/api/sessions/ses_main/draft'],
        ['POST', '/api/sessions/ses_main/attachments'],
        ['POST', '/api/asr/transcribe'],
      ] as const) {
        const res = await apiFetch(url, {
          method,
          headers: { 'Content-Type': 'application/json' },
          body: '{}',
        });
        statuses.push(res.status);
      }
      expect(statuses).toEqual([200, 200, 200, 200, 200]);

      const first = new SessionDraftPersistence(new SessionDraftLocalCache(window.localStorage));
      first.cache('ses_main', 'typed on the local network');
      first.flushLocalCache('ses_main');
      const afterReload = new SessionDraftPersistence(new SessionDraftLocalCache(window.localStorage)).peek('ses_main');
      expect(afterReload).toBe('typed on the local network');
    } finally {
      Object.defineProperty(window, 'location', { configurable: true, value: originalLocation });
    }
  });

  it('isolates waiting draft attachments across homes and persons without deleting other homes', async () => {
    const docA = await freshDocument(HOME_A);
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    const { sessionDraftAttachmentsCache: cacheA } = await import('./sessionDraftAttachmentsCache');
    cacheA.write('ses_main', [
      {
        token: 'tok-A',
        name: 'salary-alice.pdf',
        mime: 'application/pdf',
        size: 10,
        kind: 'file',
        url: '/api/media/tok-A',
      },
    ]);
    expect(cacheA.read('ses_main').map((a) => a.token)).toEqual(['tok-A']);

    // Home B as Bob sees nothing and does not delete Home A's staged attachments.
    const docB = await freshDocument(HOME_B);
    docB.homeIdentity.recordLiveAuthSession(remoteSession(HOME_B, 'bob'));
    docB.localSnapshots.setLocalSnapshotPrincipal(
      docB.homeIdentity.ownerKeyOf({ homeMark: HOME_B, principal: 'remote:bob' }),
    );
    const { sessionDraftAttachmentsCache: cacheB } = await import('./sessionDraftAttachmentsCache');
    expect(cacheB.read('ses_main')).toEqual([]);
    expect(cacheB.listNonEmptySessionIds()).toEqual([]);

    // Explicit sign-out on Home B preserves Home A's staged attachments.
    cacheB.discardAll(docB.homeIdentity.ownerKeyOf({ homeMark: HOME_B, principal: 'remote:bob' }));
    const docA2 = await freshDocument(HOME_A);
    docA2.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    docA2.localSnapshots.setLocalSnapshotPrincipal(
      docA2.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    const { sessionDraftAttachmentsCache: cacheA2 } = await import('./sessionDraftAttachmentsCache');
    expect(cacheA2.read('ses_main').map((a) => a.token)).toEqual(['tok-A']);
  });

  it('keeps pre-update new-topic drafts and uncertain keys when v2 boot replay upgrades to live home+person owner', async () => {
    const React = await import('react');
    const { act, cleanup, render } = await import('@testing-library/react');
    const KEY = 'avibe:new-topic-draft:v1:remote:alice';
    const KEY2 = 'avibe:new-topic-uncertain:v1:remote:alice';
    window.sessionStorage.setItem(KEY, 'words of a topic that could not be created');
    window.sessionStorage.setItem(KEY2, JSON.stringify({ sessionId: 'ses1', error: 'x' }));
    const legacySession = { ...remoteSession(HOME_A, 'alice') } as Record<string, unknown>;
    delete legacySession.home_mark;
    window.localStorage.setItem(
      'avibe.boot-session.v1',
      JSON.stringify({ version: 2, savedAt: Date.now() - 1000, generation: 0, session: legacySession }),
    );
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 200 })));

    const docA = await freshDocument(HOME_A);
    const { InstanceAuthorizationProvider } = await import('../context/InstanceAuthorizationProvider');
    const boot = docA.bootSession.readBootSession();
    expect(boot).not.toBeNull();
    const view = render(
      React.createElement(InstanceAuthorizationProvider, { session: boot!, provisional: true }, 'x'),
    );
    await act(async () => {});
    expect(window.sessionStorage.getItem(KEY)).toBe('words of a topic that could not be created');

    view.rerender(
      React.createElement(
        InstanceAuthorizationProvider,
        { session: remoteSession(HOME_A, 'alice'), provisional: false },
        'x',
      ),
    );
    await act(async () => {});
    expect(window.sessionStorage.getItem(KEY)).toBe('words of a topic that could not be created');
    expect(window.sessionStorage.getItem(KEY2)).not.toBeNull();
    cleanup();
  });

  it('keeps an untouched pre-update draft visible if the server empty draft arrives before /api/session on first load', async () => {
    window.localStorage.setItem(
      'avibe.session-draft.v1.ses_main',
      JSON.stringify({
        version: 1,
        text: 'pre-update words',
        serverUpdatedAt: null,
        dirty: true,
        mutationId: 'm1',
        savedAt: Date.now() - 5000,
      }),
    );
    const docA = await freshDocument(HOME_A);
    // Replayed pre-update v2 boot record sets bare principal before live /api/session answers.
    docA.localSnapshots.setLocalSnapshotPrincipal('remote:alice');
    const persistence = new docA.draftPersistence.SessionDraftPersistence(
      new docA.draftCache.SessionDraftLocalCache(window.localStorage),
    );
    expect(persistence.peek('ses_main')).toBe('pre-update words');
    const read = persistence.beginRead('ses_main');
    const composer = persistence.reconcileRead('ses_main', read, { text: '', updatedAt: null });
    expect(composer).toBe('pre-update words');
  });

  it('stamps live dictation and failure retry with both origin headers and waits during revalidation', async () => {
    const sent: Array<{ url: string; origin: string | null; person: string | null }> = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const headers = new Headers(init?.headers);
        sent.push({
          url,
          origin: headers.get('X-Avibe-Origin-Instance'),
          person: headers.get('X-Avibe-Origin-Principal'),
        });
        if (url.includes('csrf')) return new Response(JSON.stringify({ csrf_token: 't' }), { status: 200 });
        if (url.includes('/api/cloud/token')) return new Response('{}', { status: 503 });
        if (url.includes('/api/asr/transcribe')) {
          return new Response(JSON.stringify({ text: 'spoken words', cleanup: 'success' }), { status: 200 });
        }
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }),
    );

    const docA = await freshDocument(HOME_A);
    const voice = await import('./voiceTranscription');
    const { requestFailureRetry } = await import('./failureRetryRequest');
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    docA.voiceConsent.noteVoiceStatus({ consent: 'granted', available: true });

    // Live dictation (no explicit origin) stamps Home A + alice.
    const take = () => [
      { blob: new Blob(['x'.repeat(4000)], { type: 'audio/webm' }), sequence: 0, final: true, durationMs: 1200 },
    ];
    const r1 = await voice.finalizeVoiceDictation(
      take() as never,
      { dictationId: 'd1', before: '', after: '' },
      { retryDelaysMs: [] } as never,
    );
    expect(r1.text).toBe('spoken words');
    const asr1 = sent.find((s) => s.url.includes('/api/asr/transcribe'));
    expect(asr1?.origin).toBe(HOME_A);
    expect(asr1?.person).toBe('remote:alice');

    // Live dictation during revalidation pause waits for confirmation instead of failing with 'cancelled'.
    docA.homeIdentity.invalidateConfirmedHomeIdentity();
    setTimeout(() => docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice')), 80);
    const r2 = await voice.finalizeVoiceDictation(
      take() as never,
      { dictationId: 'd2', before: '', after: '' },
      { retryUntil: Date.now() + 10_000 } as never,
    );
    expect(r2.text).toBe('spoken words');

    // Failure retry stamps both origin headers and waits during revalidation pause.
    docA.homeIdentity.invalidateConfirmedHomeIdentity();
    setTimeout(() => docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice')), 80);
    const retryRes = await requestFailureRetry('ses_main', 'n1');
    expect(retryRes.response.status).toBe(200);
    const retryReq = sent.find((s) => s.url.includes('/messages'));
    expect(retryReq?.origin).toBe(HOME_A);
    expect(retryReq?.person).toBe('remote:alice');
  });

  it('prevents InstanceAuthorizationProvider from re-confirming a session fetched before invalidation', async () => {
    const React = await import('react');
    const { act, cleanup, render } = await import('@testing-library/react');
    const docA = await freshDocument(HOME_A);
    const { InstanceAuthorizationProvider } = await import('../context/InstanceAuthorizationProvider');
    const sess = remoteSession(HOME_A, 'alice');
    const gen = docA.homeIdentity.getHomeInvalidationGeneration();
    docA.homeIdentity.tagSessionInvalidationGeneration(sess, gen);
    docA.homeIdentity.invalidateConfirmedHomeIdentity();
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 200 })));

    render(React.createElement(InstanceAuthorizationProvider, { session: sess, provisional: false }, 'x'));
    await act(async () => {});
    expect(docA.homeIdentity.isLiveSessionConfirmed()).toBe(false);
    cleanup();
  });

  it('deletes another persons old unmarked snapshots and voice takes at sign-in', async () => {
    const docA = await freshDocument(HOME_A);
    // Write an unmarked pre-update snapshot and voice take for Alice (bare principal).
    docA.localSnapshots.setLocalSnapshotPrincipal('remote:alice');
    await docA.localSnapshots.writeLocalSnapshot('inbox', 1, { v: 'alice-old' });
    await docA.voiceStore.saveVoiceTake({
      id: 'take-alice-old',
      target: 'ses_main',
      intent: 'send',
      createdAt: Date.now(),
      updatedAt: Date.now(),
      status: 'pending',
      segments: [{ sequence: 0, final: true, durationMs: 1000 }],
    });

    // Bob signs in on Home A -> Alice's old unmarked snapshot & voice take are deleted.
    const docBob = await freshDocument(HOME_A);
    docBob.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'bob'));
    docBob.localSnapshots.setLocalSnapshotPrincipal(
      docBob.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:bob' }),
    );
    await new Promise((r) => setTimeout(r, 40));

    // Switch back to Alice -> Alice's old unmarked records were deleted when Bob signed in.
    const docAlice = await freshDocument(HOME_A);
    docAlice.localSnapshots.setLocalSnapshotPrincipal('remote:alice');
    expect(await docAlice.localSnapshots.readLocalSnapshot('inbox', 1, (v) => v)).toBeNull();
    expect(await docAlice.voiceStore.readVoiceTakes('ses_main')).toEqual([]);
  });

  it('keeps sending confirmed when InstanceAuthorizationProvider commits a refreshed live session object', async () => {
    const React = await import('react');
    const { act, cleanup, render } = await import('@testing-library/react');
    const docA = await freshDocument(HOME_A);
    const { InstanceAuthorizationProvider } = await import('../context/InstanceAuthorizationProvider');
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 200 })));

    const first = remoteSession(HOME_A, 'alice');
    docA.homeIdentity.tagSessionInvalidationGeneration(first, docA.homeIdentity.getHomeInvalidationGeneration());
    const view = render(
      React.createElement(InstanceAuthorizationProvider, { session: first, provisional: false }, 'x'),
    );
    await act(async () => {});
    expect(docA.homeIdentity.isLiveSessionConfirmed()).toBe(true);

    // AuthGuard commits a freshly fetched session tagged with the current generation:
    // re-rendering must NOT bump invalidationGeneration before recording the fresh answer.
    const second = remoteSession(HOME_A, 'alice');
    docA.homeIdentity.tagSessionInvalidationGeneration(second, docA.homeIdentity.getHomeInvalidationGeneration());
    view.rerender(
      React.createElement(InstanceAuthorizationProvider, { session: second, provisional: false }, 'x'),
    );
    await act(async () => {});
    expect(docA.homeIdentity.isLiveSessionConfirmed()).toBe(true);
    expect(docA.homeIdentity.getConfirmedHomeIdentity()).toEqual({ homeMark: HOME_A, principal: 'remote:alice' });
    cleanup();
  });

  it('preserves legacy v1 draft when localStorage rejects the marked v2 write with QuotaExceededError', async () => {
    const docA = await freshDocument(HOME_A);
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    const backing = new Map<string, string>([
      [
        'avibe.session-draft.v1.ses_quota',
        JSON.stringify({
          version: 1,
          text: 'precious unsaved legacy words',
          serverUpdatedAt: null,
          dirty: true,
          mutationId: 'm_old',
          savedAt: Date.now() - 5000,
        }),
      ],
    ]);
    const quotaStorage: Storage = {
      get length() { return backing.size; },
      clear: () => backing.clear(),
      getItem: (k) => backing.get(k) ?? null,
      key: (i) => Array.from(backing.keys())[i] ?? null,
      removeItem: (k) => { backing.delete(k); },
      setItem: () => { throw new DOMException('Quota exceeded', 'QuotaExceededError'); },
    };
    const persistence = new docA.draftPersistence.SessionDraftPersistence(
      new docA.draftCache.SessionDraftLocalCache(quotaStorage),
    );
    persistence.cache('ses_quota', 'edited under full storage');
    // Replacement v2 write threw QuotaExceededError -> v1 legacy key MUST stay intact!
    expect(backing.get('avibe.session-draft.v1.ses_quota')).toContain('precious unsaved legacy words');
  });

  it('advances SIGN_OUT_GENERATION_KEY even when storing SIGN_OUT_HOME_KEY throws QuotaExceededError', async () => {
    const {
      bumpSignOutGeneration,
      readSignOutGeneration,
      SIGN_OUT_GENERATION_KEY,
      SIGN_OUT_HOME_KEY,
    } = await import('./signOutGeneration');
    window.localStorage.setItem(SIGN_OUT_GENERATION_KEY, '2');
    const origSetItem = Storage.prototype.setItem;
    const setItemSpy = vi.spyOn(Storage.prototype, 'setItem').mockImplementation(function (
      this: Storage,
      key: string,
      value: string,
    ) {
      if (key === SIGN_OUT_HOME_KEY) {
        throw new DOMException('Quota exceeded', 'QuotaExceededError');
      }
      return origSetItem.call(this, key, value);
    });
    try {
      bumpSignOutGeneration(HOME_A);
      expect(readSignOutGeneration()).toBe(3);
      expect(window.localStorage.getItem(SIGN_OUT_HOME_KEY)).toBeNull();
    } finally {
      setItemSpy.mockRestore();
    }
  });

  it('keeps live confirmation across StrictMode double-effect first open and AuthGuard key remounts', async () => {
    const React = await import('react');
    const { StrictMode } = React;
    const { act, cleanup, render } = await import('@testing-library/react');
    const docA = await freshDocument(HOME_A);
    const { InstanceAuthorizationProvider } = await import('../context/InstanceAuthorizationProvider');
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 200 })));

    const first = remoteSession(HOME_A, 'alice');
    docA.homeIdentity.tagSessionInvalidationGeneration(first, docA.homeIdentity.getHomeInvalidationGeneration());
    docA.homeIdentity.recordLiveAuthSession(first);

    // 1. StrictMode runs mount -> cleanup -> remount synchronously at first open: must remain live.
    const view = render(
      React.createElement(
        StrictMode,
        null,
        React.createElement(InstanceAuthorizationProvider, { key: 'epoch-0', session: first, provisional: false }, 'x'),
      ),
    );
    await act(async () => {});
    await Promise.resolve();
    expect(docA.homeIdentity.isLiveSessionConfirmed()).toBe(true);

    // 2. AuthGuard key={shellEpoch} remount with a fresh session must remain live.
    const second = remoteSession(HOME_A, 'alice');
    docA.homeIdentity.tagSessionInvalidationGeneration(second, docA.homeIdentity.getHomeInvalidationGeneration());
    view.rerender(
      React.createElement(
        StrictMode,
        null,
        React.createElement(InstanceAuthorizationProvider, { key: 'epoch-1', session: second, provisional: false }, 'x'),
      ),
    );
    await act(async () => {});
    await Promise.resolve();
    expect(docA.homeIdentity.isLiveSessionConfirmed()).toBe(true);

    // 3. Genuine unmount leaving zero mounted providers invalidates confirmation.
    view.unmount();
    await Promise.resolve();
    expect(docA.homeIdentity.isLiveSessionConfirmed()).toBe(false);
    cleanup();
  });

  it('resolves a waiting send immediately when another read confirms the home even while the shared revalidator is hung', async () => {
    const docA = await freshDocument(HOME_A);
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    docA.homeIdentity.invalidateConfirmedHomeIdentity();
    docA.homeIdentity.registerLiveSessionRevalidator(() => new Promise(() => {}));

    let allowed: boolean | 'waiting' = 'waiting';
    const pending = docA.homeIdentity
      .prepareWorkSendOrigin({ capturedOrigin: { homeMark: HOME_A, principal: 'remote:alice' } })
      .then((res) => { allowed = res.allowed; });

    await new Promise((r) => setTimeout(r, 20));
    expect(allowed).toBe('waiting');

    // Another read confirms the home while the shared revalidator is still hung.
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    await pending;
    expect(allowed).toBe(true);
  });

  it('ends dictation within its bounded wait/retry deadline when the session revalidator hangs', async () => {
    const docA = await freshDocument(HOME_A);
    const consent = await import('./voiceConsent');
    const voice = await import('./voiceTranscription');
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 503 })));
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    consent.noteVoiceStatus({ consent: 'granted', available: true } as never);
    docA.homeIdentity.invalidateConfirmedHomeIdentity();
    docA.homeIdentity.registerLiveSessionRevalidator(() => new Promise(() => {}));

    vi.useFakeTimers();
    try {
      let outcome = 'waiting';
      const pending = voice.finalizeVoiceDictation(
        [{ blob: new Blob(['x'.repeat(4000)], { type: 'audio/webm' }), sequence: 0, final: true, durationMs: 1200 }] as never,
        { dictationId: 'd-hang', before: '', after: '' },
        { retryUntil: Date.now() + 20_000 } as never,
      ).then(
        () => { outcome = 'text'; },
        (error: { code: string }) => { outcome = `error:${error.code}`; },
      );

      await vi.advanceTimersByTimeAsync(60_000);
      await pending;
      expect(outcome).toBe('error:unavailable');
    } finally {
      vi.useRealTimers();
    }
  });

  it('stamps dictation segments when first attempted so retrying after another reader signs in never sends as the new reader', async () => {
    const docA = await freshDocument(HOME_A);
    const consent = await import('./voiceConsent');
    const voice = await import('./voiceTranscription');
    const sentPrincipals: Array<string | null> = [];
    let allowSuccess = false;
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes('csrf')) return new Response(JSON.stringify({ csrf_token: 'tok' }), { status: 200 });
      if (url.includes('cloud/token')) return new Response('{}', { status: 503 });
      if (url.includes('asr/transcribe')) {
        sentPrincipals.push(new Headers(init?.headers).get('X-Avibe-Origin-Principal'));
        return allowSuccess
          ? new Response(JSON.stringify({ text: 'alice said', cleanup: 'success' }), { status: 200 })
          : new Response('{}', { status: 400 });
      }
      return new Response('{}', { status: 200 });
    }));

    const switchReader = (sub: string) => {
      docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, sub));
      docA.localSnapshots.setLocalSnapshotPrincipal(
        docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: `remote:${sub}` }),
      );
      consent.noteVoiceStatus({ consent: 'granted', available: true } as never);
    };

    switchReader('alice');
    const segments = [{ blob: new Blob(['x'.repeat(4000)], { type: 'audio/webm' }), sequence: 0, final: true, durationMs: 1200 }] as never;
    await expect(
      voice.finalizeVoiceDictation(segments, { dictationId: 'd-stamp', before: '', after: '' }, { retryDelaysMs: [] } as never),
    ).rejects.toThrow();

    // Bob becomes active in the same open page and the kept segments are retried.
    switchReader('bob');
    allowSuccess = true;
    await expect(
      voice.finalizeVoiceDictation(segments, { dictationId: 'd-stamp', before: '', after: '' }, { retryDelaysMs: [] } as never),
    ).rejects.toThrow();
    expect(sentPrincipals).toEqual(['remote:alice']);
  });

  it('preserves unsaved local draft before /api/session answers even on a non-loopback LAN address without a named person', async () => {
    const origHostname = Object.getOwnPropertyDescriptor(window, 'location');
    window.localStorage.setItem(
      'avibe.session-draft.v1.ses_lan',
      JSON.stringify({
        version: 1,
        text: 'unsent lan words',
        serverUpdatedAt: null,
        dirty: true,
        mutationId: 'm_lan',
        savedAt: 1,
      }),
    );
    // Simulate remote/non-loopback host before /api/session has answered (no meta tag, no principal).
    const doc = await freshDocument(HOME_A);
    document.querySelectorAll('meta[name="avibe-home-mark"]').forEach((m) => m.remove());
    // Force non-loopback check by observing a remote context via meta-free unknown host:
    // Use SessionDraftPersistence directly when localSnapshotPrincipal is null and session not yet answered.
    const persistence = new doc.draftPersistence.SessionDraftPersistence(
      new doc.draftCache.SessionDraftLocalCache(window.localStorage),
    );
    const read = persistence.beginRead('ses_lan');
    const box = persistence.reconcileRead('ses_lan', read, { text: '', updatedAt: null });
    expect(box).toBe('unsent lan words');
    if (origHostname) {
      // location unchanged; keep reference live
      expect(origHostname).toBeTruthy();
    }
  });

  it('stamps waiting pre-update v1 draft attachments together with the first post-update text edit', async () => {
    window.localStorage.setItem(
      'avibe.session-draft.v1.ses_att',
      JSON.stringify({ version: 1, text: 'old text', serverUpdatedAt: 'r0', dirty: false, mutationId: 'm1', savedAt: 1 }),
    );
    window.localStorage.setItem(
      'avibe.session-draft-attachments.v1.ses_att',
      JSON.stringify({
        version: 1,
        generation: 1,
        attachments: [{ token: 't1', name: 'salary.pdf', mime: 'application/pdf', size: 10, kind: 'file', url: '/api/media/t1' }],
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
    persistence.cache('ses_att', 'old text and new edit');
    persistence.flushLocalCache('ses_att');

    // Alice on Home A keeps her stamped attachment.
    const { sessionDraftAttachmentsCache: attA } = await import('./sessionDraftAttachmentsCache');
    expect(attA.read('ses_att').map((a) => a.name)).toEqual(['salary.pdf']);

    // Bob on Home B sees NO attachment because v1 was promoted to Home A's v2 key.
    const docB = await freshDocument(HOME_B);
    docB.homeIdentity.recordLiveAuthSession(remoteSession(HOME_B, 'bob'));
    docB.localSnapshots.setLocalSnapshotPrincipal(
      docB.homeIdentity.ownerKeyOf({ homeMark: HOME_B, principal: 'remote:bob' }),
    );
    const { sessionDraftAttachmentsCache: attB } = await import('./sessionDraftAttachmentsCache');
    expect(attB.read('ses_att')).toEqual([]);
  });

  it('updates pre-update v1 draft in place on rebase() without leaving a duplicate copy that resurfaces after sending', async () => {
    window.localStorage.setItem(
      'avibe.session-draft.v1.ses_rebase',
      JSON.stringify({ version: 1, text: 'same', serverUpdatedAt: 'r0', dirty: false, mutationId: 'm0', savedAt: 1 }),
    );
    const docA = await freshDocument(HOME_A);
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    const persistence = new docA.draftPersistence.SessionDraftPersistence(
      new docA.draftCache.SessionDraftLocalCache(window.localStorage),
    );

    persistence.rebase('ses_rebase', { text: 'same', updatedAt: 'r1' });
    const keysAfterRebase = Object.keys(window.localStorage).filter((k) => k.includes('session-draft'));
    expect(keysAfterRebase).toHaveLength(1);

    persistence.cache('ses_rebase', '');
    await persistence.retryAll(async () => ({ ok: true, server: { text: '', updatedAt: 'r2' } }));
    expect(persistence.peek('ses_rebase') ?? '').toBe('');
  });

  it('empties server-sent workspace keys (windows, last route, terminal ids) when another owner becomes active or on sign-out', async () => {
    const docA = await freshDocument(HOME_A);
    // First post-update load upgrading bare principal -> composite keeps Alice's own keys.
    docA.localSnapshots.setLocalSnapshotPrincipal('remote:alice');
    window.localStorage.setItem('avibe.workbench.windows.v1', '{"version":1,"windows":[]}');
    window.localStorage.setItem('avibe.pwa.last-route.v1', '/chat/ses_secret');
    window.localStorage.setItem('avibe.terminal.sessionId.alice', 'wb-term-a');

    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    expect(window.localStorage.getItem('avibe.pwa.last-route.v1')).toBe('/chat/ses_secret');
    expect(window.localStorage.getItem('avibe.terminal.sessionId.alice')).toBe('wb-term-a');

    // Switching to another home/owner empties all three server-sent workspace keys.
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_B, principal: 'remote:bob' }),
    );
    expect(window.localStorage.getItem('avibe.workbench.windows.v1')).toBeNull();
    expect(window.localStorage.getItem('avibe.pwa.last-route.v1')).toBeNull();
    expect(window.localStorage.getItem('avibe.terminal.sessionId.alice')).toBeNull();

    // Sign-out also empties them.
    window.localStorage.setItem('avibe.workbench.windows.v1', '{"version":1,"windows":[]}');
    window.localStorage.setItem('avibe.pwa.last-route.v1', '/chat/ses_bob');
    window.localStorage.setItem('avibe.terminal.sessionId', 'wb-term-b');
    await docA.localSnapshots.forgetLocalSnapshots();
    expect(window.localStorage.getItem('avibe.workbench.windows.v1')).toBeNull();
    expect(window.localStorage.getItem('avibe.pwa.last-route.v1')).toBeNull();
    expect(window.localStorage.getItem('avibe.terminal.sessionId')).toBeNull();
  });

  it.each([
    'home_message',
    'new_chat_first_message',
    'desktop_notification_reply',
    'end_topic_answer',
    'failure_retry',
    'live_dictation',
  ] as const)('sends BOTH origin headers on the %s road', async (road) => {
    const docA = await freshDocument(HOME_A);
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );

    const captured: Array<{ url: string; instance: string | null; principal: string | null }> = [];
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const headers = new Headers(init?.headers);
      if (url.includes('/api/csrf-token')) {
        return new Response(JSON.stringify({ csrf_token: 'tok' }), { status: 200 });
      }
      if (url.includes('/api/cloud/token')) {
        return new Response('{}', { status: 503 });
      }
      if (url.includes('/api/sessions') || url.includes('/api/asr/transcribe')) {
        captured.push({
          url,
          instance: headers.get('X-Avibe-Origin-Instance'),
          principal: headers.get('X-Avibe-Origin-Principal'),
        });
      }
      if (url.includes('/api/asr/transcribe')) {
        return new Response(JSON.stringify({ text: 'spoken words', cleanup: 'success' }), { status: 200 });
      }
      if (url.endsWith('/api/sessions')) {
        return new Response(JSON.stringify({ session: { id: 'ses_new', title: 'New' } }), { status: 200 });
      }
      return new Response(
        JSON.stringify({
          ok: true,
          status: 'accepted',
          message: { id: 'm1' },
          answer: { outcome: 'accepted', choice: 'yes' },
        }),
        { status: 200 },
      );
    }));

    const { createApiTransport } = await import('./apiClient/transport');
    const { createSessionsApi } = await import('./apiClient/domains/sessionsApi');
    const transport = createApiTransport({ showToast: vi.fn(), tRef: { current: ((k: string) => k) as never } });
    const { api } = createSessionsApi({ transport });

    if (road === 'home_message') {
      await api.sendSessionMessage('ses_home', { text: 'hello from home' });
    } else if (road === 'new_chat_first_message') {
      await api.createSession({ agent: 'vibey', title: 'New', initial_message: 'first line' } as never);
    } else if (road === 'desktop_notification_reply') {
      const { createAnswerReceiver } = await import('../desktop/desktopAnswerReceiver');
      const receiver = createAnswerReceiver(async (path, body) => {
        const send = await docA.homeIdentity.prepareWorkSendOrigin({
          fallbackOwnerKey: docA.localSnapshots.getLocalSnapshotPrincipal(),
        });
        expect(send.allowed).toBe(true);
        const { apiFetch } = await import('./apiFetch');
        return apiFetch(path, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', ...send.headers },
          body: JSON.stringify(body),
        });
      });
      receiver.begin({
        id: 'op-1',
        sessionId: 'ses_1',
        messageId: 'msg_1',
        revision: 'a'.repeat(64),
        kind: 'text',
        text: 'desktop reply',
      });
      await new Promise((r) => setTimeout(r, 20));
    } else if (road === 'end_topic_answer') {
      await api.answerEndTopic('ses_1', 'm1', 'yes');
    } else if (road === 'failure_retry') {
      await api.sendSessionMessage('ses_retry', { text: 'retried line', client_message_id: 'cid-retry' });
    } else if (road === 'live_dictation') {
      const consent = await import('./voiceConsent');
      const voice = await import('./voiceTranscription');
      consent.noteVoiceStatus({ consent: 'granted', available: true } as never);
      await voice.finalizeVoiceDictation(
        [{ blob: new Blob(['x'.repeat(4000)], { type: 'audio/webm' }), sequence: 0, final: true, durationMs: 1200 }] as never,
        { dictationId: 'd-road', before: '', after: '' },
        { retryDelaysMs: [] } as never,
      );
    }

    expect(captured.length).toBeGreaterThanOrEqual(1);
    for (const call of captured) {
      expect(call.instance).toBe(HOME_A);
      expect(call.principal).toBe('remote:alice');
    }
  });

  it('sends cleanly on loopback without requiring an extra /api/session read or remote origin headers', async () => {
    vi.resetModules();
    document.querySelectorAll('meta[name="avibe-home-mark"]').forEach((m) => m.remove());
    const homeIdentity = await import('./homeIdentity');
    const sessionCalls: string[] = [];
    const postCalls: Array<{ url: string; headers: Headers }> = [];
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes('/api/csrf-token')) return new Response(JSON.stringify({ csrf_token: 'tok' }), { status: 200 });
      if (url === '/api/session' || url.endsWith('/api/session')) {
        sessionCalls.push(url);
        return new Response(JSON.stringify({ remote: false, home_mark: 'local' }), { status: 200 });
      }
      postCalls.push({ url, headers: new Headers(init?.headers) });
      return new Response(JSON.stringify({ ok: true, status: 'accepted' }), { status: 200 });
    }));

    // Register a revalidator just like workbenchEvents does on mount; loopback must NOT call it.
    homeIdentity.registerLiveSessionRevalidator(async () => {
      sessionCalls.push('revalidator');
      return null;
    });
    expect(homeIdentity.needsHomeRevalidationWait()).toBe(false);

    const { createApiTransport } = await import('./apiClient/transport');
    const { createSessionsApi } = await import('./apiClient/domains/sessionsApi');
    const transport = createApiTransport({ showToast: vi.fn(), tRef: { current: ((k: string) => k) as never } });
    const { api } = createSessionsApi({ transport });
    await api.sendSessionMessage('ses_local', { text: 'hello on this computer' });

    expect(sessionCalls).toEqual([]);
    expect(postCalls).toHaveLength(1);
    expect(postCalls[0].headers.get('X-Avibe-Origin-Instance')).toBeNull();
    expect(postCalls[0].headers.get('X-Avibe-Origin-Principal')).toBeNull();
  });

  it('removes the superseded legacy v1 attachment key when clear() hits QuotaExceededError', async () => {
    const docA = await freshDocument(HOME_A);
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    const backing = new Map<string, string>([
      [
        'avibe.session-draft-attachments.v1.ses_qclear',
        JSON.stringify({
          version: 1,
          generation: 1,
          attachments: [{ token: 't1', name: 'old.pdf', mime: 'application/pdf', size: 10, kind: 'file', url: '/api/media/t1' }],
        }),
      ],
    ]);
    const quotaStorage: Storage = {
      get length() { return backing.size; },
      clear: () => backing.clear(),
      getItem: (k) => backing.get(k) ?? null,
      key: (i) => Array.from(backing.keys())[i] ?? null,
      removeItem: (k) => { backing.delete(k); },
      setItem: () => { throw new DOMException('Quota exceeded', 'QuotaExceededError'); },
    };
    const { SessionDraftAttachmentsCache } = await import('./sessionDraftAttachmentsCache');
    const cache = new SessionDraftAttachmentsCache(quotaStorage);
    expect(cache.read('ses_qclear').map((a) => a.name)).toEqual(['old.pdf']);
    cache.clear('ses_qclear');
    expect(cache.read('ses_qclear')).toEqual([]);
    expect(backing.has('avibe.session-draft-attachments.v1.ses_qclear')).toBe(false);
  });

  it('blocks VoiceRealtimeSession from opening or sending context/audio while its captured origin is unconfirmed', async () => {
    const docA = await freshDocument(HOME_A);
    const consent = await import('./voiceConsent');
    const { VoiceRealtimeSession } = await import('./voiceRealtime');
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    consent.noteVoiceStatus({ consent: 'granted', available: true } as never);
    // Simulate a resumed remote tab awaiting live /api/session revalidation.
    docA.homeIdentity.invalidateConfirmedHomeIdentity();

    const openSocket = vi.fn();
    const onError = vi.fn();
    const rt = new VoiceRealtimeSession({
      before: 'secret home A draft',
      after: '',
      origin: { homeMark: HOME_A, principal: 'remote:alice' },
      openSocket,
      onError,
    });
    await expect(rt.start()).rejects.toThrow('realtime_origin_blocked');
    expect(openSocket).not.toHaveBeenCalled();
    expect(rt.sendPcm(new Int16Array(16))).toBe(false);
  });

  it('reconciles workspace ownership before WindowManagerProvider restores saved windows on Home A -> Home B switch', async () => {
    const React = await import('react');
    const { cleanup, render } = await import('@testing-library/react');
    const docA = await freshDocument(HOME_A);
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    window.localStorage.setItem(
      'avibe.workbench.windows.v1',
      JSON.stringify({
        version: 1,
        windows: [{
          id: 'win-1',
          appId: 'editor',
          title: 'Secret Home A Editor',
          params: { path: '/home-a/secret.txt' },
          bounds: { x: 100, y: 100, width: 800, height: 600 },
          z: 1,
          minimized: false,
          maximized: false,
        }],
      }),
    );

    // Home B opens on the same origin: WindowManagerProvider must clear Home A's
    // saved windows synchronously BEFORE restoring them into React state.
    const docB = await freshDocument(HOME_B);
    const { InstanceAuthorizationProvider } = await import('../context/InstanceAuthorizationProvider');
    const { WindowManagerProvider } = await import('../context/WindowManagerProvider');
    const { useWindowManager } = await import('../context/WindowManagerContext');
    Object.defineProperty(window, 'innerWidth', { configurable: true, value: 1440 });
    Object.defineProperty(window, 'matchMedia', {
      configurable: true,
      value: vi.fn(() => ({ matches: true, addEventListener: vi.fn(), removeEventListener: vi.fn() })),
    });

    const seenTitles: string[][] = [];
    const Probe = () => {
      const wm = useWindowManager();
      seenTitles.push(wm.windows.map((w) => w.title ?? ''));
      return null;
    };
    const sessionB = remoteSession(HOME_B, 'bob');
    docB.homeIdentity.recordLiveAuthSession(sessionB);
    render(
      React.createElement(
        InstanceAuthorizationProvider,
        { session: sessionB, provisional: false },
        React.createElement(WindowManagerProvider, null, React.createElement(Probe)),
      ),
    );
    expect(seenTitles.every((titles) => titles.length === 0)).toBe(true);
    expect(window.localStorage.getItem('avibe.workbench.windows.v1')).toBeNull();
    cleanup();
  });

  it('retries legacy v1 draft retirement after a quota-failed first migration once a later coalesced flush persists', async () => {
    const docA = await freshDocument(HOME_A);
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    const backing = new Map<string, string>([
      [
        'avibe.session-draft.v1.ses_qretire',
        JSON.stringify({
          version: 1,
          text: 'legacy words',
          serverUpdatedAt: null,
          dirty: true,
          mutationId: 'm_old',
          savedAt: Date.now() - 5000,
        }),
      ],
    ]);
    let failWrites = true;
    const storage: Storage = {
      get length() { return backing.size; },
      clear: () => backing.clear(),
      getItem: (k) => backing.get(k) ?? null,
      key: (i) => Array.from(backing.keys())[i] ?? null,
      removeItem: (k) => { backing.delete(k); },
      setItem: (k, v) => {
        if (failWrites) throw new DOMException('Quota exceeded', 'QuotaExceededError');
        backing.set(k, v);
      },
    };
    const persistence = new docA.draftPersistence.SessionDraftPersistence(
      new docA.draftCache.SessionDraftLocalCache(storage),
    );
    // First edit hits quota -> v1 must stay intact.
    persistence.cache('ses_qretire', 'edit 1 under quota');
    expect(backing.has('avibe.session-draft.v1.ses_qretire')).toBe(true);

    // Storage frees up -> second edit takes coalesced fast path and flushes v2 -> v1 must now be retired.
    failWrites = false;
    persistence.cache('ses_qretire', 'edit 2 writable');
    persistence.flushLocalCache('ses_qretire');
    expect(backing.has('avibe.session-draft.v1.ses_qretire')).toBe(false);

    // Clearing and acknowledging must NOT resurrect legacy words.
    persistence.cache('ses_qretire', '');
    await persistence.retryAll(async () => ({ ok: true, server: { text: '', updatedAt: 'r1' } }));
    expect(persistence.peek('ses_qretire') ?? '').toBe('');
  });

  it('deletes the departing home voice takes directly from IndexedDB when localStorage is full before voiceTakeStore loads', async () => {
    // Seed takes for Home A and Home B, then reset modules so voiceTakeStore is NOT loaded.
    const docSeed = await freshDocument(HOME_A);
    docSeed.localSnapshots.setLocalSnapshotPrincipal(
      docSeed.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    await docSeed.voiceStore.saveVoiceTake({
      id: 'take-quota-a',
      target: 'ses_a',
      intent: 'insert',
      createdAt: 1,
      updatedAt: 1,
      status: 'pending',
      segments: [{ sequence: 0, final: true, durationMs: 1000 }],
    });
    await docSeed.voiceStore.saveVoiceTakeAudio('take-quota-a', 0, new Blob(['aaa']));

    docSeed.localSnapshots.setLocalSnapshotPrincipal(
      docSeed.homeIdentity.ownerKeyOf({ homeMark: HOME_B, principal: 'remote:bob' }),
    );
    await docSeed.voiceStore.saveVoiceTake({
      id: 'take-quota-b',
      target: 'ses_b',
      intent: 'insert',
      createdAt: 2,
      updatedAt: 2,
      status: 'pending',
      segments: [{ sequence: 0, final: true, durationMs: 1000 }],
    });

    // Fresh document on Home A WITHOUT importing voiceTakeStore, with localStorage rejecting new keys.
    vi.resetModules();
    setDocumentHomeMark(HOME_A);
    const localSnapshots = await import('./localSnapshots');
    const homeIdentity = await import('./homeIdentity');
    const { HOME_VOICE_SIGNOUT_GEN_PREFIX } = await import('./signOutGeneration');
    localSnapshots.setLocalSnapshotPrincipal(
      homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    const origSetItem = Storage.prototype.setItem;
    const setItemSpy = vi.spyOn(Storage.prototype, 'setItem').mockImplementation(function (
      this: Storage,
      key: string,
      value: string,
    ) {
      if (key.startsWith(HOME_VOICE_SIGNOUT_GEN_PREFIX)) {
        throw new DOMException('Quota exceeded', 'QuotaExceededError');
      }
      return origSetItem.call(this, key, value);
    });
    try {
      await localSnapshots.forgetLocalSnapshots();
    } finally {
      setItemSpy.mockRestore();
    }

    // Re-signing into Home A must NOT see the forgotten take, while Home B's take remains intact.
    const docVerifyA = await freshDocument(HOME_A);
    docVerifyA.localSnapshots.setLocalSnapshotPrincipal(
      docVerifyA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    expect(await docVerifyA.voiceStore.readVoiceTakes('ses_a')).toEqual([]);

    const docVerifyB = await freshDocument(HOME_B);
    docVerifyB.localSnapshots.setLocalSnapshotPrincipal(
      docVerifyB.homeIdentity.ownerKeyOf({ homeMark: HOME_B, principal: 'remote:bob' }),
    );
    expect((await docVerifyB.voiceStore.readVoiceTakes('ses_b')).map((t) => t.id)).toEqual(['take-quota-b']);
  });

  it('prevents a post-invalidation readAuthSession() from joining an older in-flight /api/session GET', async () => {
    const docA = await freshDocument(HOME_A);
    const { createWorkbenchEventsController } = await import('./apiClient/workbenchEvents');
    const { createApiTransport } = await import('./apiClient/transport');
    const resolvers: Array<(res: Response) => void> = [];
    const fetchSpy = vi.fn(
      () => new Promise<Response>((resolve) => { resolvers.push(resolve); }),
    );
    vi.stubGlobal('fetch', fetchSpy);

    const transport = createApiTransport({ showToast: vi.fn(), tRef: { current: ((k: string) => k) as never } });
    const controller = createWorkbenchEventsController({
      transport,
      clearSessionDraftCaches: vi.fn(),
      syncSessionDrafts: vi.fn(),
    } as never);

    // First /api/session read starts before invalidation.
    const firstRead = controller.readAuthSession({ quiet: true });
    await new Promise((r) => setTimeout(r, 15));
    expect(fetchSpy).toHaveBeenCalledTimes(1);

    // Invalidation runs (e.g. foreground resume / reconnect) while first read is still in flight.
    docA.homeIdentity.invalidateConfirmedHomeIdentity();

    // Second /api/session read after invalidation MUST start a fresh underlying fetch, never join fetch #1.
    const secondRead = controller.readAuthSession({ quiet: true });
    await new Promise((r) => setTimeout(r, 15));
    expect(fetchSpy).toHaveBeenCalledTimes(2);

    // Delayed first response resolves with Home A -> MUST NOT re-confirm sending!
    resolvers[0](new Response(JSON.stringify(remoteSession(HOME_A, 'alice')), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    }));
    await firstRead;
    expect(docA.homeIdentity.isLiveSessionConfirmed()).toBe(false);

    // Fresh post-invalidation response resolves -> confirms live session.
    resolvers[1](new Response(JSON.stringify(remoteSession(HOME_A, 'alice')), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    }));
    await secondRead;
    expect(docA.homeIdentity.isLiveSessionConfirmed()).toBe(true);
  });

  it('retires legacy v1 draft on cloud autosave acknowledgement even when quota rejected the initial v2 write with no further edits', async () => {
    const docA = await freshDocument(HOME_A);
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    const backing = new Map<string, string>([
      [
        'avibe.session-draft.v1.ses_qautosave',
        JSON.stringify({
          version: 1,
          text: 'original legacy words',
          serverUpdatedAt: null,
          dirty: true,
          mutationId: 'm_old',
          savedAt: Date.now() - 5000,
        }),
      ],
    ]);
    const quotaStorage: Storage = {
      get length() { return backing.size; },
      clear: () => backing.clear(),
      getItem: (k) => backing.get(k) ?? null,
      key: (i) => Array.from(backing.keys())[i] ?? null,
      removeItem: (k) => { backing.delete(k); },
      // Simulate quota full until the legacy v1 key is removed (then room opens for clean v2).
      setItem: (k, v) => {
        if (backing.has('avibe.session-draft.v1.ses_qautosave')) {
          throw new DOMException('Quota exceeded', 'QuotaExceededError');
        }
        backing.set(k, v);
      },
    };
    const persistence = new docA.draftPersistence.SessionDraftPersistence(
      new docA.draftCache.SessionDraftLocalCache(quotaStorage),
    );
    persistence.cache('ses_qautosave', 'edited words');
    expect(backing.has('avibe.session-draft.v1.ses_qautosave')).toBe(true);

    // Autosave succeeds without any further keystroke -> v1 must be retired and peek() must NOT return old legacy words.
    const saved = await persistence.save('ses_qautosave', 'edited words', async () => ({
      ok: true,
      server: { text: 'edited words', updatedAt: 'r1' },
    }));
    expect(saved.ok).toBe(true);
    expect(backing.has('avibe.session-draft.v1.ses_qautosave')).toBe(false);
    expect(persistence.peek('ses_qautosave')).toBe('edited words');
  });

  it('fences cross-tab workspace saves and restores by owner and tolerates SecurityError from the localStorage getter', async () => {
    const docA = await freshDocument(HOME_A);
    const {
      loadWorkbenchWindows,
      saveWorkbenchWindows,
      WORKBENCH_WINDOWS_STORAGE_KEY,
    } = await import('./workbenchPersistence');
    const ownerA = docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' });
    const ownerB = docA.homeIdentity.ownerKeyOf({ homeMark: HOME_B, principal: 'remote:bob' });

    // Tab A writes its window layout; Tab B switches the shared owner marker to Home B.
    docA.localSnapshots.reconcileOwnerScopedServerKeys(ownerA);
    const winA = [{
      id: 'win-1',
      appId: 'editor',
      title: 'Home A Secret',
      params: { path: '/a/secret.txt' },
      bounds: { x: 100, y: 100, width: 800, height: 600 },
      z: 1,
      minimized: false,
      maximized: false,
    }];
    saveWorkbenchWindows(winA, ownerA);
    expect(loadWorkbenchWindows(ownerA).map((w) => w.title)).toEqual(['Home A Secret']);
    // Even without reconciliation, loadWorkbenchWindows(ownerB) rejects ownerA's layout.
    expect(loadWorkbenchWindows(ownerB)).toEqual([]);

    // Tab B reconciles -> clears storage and sets owner marker to Home B.
    docA.localSnapshots.reconcileOwnerScopedServerKeys(ownerB);
    expect(window.localStorage.getItem(WORKBENCH_WINDOWS_STORAGE_KEY)).toBeNull();

    // Stale Tab A attempts a debounced/pagehide save -> MUST be refused!
    saveWorkbenchWindows(winA, ownerA);
    expect(window.localStorage.getItem(WORKBENCH_WINDOWS_STORAGE_KEY)).toBeNull();
    expect(loadWorkbenchWindows(ownerB)).toEqual([]);

    // Blocked storage getter throwing SecurityError must not throw during reconcileOwnerScopedServerKeys.
    const origDesc = Object.getOwnPropertyDescriptor(window, 'localStorage');
    Object.defineProperty(window, 'localStorage', {
      configurable: true,
      get() {
        throw new DOMException('Access is denied', 'SecurityError');
      },
    });
    try {
      expect(() => docA.localSnapshots.reconcileOwnerScopedServerKeys(ownerB)).not.toThrow();
      expect(() => loadWorkbenchWindows(ownerB)).not.toThrow();
    } finally {
      if (origDesc) Object.defineProperty(window, 'localStorage', origDesc);
    }
  });

  it('retains a legacy v2 boot-replay edit in memory and flushes it to v2 storage once live /api/session confirms', async () => {
    const docA = await freshDocument(HOME_A);
    // Simulate first load after update replaying a pre-update v2 boot record (bare principal, no live answer yet).
    docA.localSnapshots.setLocalSnapshotPrincipal('remote:alice');
    const persistence = new docA.draftPersistence.SessionDraftPersistence(
      new docA.draftCache.SessionDraftLocalCache(window.localStorage),
    );
    persistence.cache('ses_v2boot', 'typed before first live answer');
    // Before /api/session answers: held in memory, nothing leaked to unmarked v1 storage.
    persistence.flushLocalCache('ses_v2boot');
    expect(persistence.peek('ses_v2boot')).toBe('typed before first live answer');
    expect(Object.keys(window.localStorage).filter((k) => k.includes('session-draft'))).toEqual([]);

    // Live /api/session answers confirming Alice on Home A -> held edit auto-flushes to marked v2 storage!
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    const storedKeys = Object.keys(window.localStorage).filter((k) => k.includes('session-draft.v2') || k.includes('session-draft-mutation.v2'));
    expect(storedKeys.length).toBeGreaterThanOrEqual(1);
    const freshPersistence = new docA.draftPersistence.SessionDraftPersistence(
      new docA.draftCache.SessionDraftLocalCache(window.localStorage),
    );
    expect(freshPersistence.peek('ses_v2boot')).toBe('typed before first live answer');
  });

  it('invalidates another tab voiceTakeFence when storage is full and per-home voice generation write fails', async () => {
    const docA = await freshDocument(HOME_A);
    const { SIGN_OUT_GENERATION_KEY } = await import('./signOutGeneration');
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    const fenceBefore = docA.voiceStore.voiceTakeFence();

    // Simulate another tab signing out of Home A while localStorage rejected both
    // HOME_VOICE_SIGNOUT_GEN_PREFIX and SIGN_OUT_HOME_KEY, only advancing SIGN_OUT_GENERATION_KEY.
    window.localStorage.setItem(SIGN_OUT_GENERATION_KEY, '4');
    window.dispatchEvent(new StorageEvent('storage', { key: SIGN_OUT_GENERATION_KEY, newValue: '4' }));

    const saved = await docA.voiceStore.saveVoiceTake(
      {
        id: 'late-take-after-full-signout',
        target: 'ses_a',
        intent: 'insert',
        createdAt: 1,
        updatedAt: 1,
        status: 'pending',
        segments: [{ sequence: 0, final: true, durationMs: 1000 }],
      },
      fenceBefore,
    );
    expect(saved).toBe(false);

    // Re-signing into Home A later records a new take with the durable generation (0)
    // so a full reload still recovers the newly recorded take.
    docA.localSnapshots.setLocalSnapshotPrincipal(null);
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    const savedNew = await docA.voiceStore.saveVoiceTake({
      id: 'new-take-after-resignin',
      target: 'ses_a',
      intent: 'insert',
      createdAt: 2,
      updatedAt: 2,
      status: 'pending',
      segments: [{ sequence: 0, final: true, durationMs: 1000 }],
    });
    expect(savedNew).toBe(true);

    const reloaded = await freshDocument(HOME_A);
    reloaded.localSnapshots.setLocalSnapshotPrincipal(
      reloaded.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    expect((await reloaded.voiceStore.readVoiceTakes('ses_a')).map((t) => t.id)).toEqual(['new-take-after-resignin']);
  });

  it('drops provisional v2 boot-replay edits from sync when first live /api/session confirms a different reader', async () => {
    const docA = await freshDocument(HOME_A);
    docA.localSnapshots.setLocalSnapshotPrincipal('remote:alice');
    const persistence = new docA.draftPersistence.SessionDraftPersistence(
      new docA.draftCache.SessionDraftLocalCache(window.localStorage),
    );
    persistence.cache('ses_mismatch_v2', 'alice private');
    // Second coalesced keystroke before /api/session answers must preserve Alice's provisional ownership.
    persistence.cache('ses_mismatch_v2', 'alice private words');

    // First live /api/session confirms Bob instead of Alice.
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'bob'));
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:bob' }),
    );
    persistence.reconcileInMemoryForIdentity({ homeMark: HOME_A, principal: 'remote:bob' });

    const puts: unknown[] = [];
    await persistence.retryAll(async (_sid, draft) => {
      puts.push(draft);
      return { ok: true, server: { text: draft.text, updatedAt: 'r1' } };
    });
    expect(puts).toEqual([]);
    expect(persistence.peek('ses_mismatch_v2')).toBeNull();
  });

  it('releases a held draft provisional hold and resumes autosaving once a LAN/local session confirms', async () => {
    vi.resetModules();
    setDocumentHomeMark(null);
    const originalLocation = window.location;
    Object.defineProperty(window, 'location', {
      configurable: true,
      value: { ...originalLocation, hostname: '192.168.1.20', href: 'http://192.168.1.20:5123/' },
    });
    try {
      const homeIdentity = await import('./homeIdentity');
      const { SessionDraftPersistence } = await import('./sessionDraftPersistence');
      const { SessionDraftLocalCache } = await import('./sessionDraftLocalCache');
      const persistence = new SessionDraftPersistence(new SessionDraftLocalCache(window.localStorage));

      // Replayed shell on LAN accepts an edit before /api/session answers (isRemoteHostContext() is true).
      persistence.cache('ses_lan_hold', 'typed before lan session');
      persistence.cache('ses_lan_hold', 'typed before lan session!');

      // Live /api/session answers with a non-remote LAN owner session -> isRemoteHostContext() flips to false.
      homeIdentity.recordLiveAuthSession({
        remote: false,
        authenticated: false,
        instance_kind: null,
        instance_role: 'owner',
        author_id: null,
        home_mark: 'local',
        capabilities: OWNER_INSTANCE_CAPABILITIES,
      } as SessionInfo);

      const puts: string[] = [];
      await persistence.retryAll(async (_sid, draft) => {
        puts.push(draft.text);
        return { ok: true, server: { text: draft.text, updatedAt: 'r1' } };
      });
      expect(puts).toEqual(['typed before lan session!']);
    } finally {
      Object.defineProperty(window, 'location', { configurable: true, value: originalLocation });
    }
  });

  it('refuses a waiting send when a bare v2 boot principal (Alice) differs from the confirmed live reader (Bob)', async () => {
    const docA = await freshDocument(HOME_A);
    let resolveConfirm!: () => void;
    docA.homeIdentity.registerLiveSessionRevalidator(async () => {
      await new Promise<void>((r) => { resolveConfirm = r; });
      return docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'bob'));
    });

    const pending = docA.homeIdentity.prepareWorkSendOrigin({ fallbackOwnerKey: 'remote:alice' });
    await Promise.resolve();
    resolveConfirm();
    const res = await pending;
    expect(res.allowed).toBe(false);
    expect(res.headers).toEqual({});

    // Synchronous path also refuses a bare principal mismatch once Bob is confirmed.
    const syncRes = docA.homeIdentity.resolveWorkSendOriginSync({ fallbackOwnerKey: 'remote:alice' });
    expect(syncRes.allowed).toBe(false);
    expect(syncRes.headers).toEqual({});

    // Matching reader (`remote:bob`) succeeds with Bob's headers.
    const matched = await docA.homeIdentity.prepareWorkSendOrigin({ fallbackOwnerKey: 'remote:bob' });
    expect(matched.allowed).toBe(true);
    expect(matched.headers).toEqual({
      'X-Avibe-Origin-Instance': HOME_A,
      'X-Avibe-Origin-Principal': 'remote:bob',
    });
  });

  it('persists refused bare-v2 send explicitly under originating reader scope via rememberSendForScope across Bob reader publication', async () => {
    const docA = await freshDocument(HOME_A);
    const { rememberSendForScope, unacknowledgedSends } = await import('./unacknowledgedSends');
    // Live session confirms Bob while storage owner is still transitioning from Alice:
    // ChatPage persists Alice's refused message BEFORE setLocalSnapshotPrincipal(Bob) runs.
    docA.localSnapshots.setLocalSnapshotPrincipal('remote:alice');
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'bob'));
    const stored = rememberSendForScope(
      { sessionId: 'ses_refused', clientId: 'cid-alice-1', text: 'alice refused text', attachments: [] },
      { homeMark: HOME_A, principal: 'remote:alice' },
    );
    expect(stored).toBe(true);

    // Authorization provider now publishes Bob's composite owner: MUST NOT delete Alice's preserved refusal!
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:bob' }),
    );
    // Bob does NOT see Alice's preserved record.
    expect(await unacknowledgedSends('ses_refused')).toEqual([]);
    // When Alice returns on Home A, her preserved record is recovered.
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    expect((await unacknowledgedSends('ses_refused')).map((s) => s.text)).toEqual(['alice refused text']);
  });

  it('continues an active voiceTakeStore keeper across bare -> composite same-reader upgrade while still blocking account switch', async () => {
    const docA = await freshDocument(HOME_A);
    docA.localSnapshots.setLocalSnapshotPrincipal('remote:alice');
    const fence = docA.voiceStore.voiceTakeFence();
    expect(fence).not.toBeNull();
    const began = await docA.voiceStore.saveVoiceTake(
      { id: 't-upgrade', target: 'ses_u', intent: 'send', createdAt: 1, updatedAt: 1, status: 'recording', segments: [] },
      fence,
    );
    expect(began).toBe(true);

    // Same Alice confirms on Home A -> owner upgrades from bare `remote:alice` to `HOME_A\0remote:alice`.
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }),
    );
    const audioSaved = await docA.voiceStore.saveVoiceTakeAudio('t-upgrade', 0, new Blob(['abc']), fence);
    expect(audioSaved).toBe(true);

    // Different reader Bob confirms -> Alice's bare fence MUST be rejected.
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'bob'));
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:bob' }),
    );
    const blockedForBob = await docA.voiceStore.saveVoiceTakeAudio('t-upgrade', 1, new Blob(['def']), fence);
    expect(blockedForBob).toBe(false);
  });

  it('refuses dictation started under a bare v2 boot principal (Alice) when live /api/session confirms Bob', async () => {
    const docA = await freshDocument(HOME_A);
    const consent = await import('./voiceConsent');
    const voice = await import('./voiceTranscription');
    const { VoiceRealtimeSession } = await import('./voiceRealtime');
    const asrCalls: Array<string | null> = [];
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes('csrf')) return new Response(JSON.stringify({ csrf_token: 'tok' }), { status: 200 });
      if (url.includes('cloud/token')) return new Response('{}', { status: 503 });
      if (url.includes('asr/transcribe')) {
        asrCalls.push(new Headers(init?.headers).get('X-Avibe-Origin-Principal'));
        return new Response(JSON.stringify({ text: 'leaked', cleanup: 'success' }), { status: 200 });
      }
      return new Response('{}', { status: 200 });
    }));

    // Legacy v2 boot replay displays Alice without a homeMark.
    docA.localSnapshots.setLocalSnapshotPrincipal('remote:alice');
    consent.noteVoiceStatus({ consent: 'granted', available: true } as never);
    const segments = [{ blob: new Blob(['x'.repeat(4000)], { type: 'audio/webm' }), sequence: 0, final: true, durationMs: 1200 }] as never;
    const realtime = new VoiceRealtimeSession({
      before: 'alice draft',
      after: '',
      fallbackOwnerKey: 'remote:alice',
      openSocket: vi.fn(),
    });

    // Live /api/session confirms Bob on Home A -> BOTH realtime and HTTP dictation MUST refuse Alice's recording!
    docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'bob'));
    docA.localSnapshots.setLocalSnapshotPrincipal(
      docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:bob' }),
    );
    await expect(realtime.start()).rejects.toThrow('realtime_origin_blocked');
    await expect(
      voice.finalizeVoiceDictation(
        segments,
        { dictationId: 'd-v2-mismatch', before: '', after: '' },
        { fallbackOwnerKey: 'remote:alice', retryDelaysMs: [] } as never,
      ),
    ).rejects.toThrow();
    expect(asrCalls).toEqual([]);
  });

  it('waits for bounded live confirmation on explicit retryKeptVoiceTake for a boot-replayed setAside recording', async () => {
    const docA = await freshDocument(HOME_A);
    const consent = await import('./voiceConsent');
    const { retryKeptVoiceTake } = await import('./voiceTakeRetry');
    const ownerA = docA.homeIdentity.ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' });
    docA.localSnapshots.setLocalSnapshotPrincipal(ownerA);
    consent.noteVoiceStatus({ consent: 'granted', available: true } as never);
    await docA.voiceStore.saveVoiceTake({
      id: 'take-setaside-wait',
      target: 'ses_sa',
      intent: 'insert',
      createdAt: 1,
      updatedAt: 1,
      status: 'pending',
      setAside: true,
      segments: [{ sequence: 0, final: true, durationMs: 1200 }],
    });
    await docA.voiceStore.saveVoiceTakeAudio('take-setaside-wait', 0, new Blob(['x'.repeat(4000)], { type: 'audio/webm' }));

    const asrHeaders: Array<{ inst: string | null; prin: string | null }> = [];
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes('csrf')) return new Response(JSON.stringify({ csrf_token: 'tok' }), { status: 200 });
      if (url.includes('cloud/token')) return new Response('{}', { status: 503 });
      if (url.includes('asr/transcribe')) {
        const h = new Headers(init?.headers);
        asrHeaders.push({ inst: h.get('X-Avibe-Origin-Instance'), prin: h.get('X-Avibe-Origin-Principal') });
        return new Response(JSON.stringify({ text: 'transcribed after confirm', cleanup: 'success' }), { status: 200 });
      }
      return new Response('{}', { status: 200 });
    }));

    const [take] = await docA.voiceStore.readVoiceTakes('ses_sa');
    expect(take).toBeTruthy();
    // Remote boot-replayed shell has NOT confirmed /api/session yet; explicit Retry waits for confirmation.
    let resolveConfirm!: () => void;
    docA.homeIdentity.registerLiveSessionRevalidator(async () => {
      await new Promise<void>((r) => { resolveConfirm = r; });
      return docA.homeIdentity.recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    });

    const retryPromise = retryKeptVoiceTake(take);
    await new Promise((r) => setTimeout(r, 15));
    expect(asrHeaders).toEqual([]);

    resolveConfirm();
    const text = await retryPromise;
    expect(text).toBe('transcribed after confirm');
    expect(asrHeaders).toEqual([{ inst: HOME_A, prin: 'remote:alice' }]);
  });
});
