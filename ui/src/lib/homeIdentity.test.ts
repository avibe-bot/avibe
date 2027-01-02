/* @vitest-environment jsdom */
import 'fake-indexeddb/auto';

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { declareReplayedShell, readBootSession, recordBootSession } from './bootSession';
import {
  canSendWorkForOrigin,
  clearQuarantinedWorkForTests,
  getConfirmedHomeIdentity,
  HOME_MARK_META_NAME,
  homeIdentityFromSession,
  invalidateConfirmedHomeIdentity,
  LOCAL_HOME_MARK,
  ORIGIN_INSTANCE_HEADER,
  ORIGIN_PRINCIPAL_HEADER,
  originHeadersFor,
  ownerKeyOf,
  recordLiveAuthSession,
  setUnmarkedWorkDispositionForTests,
} from './homeIdentity';
import {
  clearLocalSnapshots,
  readLocalSnapshot,
  setLocalSnapshotPrincipal,
  writeLocalSnapshot,
} from './localSnapshots';
import {
  SESSION_DRAFT_MARKED_MUTATION_PREFIX,
  SESSION_DRAFT_STORAGE_PREFIX,
  SessionDraftLocalCache,
} from './sessionDraftLocalCache';
import { SessionDraftPersistence } from './sessionDraftPersistence';
import { OWNER_INSTANCE_CAPABILITIES, type SessionInfo } from './sessionInfo';
import {
  rememberSend,
  UNACKNOWLEDGED_SEND_MARKED_PREFIX,
  UNACKNOWLEDGED_SEND_PREFIX,
  unacknowledgedSends,
} from './unacknowledgedSends';
import { readVoiceTakes, saveVoiceTake, type VoiceTake } from './voiceTakeStore';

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
  for (const el of document.querySelectorAll(`meta[name="${HOME_MARK_META_NAME}"]`)) {
    el.remove();
  }
  if (mark !== null) {
    const meta = document.createElement('meta');
    meta.setAttribute('name', HOME_MARK_META_NAME);
    meta.setAttribute('content', mark);
    document.head.appendChild(meta);
  }
}

beforeEach(async () => {
  window.localStorage.clear();
  window.sessionStorage.clear();
  setDocumentHomeMark(null);
  invalidateConfirmedHomeIdentity();
  setLocalSnapshotPrincipal(null);
  setUnmarkedWorkDispositionForTests(null);
  clearQuarantinedWorkForTests();
  await clearLocalSnapshots();
});

afterEach(() => {
  setDocumentHomeMark(null);
  invalidateConfirmedHomeIdentity();
  setLocalSnapshotPrincipal(null);
  setUnmarkedWorkDispositionForTests(null);
  clearQuarantinedWorkForTests();
  vi.restoreAllMocks();
});

describe('H3 home + person identity contract', () => {
  it('treats document home mark as early veto on bootSession and iOS avibeReplayedShell, never on setup LAN hosts', () => {
    const root = document.createElement('html');
    const sessA = remoteSession(HOME_A, 'alice');
    recordBootSession(sessA);

    // Matching document mark allows early showing (replayed shell).
    setDocumentHomeMark(HOME_A);
    expect(readBootSession()?.home_mark).toBe(HOME_A);
    declareReplayedShell(true, root);
    expect(root.dataset.avibeReplayedShell).toBe('1');

    // Mismatched document mark (Home B at same address) vetoes BEFORE paint and does not delete record.
    setDocumentHomeMark(HOME_B);
    expect(readBootSession()).toBeNull();
    declareReplayedShell(true, root);
    expect(root.dataset.avibeReplayedShell).toBeUndefined();
    expect(window.localStorage.getItem('avibe.boot-session.v1')).not.toBeNull();

    // Missing document mark (cached/old document) vetoes showing for remote v3 boot record.
    setDocumentHomeMark(null);
    expect(readBootSession()).toBeNull();

    // Setup LAN host (remote: false, author_id: null) is NEVER treated as local.
    expect(homeIdentityFromSession({ remote: false, instance_kind: null, author_id: null })).toBeNull();
    expect(homeIdentityFromSession({ remote: false, instance_kind: null, author_id: 'local' })).toEqual({
      homeMark: LOCAL_HOME_MARK,
      principal: 'local',
    });
  });

  it('isolates marked drafts across homes (same and different account), sends both wire headers, and stops on server mismatch', async () => {
    setDocumentHomeMark(HOME_A);
    recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    setLocalSnapshotPrincipal(ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }));

    const cache = new SessionDraftLocalCache(window.localStorage);
    const persistence = new SessionDraftPersistence(cache);
    persistence.cache('ses_main', 'secret draft for home A');
    persistence.flushLocalCache('ses_main');

    // Stored under v2 key starting with avibe.session-draft (Desktop UNSENT compatible) with explicit marks.
    const storedKeys = Object.keys(window.localStorage).filter((k) =>
      k.startsWith(SESSION_DRAFT_MARKED_MUTATION_PREFIX),
    );
    expect(storedKeys.length).toBe(1);
    const raw = JSON.parse(window.localStorage.getItem(storedKeys[0]!)!);
    expect(raw.homeMark).toBe(HOME_A);
    expect(raw.principal).toBe('remote:alice');

    // Wire headers carry BOTH headers for marked remote work, and NEITHER for unmarked or loopback.
    expect(originHeadersFor({ homeMark: HOME_A, principal: 'remote:alice' })).toEqual({
      [ORIGIN_INSTANCE_HEADER]: HOME_A,
      [ORIGIN_PRINCIPAL_HEADER]: 'remote:alice',
    });
    expect(originHeadersFor(null)).toEqual({});
    expect(originHeadersFor({ homeMark: LOCAL_HOME_MARK, principal: 'local' })).toEqual({});

    // Switch to Home B with the SAME account (remote:alice): Home A's draft is invisible, never sent, never deleted.
    setDocumentHomeMark(HOME_B);
    recordLiveAuthSession(remoteSession(HOME_B, 'alice'));
    setLocalSnapshotPrincipal(ownerKeyOf({ homeMark: HOME_B, principal: 'remote:alice' }));
    const persistenceB = new SessionDraftPersistence(new SessionDraftLocalCache(window.localStorage));
    const putSpy = vi.fn().mockResolvedValue({ ok: true });
    expect(persistenceB.peek('ses_main')).toBeNull();
    await persistenceB.retryAll(putSpy);
    expect(putSpy).not.toHaveBeenCalled();
    expect(window.localStorage.getItem(storedKeys[0]!)).not.toBeNull();

    // Back on Home A: server origin-mismatch refusal stops retry for good in Home A without deleting storage.
    setDocumentHomeMark(HOME_A);
    recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    setLocalSnapshotPrincipal(ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }));
    const persistenceA2 = new SessionDraftPersistence(new SessionDraftLocalCache(window.localStorage));
    const refuseSpy = vi.fn().mockResolvedValue({ ok: false, originMismatch: true });
    await persistenceA2.retryAll(refuseSpy);
    expect(refuseSpy).toHaveBeenCalledTimes(1);
    expect(refuseSpy.mock.calls[0]?.[1]?.origin).toEqual({ homeMark: HOME_A, principal: 'remote:alice' });
    await persistenceA2.retryAll(refuseSpy);
    expect(refuseSpy).toHaveBeenCalledTimes(1); // Quarantined — never retried again.
    expect(window.localStorage.getItem(storedKeys[0]!)).not.toBeNull();
  });

  it('keeps unmarked legacy drafts untouched on passthrough (never stamping headers/storage) and quarantines cleanly when flipped', async () => {
    // Seed an unmarked pre-update v1 draft (or late write from a still-open pre-upgrade tab).
    window.localStorage.setItem(
      `${SESSION_DRAFT_STORAGE_PREFIX}ses_main`,
      JSON.stringify({
        version: 1,
        text: 'old unsaved draft',
        serverUpdatedAt: null,
        dirty: true,
        mutationId: 'legacy-m1',
        savedAt: Date.now() - 5000,
      }),
    );
    setDocumentHomeMark(HOME_A);
    recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    setLocalSnapshotPrincipal(ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }));

    // In version 1 (legacy-passthrough), the draft is visible and syncs with origin=null (NO headers, never stamped).
    const persistence = new SessionDraftPersistence(new SessionDraftLocalCache(window.localStorage));
    expect(persistence.peek('ses_main')).toBe('old unsaved draft');
    const writes: Array<{ text: string; origin: unknown }> = [];
    await persistence.retryAll(async (_sid, draft) => {
      writes.push({ text: draft.text, origin: draft.origin });
      return { ok: false };
    });
    expect(writes).toEqual([{ text: 'old unsaved draft', origin: null }]);
    expect(originHeadersFor(writes[0]?.origin as null)).toEqual({});
    const stillStored = JSON.parse(window.localStorage.getItem(`${SESSION_DRAFT_STORAGE_PREFIX}ses_main`)!);
    expect(stillStored.homeMark).toBeUndefined();
    expect(stillStored.principal).toBeUndefined();

    // Flipping the single policy point to quarantine hides and stops sending without deleting it.
    setUnmarkedWorkDispositionForTests('quarantine');
    const persistenceQ = new SessionDraftPersistence(new SessionDraftLocalCache(window.localStorage));
    const spyQ = vi.fn().mockResolvedValue({ ok: true });
    expect(persistenceQ.peek('ses_main')).toBeNull();
    await persistenceQ.retryAll(spyQ);
    expect(spyQ).not.toHaveBeenCalled();
    expect(window.localStorage.getItem(`${SESSION_DRAFT_STORAGE_PREFIX}ses_main`)).not.toBeNull();
  });

  it('invalidates confirmed remote identity in capture phase on visibility resume and online reconnect', () => {
    setDocumentHomeMark(HOME_A);
    recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    expect(getConfirmedHomeIdentity()).toEqual({ homeMark: HOME_A, principal: 'remote:alice' });
    expect(canSendWorkForOrigin({ homeMark: HOME_A, principal: 'remote:alice' })).toBe(true);

    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    document.dispatchEvent(new Event('visibilitychange'));
    expect(getConfirmedHomeIdentity()).toBeNull();
    expect(canSendWorkForOrigin({ homeMark: HOME_A, principal: 'remote:alice' })).toBe(false);

    recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    expect(getConfirmedHomeIdentity()).toEqual({ homeMark: HOME_A, principal: 'remote:alice' });
    window.dispatchEvent(new Event('online'));
    expect(getConfirmedHomeIdentity()).toBeNull();
    expect(canSendWorkForOrigin({ homeMark: HOME_A, principal: 'remote:alice' })).toBe(false);
  });

  it('isolates snapshots, voice takes, and unacknowledged sends across homes without deleting other homes', async () => {
    setDocumentHomeMark(HOME_A);
    recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    setLocalSnapshotPrincipal(ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }));

    await writeLocalSnapshot('inbox:first-page', 1, ['home-a-chat']);
    const takeA: VoiceTake = {
      id: 'take-a',
      target: 'ses_main',
      intent: 'send',
      createdAt: Date.now(),
      updatedAt: Date.now(),
      status: 'pending',
      segments: [{ sequence: 0, final: true, durationMs: 1200 }],
    };
    expect(await saveVoiceTake(takeA)).toBe(true);
    rememberSend({ sessionId: 'ses_main', clientId: 'cid-a', text: 'in flight on A', attachments: [] });
    expect(Object.keys(window.localStorage).some((k) => k.startsWith(UNACKNOWLEDGED_SEND_MARKED_PREFIX))).toBe(true);

    // Switch to Home B with SAME account alice: sees NONE of Home A's snapshots, voice takes, or sends, and deletes NONE.
    setDocumentHomeMark(HOME_B);
    recordLiveAuthSession(remoteSession(HOME_B, 'alice'));
    setLocalSnapshotPrincipal(ownerKeyOf({ homeMark: HOME_B, principal: 'remote:alice' }));

    expect(await readLocalSnapshot('inbox:first-page', 1, (v) => v)).toBeNull();
    expect(await readVoiceTakes('ses_main')).toEqual([]);
    expect(await unacknowledgedSends('ses_main')).toEqual([]);
    expect(Object.keys(window.localStorage).some((k) => k.startsWith(UNACKNOWLEDGED_SEND_MARKED_PREFIX))).toBe(true);
    expect(Object.keys(window.localStorage).some((k) => k.startsWith(UNACKNOWLEDGED_SEND_PREFIX))).toBe(false);

    // Return to Home A: all of Home A's stored items are still intact!
    setDocumentHomeMark(HOME_A);
    recordLiveAuthSession(remoteSession(HOME_A, 'alice'));
    setLocalSnapshotPrincipal(ownerKeyOf({ homeMark: HOME_A, principal: 'remote:alice' }));
    expect(await readLocalSnapshot('inbox:first-page', 1, (v) => v)).toEqual(['home-a-chat']);
    const takesA = await readVoiceTakes('ses_main');
    expect(takesA.map((t) => t.id)).toEqual(['take-a']);
    expect(takesA[0]?.origin).toEqual({ homeMark: HOME_A, principal: 'remote:alice' });
  });
});
