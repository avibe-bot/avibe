import { apiFetch } from '../apiFetch';
import { subscribeLocalSnapshotForget, subscribeLocalSnapshotPrincipal } from '../localSnapshots';
import { onPageReactivated } from '../pageActivity';
import { getSafeLocalStorage } from '../safeStorage';
import { sessionDraftAttachmentsCache } from '../sessionDraftAttachmentsCache';
import { quoteToSend, sessionDraftQuotes } from '../sessionDraftQuotes';
import {
  SessionDraftPersistence,
  type SessionDraftSaveResult,
  type SessionDraftServerState,
  type SessionDraftWrite,
} from '../sessionDraftPersistence';
import { normalizeSessionInfo } from '../sessionInfo';
import { isPartnerTopicId } from '../partnerTopicId';
import { SIGN_OUT_GENERATION_KEY } from '../signOutGeneration';
import { forgetSessionUnacknowledgedSends } from '../unacknowledgedSends';
import type { ApiTransport } from './transport';

const SESSION_DRAFT_WRITE_TIMEOUT_MS = 12_000;
const SESSION_DRAFT_RECONCILE_TIMEOUT_MS = 5_000;
const RESEAL_RECHECK_MIN_MS = 1000;
// Retired 现场 bound-reply draft storage prefix; safe to remove after a stable release.
const LEGACY_SESSION_DRAFT_REPLY_PREFIX = 'avibe.session-draft-reply.v1.';

function clearLegacySessionDraftReplyKeys(): void {
  try {
    const storage = getSafeLocalStorage();
    if (!storage) return;
    const toRemove: string[] = [];
    for (let i = 0; i < storage.length; i += 1) {
      const key = storage.key(i);
      if (key?.startsWith(LEGACY_SESSION_DRAFT_REPLY_PREFIX)) toRemove.push(key);
    }
    for (const key of toRemove) storage.removeItem(key);
  } catch {
    // Safe storage: never fail startup if storage access throws.
  }
}

export function sessionDraftServerState(payload: unknown): SessionDraftServerState {
  const row = payload && typeof payload === 'object' ? (payload as Record<string, unknown>) : null;
  return {
    text: typeof row?.text === 'string' ? row.text : '',
    updatedAt: typeof row?.updated_at === 'string' && row.updated_at ? row.updated_at : null,
  };
}

export function createSessionDraftsController(transport: ApiTransport) {
  clearLegacySessionDraftReplyKeys();
  const sessionDraftPersistence = new SessionDraftPersistence();
  let recheckSealedReader = () => {};

  const clearSessionDraftCaches = (sessionId: string) => {
    if (isPartnerTopicId(sessionId)) return; // Only ended: he goes on writing there, so all he had stays.
    // Archive is reversible: keep any unsent draft text locally in this
    // browser so it stands in the input after Bring back, while still
    // clearing staged attachments and unacknowledged sends reclaimed by archive.
    sessionDraftPersistence.preserveForArchive(sessionId);
    sessionDraftAttachmentsCache.clear(sessionId);
    forgetSessionUnacknowledgedSends(sessionId);
  };

  const readSessionDraftServer = async (
    sessionId: string,
    timeoutMs = SESSION_DRAFT_RECONCILE_TIMEOUT_MS,
  ): Promise<SessionDraftServerState | null> => {
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), timeoutMs);
    try {
      const res = await apiFetch(
        `/api/sessions/${encodeURIComponent(sessionId)}/draft`,
        { signal: controller.signal },
      );
      if (!res.ok) return null;
      return sessionDraftServerState(await res.json().catch(() => null));
    } catch {
      return null;
    } finally {
      window.clearTimeout(timeout);
    }
  };

  const writeSessionDraft = async (
    sessionId: string,
    draft: SessionDraftWrite,
  ): Promise<SessionDraftSaveResult> => {
    const controller = new AbortController();
    let timedOut = false;
    // Told only when he changed it: a save of the text alone leaves the instance's quote as it is.
    const held = sessionDraftQuotes.held(sessionId);
    const quote = held.unsaved ? held : null;
    const timeout = window.setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, SESSION_DRAFT_WRITE_TIMEOUT_MS);
    try {
      const { res, payloadJson } = await transport.requestJson(
        `/api/sessions/${encodeURIComponent(sessionId)}/draft`,
        {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            text: draft.text,
            expected_updated_at: draft.expectedUpdatedAt,
            ...(quote ? { quote: quote.quote && quoteToSend(quote.quote) } : {}),
          }),
          signal: controller.signal,
        },
        `/api/sessions/${sessionId}/draft`,
        { handleError: false },
      );
      const hasServerDraft = payloadJson?.draft && typeof payloadJson.draft === 'object';
      const server = sessionDraftServerState(payloadJson?.draft);
      if (res.status === 409 && payloadJson?.code === 'draft_conflict') {
        return { ok: false, conflict: true, server };
      }
      // On an archived chat (or archived partner topic, whose old server draft
      // stays intact), PUT /draft answers 200 with whatever the server still
      // holds rather than what was sent (`sessions_draft_set`). Treat any 200
      // whose returned draft text differs from the stored form of what we sent
      // (`storage/message_deliveries.py:4243`) as not saved so the local copy
      // stays dirty and syncs up once the chat is brought back.
      const expectedStored = draft.text.trim() ? draft.text : '';
      if (res.ok && hasServerDraft && server.text !== expectedStored) {
        return { ok: false };
      }
      if (res.ok && quote) sessionDraftQuotes.saved(sessionId, quote);
      return res.ok
        ? { ok: true, ...(hasServerDraft ? { server } : {}) }
        : { ok: false };
    } catch (error) {
      if (!timedOut) throw error;
      // The request may have committed before its response stalled. Reconcile
      // once before releasing queued successors so they inherit the actual
      // cloud revision instead of manufacturing a conflict from uncertainty.
      const server = await readSessionDraftServer(sessionId);
      if (!server) return { ok: false };
      if (server.text === draft.text) return { ok: true, server };
      return server.updatedAt !== draft.expectedUpdatedAt
        ? { ok: false, conflict: true, server }
        : {
            ok: false,
            server,
            retryConflictIfServerText: draft.text,
          };
    } finally {
      window.clearTimeout(timeout);
    }
  };

  /** Write what this page still owes. A quote alone too: the texts are the same then, and look saved. */
  const writeOwedDraft = (sessionId: string, server: SessionDraftServerState): Promise<SessionDraftSaveResult> => {
    const write = (draft: SessionDraftWrite) => writeSessionDraft(sessionId, draft);
    return sessionDraftQuotes.held(sessionId).unsaved
      ? sessionDraftPersistence.save(sessionId, sessionDraftPersistence.peek(sessionId) ?? server.text, write)
      : sessionDraftPersistence.retry(sessionId, write);
  };

  const rebaseAndRetrySessionDraft = async (
    sessionId: string,
    server: SessionDraftServerState,
  ): Promise<void> => {
    sessionDraftPersistence.rebase(sessionId, server);
    await writeOwedDraft(sessionId, server);
  };

  const syncSessionDrafts = () => {
    void sessionDraftPersistence.retryAll(writeSessionDraft);
  };

  const mountDraftSignOutLifecycle = () => {
    let discards = 0;
    let sealedByOtherTab = false;
    let checking = false;
    let lastCheckAt = 0;
    const discardDrafts = () => {
      discards += 1;
      sealedByOtherTab = false;
      sessionDraftPersistence.discardAll();
      sessionDraftQuotes.discardAll();
      sessionDraftAttachmentsCache.discardAll();
      transport.clearReadCache();
    };
    // A plain read of who the instance says the reader is. It must not go through
    // ``readAuthSession``: that forgets a revoked reader, which tells every other
    // tab to read again, and so on without end.
    const recheckReader = () => {
      if (!sealedByOtherTab || checking || Date.now() - lastCheckAt < RESEAL_RECHECK_MIN_MS) return;
      checking = true;
      lastCheckAt = Date.now();
      const seen = discards;
      void apiFetch('/api/session')
        .then((res) => (res.ok ? res.json() : null))
        .then((payload) => {
          if (seen !== discards || !sealedByOtherTab || !payload) return;
          const session = normalizeSessionInfo(payload);
          if (session.remote && session.authenticated && session.authorization_state === 'current') {
            sealedByOtherTab = false;
            sessionDraftPersistence.reopen();
            sessionDraftQuotes.reopen();
            sessionDraftAttachmentsCache.reopen();
          }
        })
        .catch(() => undefined)
        .finally(() => { checking = false; });
    };
    recheckSealedReader = recheckReader;
    const stopForget = subscribeLocalSnapshotForget(discardDrafts);
    const stopPrincipal = subscribeLocalSnapshotPrincipal((next) => {
      if (!next) return;
      sessionDraftPersistence.reopen();
      sessionDraftQuotes.reopen();
      sessionDraftAttachmentsCache.reopen();
    });
    const onStorage = (event: StorageEvent) => {
      if (event.key !== null && event.key !== SIGN_OUT_GENERATION_KEY) return;
      discardDrafts();
      sealedByOtherTab = true;
      checking = false;
      lastCheckAt = 0;
      recheckReader();
    };
    const stopReactivation = onPageReactivated(() => recheckReader());
    window.addEventListener('storage', onStorage);
    return () => {
      stopForget();
      stopPrincipal();
      stopReactivation();
      recheckSealedReader = () => {};
      window.removeEventListener('storage', onStorage);
    };
  };

  return {
    persistence: sessionDraftPersistence,
    clearSessionDraftCaches,
    readSessionDraftServer,
    writeSessionDraft,
    writeOwedDraft,
    rebaseAndRetrySessionDraft,
    syncSessionDrafts,
    recheckSealedReader: () => recheckSealedReader(),
    mountDraftSignOutLifecycle,
  };
}

export type SessionDraftsController = ReturnType<typeof createSessionDraftsController>;
