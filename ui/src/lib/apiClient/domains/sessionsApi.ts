import { REFUSED_SEND_STATUSES, selectApiErrorFields } from '../../../context/apiErrorParse';
import type { TurnActivityGroupWire } from '../../agentActivity';
import type { AgentGraphVisibility } from '../../agentGraph';
import { apiFetch } from '../../apiFetch';
import { chatChromeFromBootstrap } from '../../chatSnapshots';
import {
  beginLocalStoreRead,
  forgetLocalStoreSession,
  recordLocalStorePage,
  recordLocalStoreSession,
  reopenLocalStoreSession,
  type LocalStorePageRequest,
} from '../../localStore';
import { visibilityActivityEvents } from '../../sessionVisibilityEvents';
import { MAX_SEEN_REVISIONS_PER_REQUEST, type ShownRevisionEntry } from '../../messageRevision';
import {
  createSessionDraftsController,
  sessionDraftServerState,
} from '../sessionDrafts';
import { joinDraft, splitDraft } from '../../draftWithQuote';
import { getLocalSnapshotEpoch, getLocalSnapshotPrincipal } from '../../localSnapshots';
import { seenChats } from '../../seenChats';
import { atHand } from '../../atHand';
import { inFlightGetSince } from '../../inFlightGets';
import { passages } from '../../passages';
import { isPendingTopicId, listPendingVoiceSessionIds } from '../../pendingTopicCreate';
import { sessionDraftAttachmentsCache } from '../../sessionDraftAttachmentsCache';
import { sessionDraftQuotes } from '../../sessionDraftQuotes';
import type { Passage } from '../../letters';
import type { Stands } from '../../reactions';
import { isPartnerTopicId } from '../../partnerTopicId';
import { ApiError, INBOX_READ_CACHE_TTL_MS, type ApiTransport } from '../transport';
import {
  canSendWorkForOrigin,
  ensureConfirmedHomeIdentity,
  getConfirmedHomeIdentity,
  isDocumentHomeMismatched,
  isLiveSessionConfirmed,
  isOriginMismatchRejection,
  isRemoteHostContext,
  originHeadersFor,
  parseOwnerKey,
  quarantineRefusedWork,
  type HomeIdentity,
} from '../../homeIdentity';
import type {
  AnswerEndTopicResult,
  ArchivePreview,
  ArchivedChatsPage,
  InboxFeedResult,
  KeepsResult,
  MessageSearchResult,
  MessageVersions,
  PutKeepRequest,
  PutKeepResult,
  PutTodoRequest,
  PutTodoResult,
  SessionRuntimeState,
  TodosResult,
  WorkbenchEventHandlers,
  WorkbenchMessage,
  WorkbenchSession,
  WorkbenchSessionBootstrap,
  WorkbenchSessionCreate,
  WorkbenchSessionReadResult,
  WorkbenchSessionUpdate,
} from '../types';

type SessionActivityPayload = Parameters<NonNullable<WorkbenchEventHandlers['onSessionActivity']>>[0];

// Metadata follows the returned object through the transport's cache. It is
// never written into the server payload or persisted with an Inbox snapshot.
const inboxReadTimes = new WeakMap<InboxFeedResult, number>();

export function inboxReadStartedAt(result: InboxFeedResult): number | undefined {
  return inboxReadTimes.get(result);
}

function noteInboxRead(result: InboxFeedResult, startedAt: number): InboxFeedResult {
  if (result && typeof result === 'object' && !inboxReadTimes.has(result)) {
    inboxReadTimes.set(result, startedAt);
  }
  return result;
}

/** GET /api/sessions/:id carries capabilities as a sibling of the row fields. */
function sessionCanChatFromPayload(
  payload: { capabilities?: { can_chat?: unknown } } | null,
): { can_chat: boolean } | undefined {
  return payload?.capabilities && typeof payload.capabilities.can_chat === 'boolean'
    ? { can_chat: payload.capabilities.can_chat }
    : undefined;
}

function sessionRowFromPayload(payload: WorkbenchSession & { capabilities?: unknown }): WorkbenchSession {
  if (!payload || typeof payload !== 'object') return payload;
  const { capabilities: _capabilities, ...row } = payload;
  return row;
}

export type SessionsApiDeps = {
  transport: ApiTransport;
  emitLocalSessionActivity: (data: SessionActivityPayload) => void;
};

export function createSessionsApi(deps: SessionsApiDeps) {
  const { transport } = deps;
  const {
    getJson,
    getCachedJson,
    requestJson,
    postJson,
    deleteJson,
    patchJson,
    forgetRefusedSession,
    localStoreTicketFor,
    clearReadCacheMatching,
    deleteReadCacheKey,
    onSessionArchived,
    convergeSessionArchived,
  } = transport;

  const drafts = createSessionDraftsController(transport);

  const api = {
    listSessions: (params?: {
      projectId?: string;
      status?: 'active' | 'archived' | 'all';
      limit?: number;
      beforeId?: string;
      q?: string;
      unscoped?: boolean;
      cache?: boolean;
    }): Promise<{ sessions: WorkbenchSession[]; next_before_id: string | null }> => {
      const search = new URLSearchParams();
      if (params?.projectId) search.set('project_id', params.projectId);
      if (params?.status) search.set('status', params.status);
      if (params?.limit) search.set('limit', String(params.limit));
      if (params?.beforeId) search.set('before_id', params.beforeId);
      if (params?.q) search.set('q', params.q);
      if (params?.unscoped) search.set('unscoped', '1');
      const qs = search.toString();
      const path = qs ? `/api/sessions?${qs}` : '/api/sessions';
      return params?.cache === false ? getJson(path) : getCachedJson(path);
    },
    createSession: async (
      payload: WorkbenchSessionCreate,
      options?: { quiet?: boolean; origin?: HomeIdentity | null },
    ): Promise<WorkbenchSession> => {
      const capturedOrigin = options?.origin !== undefined
        ? options.origin
        : (getConfirmedHomeIdentity() ?? parseOwnerKey(getLocalSnapshotPrincipal()));
      if (!isLiveSessionConfirmed() && isRemoteHostContext() && !isDocumentHomeMismatched()) {
        await ensureConfirmedHomeIdentity();
      }
      const origin = capturedOrigin ?? getConfirmedHomeIdentity();
      if (!canSendWorkForOrigin(origin)) {
        throw new ApiError('', 409, 'origin_revalidation_paused');
      }
      if (payload.reuse_empty) {
        const excluded = new Set<string>(payload.exclude_session_ids ?? []);
        const addIfReal = (sid: string) => {
          if (sid && !isPendingTopicId(sid)) excluded.add(sid);
        };
        for (const sid of drafts.persistence.listNonEmptySessionIds()) addIfReal(sid);
        for (const sid of sessionDraftAttachmentsCache.listNonEmptySessionIds()) addIfReal(sid);
        for (const sid of sessionDraftQuotes.listSessionIds()) addIfReal(sid);
        for (const sid of listPendingVoiceSessionIds()) addIfReal(sid);
        if (excluded.size > 0) {
          payload = { ...payload, exclude_session_ids: Array.from(excluded).slice(0, 64) };
        }
      }
      return postJson('/api/sessions', payload, {
        quiet: options?.quiet,
        headers: originHeadersFor(origin),
      });
    },
    forkSession: (sessionId: string): Promise<WorkbenchSession> =>
      postJson(`/api/sessions/${encodeURIComponent(sessionId)}/fork`, {}),
    getSession: async (
      sessionId: string,
      params?: { cache?: boolean; handleError?: boolean },
    ): Promise<WorkbenchSession> => {
      const path = `/api/sessions/${encodeURIComponent(sessionId)}`;
      const startedAt = Date.now();
      const read = params?.handleError === false
        ? apiFetch(path).then((res) => {
          if (res.status === 403 || res.status === 404) void forgetLocalStoreSession(sessionId);
          return res.json();
        })
        : params?.cache === false
          ? getJson(path)
          : getCachedJson(path);
      const ticket = localStoreTicketFor(
        sessionId,
        path,
        startedAt,
        params?.handleError !== false && params?.cache !== false,
      );
      const row = sessionRowFromPayload(await read.catch((error) => {
        forgetRefusedSession(sessionId, error);
        throw error;
      }));
      if (ticket) void recordLocalStoreSession(ticket, row);
      return row;
    },
    getMainSession: async (): Promise<WorkbenchSessionReadResult> => {
      const res = await apiFetch('/api/sessions/main');
      const payload = await res.json().catch(() => null);
      const sessionPayload = payload && typeof payload === 'object' && 'session' in payload
        ? (payload as { session?: unknown }).session
        : payload;
      if (!(res.ok && sessionPayload && typeof sessionPayload === 'object' && typeof (sessionPayload as { id?: unknown }).id === 'string')) {
        return { status: res.status, session: null };
      }
      return {
        status: res.status,
        session: sessionRowFromPayload(sessionPayload as WorkbenchSession & { capabilities?: unknown }),
        capabilities: sessionCanChatFromPayload(payload),
      };
    },
    ensureDesktopMiniSession: async (): Promise<WorkbenchSession> => {
      // No global toast: the pet shows its own copy. Errors still reject, with the code.
      const res = await apiFetch('/api/desktop-mini/session', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({}),
      });
      const payload = await res.json().catch(() => null);
      if (!res.ok || !payload || typeof payload.id !== 'string') {
        const parsed = selectApiErrorFields(payload, `Request failed: /api/desktop-mini/session (${res.status})`);
        throw new ApiError(parsed?.fallback ?? `Request failed (${res.status})`, res.status, parsed?.code ?? null);
      }
      clearReadCacheMatching((path) => path.startsWith('/api/sessions') || path.startsWith('/api/workbench/projects-bootstrap'));
      return sessionRowFromPayload(payload);
    },
    getSessionResult: async (sessionId: string): Promise<WorkbenchSessionReadResult> => {
      const res = await apiFetch(`/api/sessions/${encodeURIComponent(sessionId)}`);
      const payload = await res.json().catch(() => null);
      if (res.status === 403 || res.status === 404) void forgetLocalStoreSession(sessionId);
      if (!(res.ok && payload && typeof payload.id === 'string')) {
        return { status: res.status, session: null };
      }
      return {
        status: res.status,
        session: sessionRowFromPayload(payload),
        capabilities: sessionCanChatFromPayload(payload),
      };
    },
    getSessionBootstrap: async (sessionId: string): Promise<WorkbenchSessionBootstrap> => {
      const read = drafts.persistence.beginRead(sessionId);
      const reader = sessionDraftQuotes.reader();
      const stored = beginLocalStoreRead(sessionId);
      try {
        const payload = await getJson<WorkbenchSessionBootstrap>(
          `/api/sessions/${encodeURIComponent(sessionId)}/bootstrap`,
          // A chat that is gone is said by the page itself.
          { expectedCodes: ['not_found'] },
        ).catch((error) => {
          forgetRefusedSession(sessionId, error);
          throw error;
        });
        void recordLocalStorePage(
          stored,
          { kind: 'tail' },
          payload,
          payload?.session,
          payload ? chatChromeFromBootstrap(payload) : undefined,
        );
        if (payload?.session?.status === 'archived' && !isPartnerTopicId(sessionId)) {
          drafts.clearSessionDraftCaches(sessionId);
          return payload;
        }
        const server = sessionDraftServerState(payload?.draft);
        const draft = drafts.persistence.reconcileRead(sessionId, read, server);
        if (reader === sessionDraftQuotes.reader()) {
          sessionDraftQuotes.read(sessionId, draft, payload?.draft?.quote);
          passages.read(sessionId, payload?.draft?.passages, draft === server.text);
        }
        void drafts.persistence.retry(
          sessionId,
          (next) => drafts.writeSessionDraft(sessionId, next),
        );
        return draft === server.text
          ? payload
          : { ...payload, draft: { ...(payload.draft ?? {}), text: splitDraft(draft).text } };
      } catch (error) {
        drafts.persistence.releaseRead(sessionId, read);
        throw error;
      }
    },
    updateSession: async (
      sessionId: string,
      payload: Partial<WorkbenchSessionUpdate>,
    ): Promise<WorkbenchSession> => {
      const { payloadJson } = await requestJson<WorkbenchSession>(
        `/api/sessions/${encodeURIComponent(sessionId)}`,
        {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        },
        `PATCH /api/sessions/${sessionId}`,
      );
      return payloadJson;
    },
    archiveSession: async (sessionId: string): Promise<WorkbenchSession> => {
      const payload = await deleteJson<WorkbenchSession>(
        `/api/sessions/${encodeURIComponent(sessionId)}`,
      );
      drafts.clearSessionDraftCaches(sessionId);
      clearReadCacheMatching((path) => path.startsWith('/api/archived-chats'));
      return payload;
    },
    discardEmptySession: async (
      sessionId: string,
      options?: { keepalive?: boolean; token?: string | null },
    ): Promise<{ ok: boolean; deleted: boolean }> => {
      const qs = options?.token ? `?token=${encodeURIComponent(options.token)}` : '';
      const path = `/api/sessions/${encodeURIComponent(sessionId)}/empty${qs}`;
      try {
        const { res, payloadJson } = await requestJson<{ ok?: boolean; deleted?: boolean }>(
          path,
          { method: 'DELETE', ...(options?.keepalive ? { keepalive: true } : {}) },
          path,
          { handleError: false },
        );
        const deleted = Boolean(res.ok && payloadJson?.deleted);
        if (deleted) {
          drafts.clearSessionDraftCaches(sessionId);
          void forgetLocalStoreSession(sessionId);
        }
        return { ok: res.ok, deleted };
      } catch {
        return { ok: false, deleted: false };
      }
    },
    restoreSession: async (
      sessionId: string,
      options?: { undo?: boolean; undoToken?: string | null },
    ): Promise<{ session: WorkbenchSession }> => {
      const path = `/api/sessions/${encodeURIComponent(sessionId)}/restore`;
      const startedAt = Date.now();
      const body = options?.undo
        ? { undo: true, ...(options.undoToken ? { undo_token: options.undoToken } : {}) }
        : {};
      const { res, payloadJson } = await requestJson<{ session?: WorkbenchSession; code?: string }>(
        path,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        },
        path,
        { handleError: false },
      );
      if (!res.ok || !payloadJson?.session) {
        const parsed = selectApiErrorFields(payloadJson, `Request failed: ${path} (${res.status})`);
        throw new ApiError(
          parsed?.fallback ?? `Request failed: ${path} (${res.status})`,
          res.status,
          parsed?.code ?? (typeof payloadJson?.code === 'string' ? payloadJson.code : null),
        );
      }
      const restored = sessionRowFromPayload(payloadJson.session as WorkbenchSession & { capabilities?: unknown });
      transport.clearSessionReadCache(sessionId);
      clearReadCacheMatching((p) => p.startsWith('/api/archived-chats') || p.startsWith('/api/topic-list'));
      await reopenLocalStoreSession(sessionId);
      void recordLocalStoreSession(beginLocalStoreRead(sessionId, Math.max(startedAt, Date.now())), restored);
      return { session: restored };
    },
    listArchivedChats: async (params?: {
      limit?: number;
      cursor?: string | null;
      q?: string | null;
      cache?: boolean;
      handleError?: boolean;
    }): Promise<ArchivedChatsPage> => {
      const search = new URLSearchParams();
      if (typeof params?.limit === 'number') search.set('limit', String(params.limit));
      if (params?.cursor) search.set('cursor', params.cursor);
      const query = params?.q?.trim();
      if (query) search.set('q', query);
      const qs = search.toString();
      const path = qs ? `/api/archived-chats?${qs}` : '/api/archived-chats';
      if (params?.handleError === false) {
        // Silent reads still reject on non-2xx so callers never mistake a 503/500/403
        // JSON error body for an empty list or end-of-pagination cursor.
        const res = await apiFetch(path);
        const payload = await res.json().catch(() => null);
        if (!res.ok) {
          const parsed = selectApiErrorFields(payload, `Request failed: ${path} (${res.status})`);
          throw new ApiError(
            parsed?.fallback ?? `Request failed: ${path} (${res.status})`,
            res.status,
            parsed?.code ?? null,
          );
        }
        return payload as ArchivedChatsPage;
      }
      return params?.cache === false
        ? getJson<ArchivedChatsPage>(path)
        : getCachedJson<ArchivedChatsPage>(path);
    },
    convergeSessionArchived,
    onSessionArchived,
    getArchivePreview: (
      sessionId: string,
    ): Promise<ArchivePreview> =>
      getJson(`/api/sessions/${encodeURIComponent(sessionId)}/archive-preview`),
    listSessionMessages: (
      sessionId: string,
      params?: {
        afterId?: string;
        beforeId?: string;
        aroundId?: string;
        aroundNativeId?: string;
        aroundNativePlatform?: string;
        aroundTurnId?: string;
        aroundRunId?: string;
        limit?: number;
        tail?: boolean;
        cache?: boolean;
        /** With `cache: false`: a failure is the caller's alone, without a toast. */
        quiet?: boolean;
      },
    ): Promise<{
      messages: WorkbenchMessage[];
      details_hidden?: boolean;
      last_detail_at?: string | null;
      next_after_id: string | null;
      next_before_id?: string | null;
      anchor_id?: string | null;
    }> => {
      const search = new URLSearchParams();
      if (params?.afterId) search.set('after_id', params.afterId);
      if (params?.beforeId) search.set('before_id', params.beforeId);
      if (params?.aroundId) search.set('around_id', params.aroundId);
      if (params?.aroundNativeId) search.set('around_native_id', params.aroundNativeId);
      if (params?.aroundNativePlatform) search.set('around_native_platform', params.aroundNativePlatform);
      if (params?.aroundTurnId) search.set('around_turn_id', params.aroundTurnId);
      if (params?.aroundRunId) search.set('around_run_id', params.aroundRunId);
      if (params?.limit) search.set('limit', String(params.limit));
      if (params?.tail) search.set('tail', '1');
      const qs = search.toString();
      const base = `/api/sessions/${encodeURIComponent(sessionId)}/messages`;
      const path = qs ? `${base}?${qs}` : base;
      const startedAt = Date.now();
      const read = params?.cache === false
        ? getJson<{
          messages: WorkbenchMessage[];
          next_after_id: string | null;
          next_before_id?: string | null;
          anchor_id?: string | null;
        }>(path, params.quiet ? { quiet: true } : undefined)
        : getCachedJson<{
          messages: WorkbenchMessage[];
          next_after_id: string | null;
          next_before_id?: string | null;
          anchor_id?: string | null;
        }>(path);
      const kind: LocalStorePageRequest['kind'] | null =
        params?.aroundId || params?.aroundNativeId || params?.aroundTurnId || params?.aroundRunId
          ? 'around'
          : params?.tail ? 'tail' : params?.beforeId ? 'before' : null;
      if (kind) {
        const ticket = localStoreTicketFor(sessionId, path, startedAt, params?.cache !== false);
        read.then((answer) => {
          if (ticket) void recordLocalStorePage(ticket, { kind }, answer);
        }, (error) => forgetRefusedSession(sessionId, error));
      }
      return read;
    },
    getSessionActivity: (sessionId: string): Promise<{ groups: TurnActivityGroupWire[] }> =>
      getJson(`/api/sessions/${encodeURIComponent(sessionId)}/activity`),
    getSessionActivityGroup: (sessionId: string, groupId: string): Promise<TurnActivityGroupWire> =>
      getJson(
        `/api/sessions/${encodeURIComponent(sessionId)}/activity?group_id=${encodeURIComponent(groupId)}`,
      ),
    searchMessages: (
      q: string,
      opts?: { limit?: number; includeArchived?: boolean },
    ): Promise<MessageSearchResult> => {
      const search = new URLSearchParams();
      search.set('q', q);
      if (opts?.limit) search.set('limit', String(opts.limit));
      if (opts?.includeArchived) search.set('include_archived', '1');
      return getJson(`/api/search/messages?${search.toString()}`);
    },
    getMessageVersions: (sessionId: string, messageId: string): Promise<MessageVersions> =>
      getJson(
        `/api/sessions/${encodeURIComponent(sessionId)}/messages/${encodeURIComponent(messageId)}/versions`,
        { quiet: true },
      ),
    findSessionMessages: (
      sessionId: string,
      q: string,
      opts?: { includeHarness?: boolean; signal?: AbortSignal },
    ): Promise<{ matches: Array<{ message_id: string; count: number }>; total: number }> => {
      const search = new URLSearchParams();
      search.set('q', q);
      if (opts?.includeHarness === false) search.set('include_harness', '0');
      return getJson(
        `/api/sessions/${encodeURIComponent(sessionId)}/messages/find?${search.toString()}`,
        { quiet: true, signal: opts?.signal },
      );
    },
    sendSessionMessage: async (
      sessionId: string,
      payload: {
        text?: string;
        content?: Record<string, unknown>;
        metadata?: Record<string, unknown>;
        author_id?: string;
        author_name?: string;
        retry_for?: string;
      },
      options?: { origin?: HomeIdentity | null },
    ): Promise<WorkbenchMessage> => {
      const capturedOrigin = options?.origin !== undefined
        ? options.origin
        : (getConfirmedHomeIdentity() ?? parseOwnerKey(getLocalSnapshotPrincipal()));
      if (!isLiveSessionConfirmed() && isRemoteHostContext() && !isDocumentHomeMismatched()) {
        await ensureConfirmedHomeIdentity();
      }
      const origin = capturedOrigin ?? getConfirmedHomeIdentity();
      const clientId = typeof payload.metadata?.client_message_id === 'string'
        ? payload.metadata.client_message_id
        : '';
      const qKey = clientId
        ? `msg:${origin ? `${origin.homeMark}:${origin.principal}` : 'unmarked'}:${sessionId}:${clientId}`
        : undefined;
      if (!canSendWorkForOrigin(origin, qKey)) {
        throw new ApiError('', 409, 'origin_revalidation_paused');
      }
      try {
        return await postJson(`/api/sessions/${encodeURIComponent(sessionId)}/messages`, payload, {
          headers: originHeadersFor(origin),
          // Two say it themselves: the pet, where an answer leaves open whether it arrived, and the card of a spoken
          // message. What is dictated in the pet has no card.
          unnamed: (status) => {
            const told = payload.metadata?.input_surface === 'mini' ? !REFUSED_SEND_STATUSES.has(status) : payload.metadata?.input === 'voice';
            return told ? null : 'chat.queue.sendFailed';
          },
        });
      } catch (error) {
        if (error instanceof ApiError && isOriginMismatchRejection(error.status, error.code) && qKey) {
          quarantineRefusedWork(qKey);
        }
        throw error;
      }
    },
    markSessionRead: (
      sessionId: string,
      untilMessageId?: string,
      opts?: {
        handleError?: boolean;
        seenRevisions?: readonly ShownRevisionEntry[];
        /** With `markRead: false`: these stand on a screen in front, and nobody has moved there. */
        onScreen?: readonly string[];
        markRead?: false;
      },
    ): Promise<{
      updated: number;
      unread_counts: Record<string, number>;
      unread_by_session?: Record<string, number>;
      category_by_session?: Record<string, 'bot' | 'session'>;
      marked_unread?: string[];
    }> => {
      const seenRevisions = opts?.seenRevisions?.slice(0, MAX_SEEN_REVISIONS_PER_REQUEST);
      const body: Record<string, unknown> =
        opts?.markRead === false
          ? {
              ...(seenRevisions && seenRevisions.length > 0 ? { seen_revisions: seenRevisions } : {}),
              ...(opts.onScreen && opts.onScreen.length > 0 ? { on_screen: opts.onScreen } : {}),
              mark_read: false,
            }
          : {
              ...(untilMessageId ? { until_message_id: untilMessageId } : {}),
              ...(seenRevisions && seenRevisions.length > 0 ? { seen_revisions: seenRevisions } : {}),
            };
      return postJson(
        `/api/sessions/${encodeURIComponent(sessionId)}/mark-read`,
        body,
        opts?.handleError !== undefined ? { handleError: opts.handleError } : undefined,
      );
    },
    markSessionUnread: (
      sessionId: string,
      opts?: { handleError?: boolean },
    ): Promise<{
      updated?: number;
      unread_counts?: Record<string, number>;
      unread_by_session?: Record<string, number>;
      category_by_session?: Record<string, 'bot' | 'session'>;
      marked_unread?: string[];
    }> =>
      postJson(
        `/api/sessions/${encodeURIComponent(sessionId)}/mark-unread`,
        {},
        opts?.handleError !== undefined ? { handleError: opts.handleError } : undefined,
      ),
    cancelSession: async (sessionId: string): Promise<{
      ok: boolean;
      status?: string;
      code?: string;
      detail?: string;
      recovered_agent_status?: boolean;
    }> => {
      const { res, payloadJson } = await requestJson(
        `/api/sessions/${encodeURIComponent(sessionId)}/cancel`,
        { method: 'POST' },
        `/api/sessions/${sessionId}/cancel`,
        { handleError: false },
      );
      return { ok: res.ok, ...payloadJson };
    },
    listSessionQueue: (
      sessionId: string,
      options?: { cache?: boolean; quiet?: boolean },
    ): Promise<{ queued: WorkbenchMessage[] }> => {
      const path = `/api/sessions/${encodeURIComponent(sessionId)}/queue`;
      return options?.cache === false ? getJson(path, options.quiet ? { quiet: true } : undefined) : getCachedJson(path);
    },
    // `quiet`: tidying up after something that is done already, so a failure is the caller's alone.
    // `recall`: the words are to be used again, so one the Agent may have got is not removed.
    removeQueuedMessage: async (
      sessionId: string,
      messageId: string,
      options?: { quiet?: boolean; recall?: boolean },
    ): Promise<{ removed: boolean }> => {
      const path = `/api/sessions/${encodeURIComponent(sessionId)}/queue/${encodeURIComponent(messageId)}${options?.recall ? '?recall=1' : ''}`;
      if (!options?.quiet) return deleteJson(path);
      const { res, payloadJson } = await requestJson<{ removed: boolean }>(path, { method: 'DELETE' }, path, { handleError: false });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      return payloadJson;
    },
    sendQueuedNow: async (
      sessionId: string,
      messageId: string,
    ): Promise<{ ok: boolean; status?: string; reason?: string; code?: string; detail?: string }> => {
      const { res, payloadJson } = await requestJson(
        `/api/sessions/${encodeURIComponent(sessionId)}/queue/${encodeURIComponent(messageId)}/send-now`,
        { method: 'POST' },
        `/api/sessions/${sessionId}/queue/${messageId}/send-now`,
        { handleError: false },
      );
      return { ok: res.ok, ...payloadJson };
    },
    getTurnState: async (
      sessionId: string,
      _options?: { handleError?: boolean },
    ): Promise<SessionRuntimeState> => {
      const path = `/api/sessions/${encodeURIComponent(sessionId)}/turn-state`;
      const res = await apiFetch(path);
      if (res.status === 504) {
        deleteReadCacheKey(path);
        return {
          in_flight: null,
          foreground: 'unknown',
          native_turn_started: false,
          pending_input_count: 0,
          background_activities: [],
          pending_activity_output_count: 0,
          connection: 'unknown',
        };
      }
      if (!res.ok) {
        throw new ApiError(`Request failed: ${path} (${res.status})`, res.status, null);
      }
      return res.json();
    },
    /** `null` takes his own back. Answers what stands on the message then. `revision`: the words he saw; when the message
     *  says something else by now, nothing is put there and this fails with `message_changed`. `words`: on these alone. */
    reactToMessage: async (sessionId: string, messageId: string, emoji: string | null, revision: number | null = null, words: Passage | null = null): Promise<Stands> => {
      const path = `/api/sessions/${encodeURIComponent(sessionId)}/messages/${encodeURIComponent(messageId)}/reaction`;
      const [asked, epoch] = [Date.now(), getLocalSnapshotEpoch()];
      const { payloadJson } = await requestJson<Stands & { code?: string; at_hand?: string[] }>(
        path,
        { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ emoji, ...(revision === null ? {} : { revision }), ...(words ? { words } : {}) }) },
        `PUT ${path}`,
        { handleError: false },
      );
      atHand.take(payloadJson?.at_hand, asked, epoch);
      if (!Array.isArray(payloadJson?.reactions)) throw new Error(payloadJson?.code === 'message_changed' ? 'message_changed' : 'reaction_not_saved');
      return payloadJson;
    },
    getTodos: async (): Promise<TodosResult> => {
      const path = '/api/todos';
      const res = await apiFetch(path);
      let payload: unknown;
      try {
        payload = await res.json();
      } catch {
        payload = null;
      }
      if (!res.ok) {
        const fallback = `Request failed: ${path} (${res.status})`;
        const parsed = payload && typeof payload === 'object' ? selectApiErrorFields(payload, fallback) : null;
        throw new ApiError(parsed?.fallback ?? fallback, res.status, parsed?.code ?? null);
      }
      const data = payload as Partial<TodosResult> | null;
      if (!Array.isArray(data?.todos) || !Array.isArray(data?.struck_today)) {
        throw new ApiError(`Invalid response: ${path}`, res.status, null);
      }
      return {
        todos: data.todos,
        struck_today: data.struck_today,
        server_time: typeof data.server_time === 'string' ? data.server_time : new Date().toISOString(),
      };
    },
    putMessageTodo: async (
      sessionId: string,
      messageId: string,
      body: PutTodoRequest,
    ): Promise<PutTodoResult> => {
      const path = `/api/sessions/${encodeURIComponent(sessionId)}/messages/${encodeURIComponent(messageId)}/todo`;
      const payload: Record<string, unknown> = {};
      if (body.n !== undefined) payload.n = body.n;
      if (body.words !== undefined) payload.words = body.words;
      if (body.waits !== undefined) payload.waits = body.waits;
      if ('hurry' in body) payload.hurry = body.hurry;
      const { res, payloadJson } = await requestJson<PutTodoResult & { code?: string; error?: { code?: string; message?: string } | string }>(
        path,
        {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        },
        `PUT ${path}`,
        { handleError: false },
      );
      if (!res.ok) {
        const fallback = `Request failed: ${path} (${res.status})`;
        const parsed = payloadJson && typeof payloadJson === 'object'
          ? selectApiErrorFields(payloadJson, fallback)
          : null;
        const code = parsed?.code
          ?? (typeof payloadJson?.code === 'string' ? payloadJson.code : null);
        throw new ApiError(parsed?.fallback ?? fallback, res.status, code);
      }
      return {
        todo: payloadJson?.todo ?? null,
        changed: Boolean(payloadJson?.changed),
      };
    },
    getKeeps: async (): Promise<KeepsResult> => {
      const path = '/api/keeps';
      const res = await apiFetch(path);
      let payload: unknown;
      try {
        payload = await res.json();
      } catch {
        payload = null;
      }
      if (!res.ok) {
        const fallback = `Request failed: ${path} (${res.status})`;
        const parsed = payload && typeof payload === 'object' ? selectApiErrorFields(payload, fallback) : null;
        throw new ApiError(parsed?.fallback ?? fallback, res.status, parsed?.code ?? null);
      }
      const data = payload as Partial<KeepsResult> | null;
      if (!Array.isArray(data?.keeps)) {
        throw new ApiError(`Invalid response: ${path}`, res.status, null);
      }
      return { keeps: data.keeps };
    },
    putMessageKeep: async (
      sessionId: string,
      messageId: string,
      body: PutKeepRequest,
    ): Promise<PutKeepResult> => {
      const path = `/api/sessions/${encodeURIComponent(sessionId)}/messages/${encodeURIComponent(messageId)}/keep`;
      const payload: Record<string, unknown> = { kept: body.kept };
      if (body.words !== undefined) payload.words = body.words;
      if (body.kept && typeof body.at === 'string' && body.at) payload.at = body.at;
      const { res, payloadJson } = await requestJson<PutKeepResult>(
        path,
        {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        },
        `PUT ${path}`,
        { handleError: false },
      );
      if (!res.ok) {
        const fallback = `Request failed: ${path} (${res.status})`;
        const parsed = payloadJson && typeof payloadJson === 'object'
          ? selectApiErrorFields(payloadJson, fallback)
          : null;
        throw new ApiError(parsed?.fallback ?? fallback, res.status, parsed?.code ?? null);
      }
      return { kept: Boolean(payloadJson?.kept) };
    },
    /** Answer a partner's proposal to end a topic (`content.end_topic`).
     *  200 returns `{ answer: { outcome: "accepted", choice, undo_token? } }` with no user bubble;
     *  409 `already_handled` settles quietly without a failure toast. */
    answerEndTopic: async (
      sessionId: string,
      messageId: string,
      choice: string,
    ): Promise<AnswerEndTopicResult> => {
      const path = `/api/sessions/${encodeURIComponent(sessionId)}/messages`;
      const { res, payloadJson } = await requestJson<{
        answer?: { outcome?: string; choice?: string | null; undo_token?: string | null };
        error?: { code?: string; message?: string } | string;
        code?: string;
      }>(
        path,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ text: choice, metadata: { quick_reply_for: messageId } }),
        },
        `POST ${path}`,
        { handleError: false },
      );
      const outcome = payloadJson?.answer?.outcome;
      const returnedChoice = typeof payloadJson?.answer?.choice === 'string' ? payloadJson.answer.choice : null;
      const undoToken =
        typeof payloadJson?.answer?.undo_token === 'string' && payloadJson.answer.undo_token
          ? payloadJson.answer.undo_token
          : undefined;
      if (res.ok && (outcome === 'accepted' || outcome === 'already_handled')) {
        return {
          outcome,
          choice: returnedChoice ?? (outcome === 'accepted' ? choice : null),
          ...(outcome === 'accepted' && undoToken ? { undo_token: undoToken } : {}),
        };
      }
      if (res.status === 409 && (outcome === 'already_handled' || outcome === 'stale')) {
        return { outcome, choice: returnedChoice };
      }
      const fallback = `Request failed: ${path} (${res.status})`;
      const parsed = payloadJson && typeof payloadJson === 'object'
        ? selectApiErrorFields(payloadJson, fallback)
        : null;
      const code = parsed?.code ?? (typeof payloadJson?.code === 'string' ? payloadJson.code : null);
      throw new ApiError(parsed?.fallback ?? fallback, res.status, code);
    },
    getCachedSessionDraft: (sessionId: string): string | null => {
      const draft = drafts.persistence.peek(sessionId);
      if (draft === null) return null;
      sessionDraftQuotes.read(sessionId, draft, null); // A page that opens without the instance finds both.
      return splitDraft(draft).text;
    },
    cacheSessionDraft: (sessionId: string, text: string): void => {
      drafts.recheckSealedReader();
      drafts.persistence.cache(sessionId, joinDraft(text, sessionDraftQuotes.target(sessionId)));
    },
    getSessionDraft: async (sessionId: string): Promise<{ text: string }> => {
      const read = drafts.persistence.beginRead(sessionId);
      const reader = sessionDraftQuotes.reader();
      try {
        const payload = await getJson(`/api/sessions/${encodeURIComponent(sessionId)}/draft`);
        const server = sessionDraftServerState(payload);
        const draft = drafts.persistence.reconcileRead(sessionId, read, server);
        if (reader === sessionDraftQuotes.reader()) {
          sessionDraftQuotes.read(sessionId, draft, payload?.quote);
          passages.read(sessionId, payload?.passages, draft === server.text);
        }
        void drafts.persistence.retry(
          sessionId,
          (next) => drafts.writeSessionDraft(sessionId, next),
        );
        return { text: splitDraft(draft).text };
      } catch (error) {
        drafts.persistence.releaseRead(sessionId, read);
        throw error;
      }
    },
    setSessionDraft: (sessionId: string, text: string): Promise<{ ok: boolean }> =>
      drafts.persistence.save(
        sessionId,
        joinDraft(text, sessionDraftQuotes.target(sessionId)),
        (draft) => drafts.writeSessionDraft(sessionId, draft),
      ),
    reconcileSessionDraftAfterSend: (
      sessionId: string,
      draft: { text: string; updated_at: string | null },
    ): Promise<void> => drafts.rebaseAndRetrySessionDraft(sessionId, sessionDraftServerState(draft)),
    recoverSessionDraftAfterRejectedSend: async (sessionId: string): Promise<void> => {
      drafts.persistence.markRejectedSend(sessionId);
      const server = await drafts.readSessionDraftServer(sessionId);
      if (!server) return;
      await drafts.rebaseAndRetrySessionDraft(sessionId, server);
    },
    listInbox: (params?: {
      platform?: string;
      unreadOnly?: boolean;
      countsOnly?: boolean;
      limit?: number;
      before?: string;
      onlySession?: string;
      cache?: boolean;
      handleError?: boolean;
      quiet?: boolean;
      backgroundPush?: boolean;
    }): Promise<InboxFeedResult> => {
      const search = new URLSearchParams();
      if (params?.platform) search.set('platform', params.platform);
      if (params?.unreadOnly) search.set('unread_only', '1');
      if (params?.countsOnly) search.set('counts_only', '1');
      if (params?.limit) search.set('limit', String(params.limit));
      if (params?.before) search.set('before', params.before);
      if (params?.onlySession) search.set('session', params.onlySession);
      const qs = search.toString();
      const path = qs ? `/api/inbox?${qs}` : '/api/inbox';
      if (params?.backgroundPush) {
        const answer = apiFetch(path, { headers: { 'X-Avibe-Background-Push': '1' } });
        const startedAt = inFlightGetSince(path) ?? Date.now();
        return answer.then(async (response) => {
          if (!response.ok) throw new ApiError(`Background Inbox refresh failed (${response.status})`, response.status, null);
          return noteInboxRead(await response.json(), startedAt);
        });
      }
      const options = { handleError: params?.handleError, quiet: params?.quiet };
      const epoch = getLocalSnapshotEpoch();
      const asked = inFlightGetSince(path) ?? Date.now();
      const answer = params?.cache === false
        ? getJson<InboxFeedResult>(path, options)
        : getCachedJson<InboxFeedResult>(path, INBOX_READ_CACHE_TTL_MS, options);
      const startedAt = inFlightGetSince(path) ?? asked;
      return answer.then((result) => {
        noteInboxRead(result, startedAt);
        seenChats.read(result?.seen_by_session, asked, epoch, result?.seen_waiting);
        atHand.take(result?.at_hand, asked, epoch);
        return result;
      });
    },
    setSessionVisibility: async (
      sessionId: string,
      visibility: AgentGraphVisibility,
      options?: { handleError?: boolean },
    ): Promise<WorkbenchSession> => {
      const path = `/api/sessions/${encodeURIComponent(sessionId)}`;
      let session: WorkbenchSession;
      if (options?.handleError === false) {
        const { res, payloadJson } = await requestJson<WorkbenchSession>(
          path,
          {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ visibility }),
          },
          path,
          { handleError: false },
        );
        if (!res.ok) {
          const fallback = `Request failed: ${path} (${res.status})`;
          const parsed = selectApiErrorFields(payloadJson, fallback);
          throw new ApiError(parsed?.fallback ?? fallback, res.status, parsed?.code ?? null);
        }
        session = payloadJson;
      } else {
        session = await patchJson<WorkbenchSession>(path, { visibility });
      }
      for (const event of visibilityActivityEvents({
        sessionId,
        scopeId: session.scope_id,
        title: session.title,
        visibility,
      })) {
        deps.emitLocalSessionActivity(event);
      }
      return session;
    },
  };

  return {
    api,
    clearSessionDraftCaches: drafts.clearSessionDraftCaches,
    syncSessionDrafts: drafts.syncSessionDrafts,
    mountDraftSignOutLifecycle: drafts.mountDraftSignOutLifecycle,
  };
}

export type SessionsApi = ReturnType<typeof createSessionsApi>['api'];
