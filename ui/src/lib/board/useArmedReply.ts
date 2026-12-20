import { useCallback, useEffect, useRef, useState } from 'react';
import { useLocation, useNavigate, useSearchParams } from 'react-router-dom';

import { useApi } from '@/context/ApiContext';

import { envelopesApi, subscribeLocalEnvelopeMutation } from './envelopesApi';
import {
  BoundReplyOperationTracker,
  readBoardReplyLocationState,
  sessionDraftReplyCache,
  stripBoardReplyLocationState,
  type ArmedReplyAsk,
} from './replyDraft';

/** Minimum gap between consecutive envelope verification reads so bursts coalesce. */
const VERIFY_COALESCE_MS = 250;
/** How long the inline closed-ask notice stays in the reply chip's place before leaving. */
export const REPLY_CLOSED_NOTICE_MS = 5_000;

export interface UseArmedReplyOptions {
  sessionId: string | undefined;
  /** True only when the board feature is enabled (`useWhiteboardEnabled()`). Inert when false. */
  enabled: boolean;
  /** True when the session can receive composer messages (not archived/system/read-only). */
  writable: boolean;
}

export interface BoundSendTicket {
  sessionId: string;
  reply: ArmedReplyAsk;
  operationId: string;
  clearGeneration: number;
}

export type ArmedReplyNotice =
  | { kind: 'armed'; subject: string }
  | { kind: 'closed' };

export interface UseArmedReplyResult {
  /** Currently armed reply for this chat's composer, or null. */
  armedReply: ArmedReplyAsk | null;
  /** Latest ref for synchronous reads inside send handlers. */
  armedReplyRef: React.MutableRefObject<ArmedReplyAsk | null>;
  /** Polite screen-reader status when a chip arms or is dropped because the ask closed. */
  replyNotice: ArmedReplyNotice | null;
  /** Clear the transient closed-ask notice (e.g. when the user sends a message). */
  clearClosedNotice: () => void;
  /** Dismiss the chip (`×`): clears draft persistence and resets retry tracking. */
  dismissReply: () => void;
  /**
   * Optimistically claim the armed reply for an outgoing composer send.
   * Returns a ticket (with fresh or retried `operationId`) if armed, or null if ordinary send.
   */
  beginBoundSend: (text: string, attachmentTokens?: readonly string[]) => BoundSendTicket | null;
  /** Commit an accepted bound send (clears retry `operation_id`). */
  confirmBoundSend: () => void;
  /** Drop the armed reply permanently after `409 stale` or archive (clears retry `operation_id`). */
  discardBoundSend: () => void;
  /**
   * Restore the armed reply after a failed send if nothing replaced it meanwhile.
   * Pass `resetOperationId: true` on `409 operation_conflict` so the next attempt gets a fresh UUID.
   */
  restoreBoundSend: (ticket: BoundSendTicket, opts?: { resetOperationId?: boolean }) => void;
  /**
   * Restore a bound reply recovered from an unacknowledged send after reload/teardown,
   * re-seeding its `operation_id` so retrying the recovered text reuses it.
   */
  recoverBoundReply: (
    reply: ArmedReplyAsk & { operationId: string },
    text: string,
    attachmentTokens?: readonly string[],
  ) => void;
  /** Disarm immediately if this message was answered locally (e.g. a quick-reply button tap in chat). */
  markMessageAnswered: (messageId: string) => void;
}

/**
 * Manages the chat composer's armed 找你 reply chip:
 * - Arms ONLY when coming from a 找你 row (`location.state.boardReply`), or restored from
 *   this session's unsent draft cache (`sessionDraftReplyCache`) — never from `?msg=` alone.
 * - Inert when `enabled` is false (board off) or `!writable` (zero network calls, zero SSE).
 * - Watches `GET /api/inbox/envelopes` while armed (coalesced, at most one in-flight GET)
 *   and automatically clears the chip if the ask is closed, cleared, or answered meanwhile.
 */
export function useArmedReply({
  sessionId,
  enabled,
  writable,
}: UseArmedReplyOptions): UseArmedReplyResult {
  const location = useLocation();
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const { connectWorkbenchEvents } = useApi();

  const deepLinkMessageId = searchParams.get('msg');
  const active = enabled && writable && Boolean(sessionId);
  const incoming = active && sessionId
    ? readBoardReplyLocationState(location.state, sessionId, deepLinkMessageId)
    : null;
  const syncKey = `${active ? '1' : '0'}:${sessionId ?? ''}:${location.key}`;

  const [opTracker] = useState(() => new BoundReplyOperationTracker());
  const [state, setState] = useState<{
    syncKey: string;
    reply: ArmedReplyAsk | null;
    notice: ArmedReplyNotice | null;
  }>(() => {
    const initialReply = !active || !sessionId
      ? null
      : (incoming ?? sessionDraftReplyCache.read(sessionId));
    return {
      syncKey,
      reply: initialReply,
      notice: incoming ? { kind: 'armed', subject: incoming.subject } : null,
    };
  });

  if (state.syncKey !== syncKey) {
    const nextReply = !active || !sessionId
      ? null
      : (incoming ?? sessionDraftReplyCache.read(sessionId));
    const sameSession = state.syncKey.split(':')[1] === (sessionId ?? '');
    setState({
      syncKey,
      reply: nextReply,
      notice: incoming
        ? { kind: 'armed', subject: incoming.subject }
        : sameSession && nextReply
          ? state.notice
          : null,
    });
  }

  const armedReply = active ? state.reply : null;
  const replyNotice = active ? state.notice : null;
  const armedReplyRef = useRef<ArmedReplyAsk | null>(armedReply);
  const sessionIdRef = useRef(sessionId);
  const mountedRef = useRef(true);
  const verifyInFlightRef = useRef(false);
  const verifyPendingRef = useRef(false);
  const verifyLastEndedAtRef = useRef(0);
  const verifyTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const verifyAbortRef = useRef<AbortController | null>(null);

  useEffect(() => {
    armedReplyRef.current = armedReply;
  }, [armedReply]);

  useEffect(() => {
    sessionIdRef.current = sessionId;
  }, [sessionId]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      verifyAbortRef.current?.abort();
      if (verifyTimerRef.current !== null) {
        clearTimeout(verifyTimerRef.current);
        verifyTimerRef.current = null;
      }
    };
  }, []);

  // Persist an incoming row handoff and strip `boardReply` from router history state
  // while preserving `?msg=`, or clear retry tracking when inactive/unarmed.
  useEffect(() => {
    if (!active || !sessionId) {
      opTracker.clear();
      return;
    }
    const nextIncoming = readBoardReplyLocationState(location.state, sessionId, deepLinkMessageId);
    if (nextIncoming) {
      sessionDraftReplyCache.write(sessionId, nextIncoming);
      opTracker.clear();
      const nextState = stripBoardReplyLocationState(location.state);
      navigate(`${location.pathname}${location.search}${location.hash}`, {
        replace: true,
        state: nextState,
      });
      return;
    }
    if (!sessionDraftReplyCache.read(sessionId)) {
      opTracker.clear();
    }
  }, [
    active,
    deepLinkMessageId,
    location.hash,
    location.key,
    location.pathname,
    location.search,
    location.state,
    navigate,
    opTracker,
    sessionId,
  ]);

  const setArmedReplyValue = useCallback(
    (next: ArmedReplyAsk | null, notice?: ArmedReplyNotice | null) => {
      armedReplyRef.current = next;
      setState((prev) => ({
        syncKey: prev.syncKey,
        reply: next,
        notice: notice === undefined ? prev.notice : notice,
      }));
    },
    [],
  );

  const clearForSession = useCallback((
    targetSessionId: string | undefined,
    notice: ArmedReplyNotice | null = null,
  ) => {
    if (targetSessionId) {
      sessionDraftReplyCache.clear(targetSessionId);
    }
    opTracker.clear();
    if (mountedRef.current && targetSessionId === sessionIdRef.current) {
      setArmedReplyValue(null, notice);
    }
  }, [opTracker, setArmedReplyValue]);

  const dismissReply = useCallback(() => {
    clearForSession(sessionIdRef.current, null);
  }, [clearForSession]);

  const clearClosedNotice = useCallback(() => {
    setState((prev) =>
      prev.notice?.kind === 'closed' ? { ...prev, notice: null } : prev,
    );
  }, []);

  useEffect(() => {
    if (replyNotice?.kind !== 'closed') return undefined;
    const timer = setTimeout(() => {
      setState((prev) =>
        prev.notice === replyNotice ? { ...prev, notice: null } : prev,
      );
    }, REPLY_CLOSED_NOTICE_MS);
    return () => clearTimeout(timer);
  }, [replyNotice]);

  const markMessageAnswered = useCallback((messageId: string) => {
    const current = armedReplyRef.current;
    if (!current || current.messageId !== messageId) return;
    clearForSession(current.sessionId, null);
  }, [clearForSession]);

  // Verify the armed ask is still open and unanswered; auto-clear if closed meanwhile.
  // At most one GET is in flight at a time, with a single trailing call coalesced after it.
  const verifyArmedAsk = useCallback(async () => {
    const current = armedReplyRef.current;
    if (!active || !sessionId || !current || current.sessionId !== sessionId) return;
    if (verifyInFlightRef.current) {
      verifyPendingRef.current = true;
      return;
    }
    verifyInFlightRef.current = true;
    try {
      do {
        verifyPendingRef.current = false;
        const snapshot = armedReplyRef.current;
        if (!snapshot || snapshot.sessionId !== sessionIdRef.current) break;
        const controller = new AbortController();
        verifyAbortRef.current = controller;
        try {
          const result = await envelopesApi.list(controller.signal);
          if (controller.signal.aborted || !mountedRef.current) continue;
          const live = armedReplyRef.current;
          if (!live || live.sessionId !== snapshot.sessionId || live.messageId !== snapshot.messageId) {
            continue;
          }
          if (!result.enabled) {
            clearForSession(live.sessionId, { kind: 'closed' });
            continue;
          }
          const match = result.rows.find(
            (row) => row.message_id === live.messageId && row.session_id === live.sessionId,
          );
          if (!match) {
            // Only a complete list proves absence means the ask closed; a truncated page may omit it.
            if (!result.truncated) {
              clearForSession(live.sessionId, { kind: 'closed' });
            }
          } else if (match.expects !== 'reply' || Boolean(match.answered_at)) {
            clearForSession(live.sessionId, { kind: 'closed' });
          }
        } catch {
          // Keep the armed chip on transient network errors; never drop blindly offline.
        } finally {
          verifyLastEndedAtRef.current = Date.now();
        }
      } while (verifyPendingRef.current && mountedRef.current && armedReplyRef.current !== null);
    } finally {
      verifyInFlightRef.current = false;
    }
  }, [active, clearForSession, sessionId]);

  const scheduleVerify = useCallback(() => {
    if (verifyInFlightRef.current) {
      verifyPendingRef.current = true;
      return;
    }
    const elapsed = Date.now() - verifyLastEndedAtRef.current;
    if (elapsed >= VERIFY_COALESCE_MS) {
      void verifyArmedAsk();
      return;
    }
    if (verifyTimerRef.current !== null) return;
    verifyTimerRef.current = setTimeout(() => {
      verifyTimerRef.current = null;
      if (mountedRef.current) void verifyArmedAsk();
    }, VERIFY_COALESCE_MS - elapsed);
  }, [verifyArmedAsk]);

  const armedKey = active && armedReply ? `${armedReply.sessionId}:${armedReply.messageId}` : null;

  useEffect(() => {
    if (!armedKey || !sessionId) {
      verifyAbortRef.current?.abort();
      verifyPendingRef.current = false;
      if (verifyTimerRef.current !== null) {
        clearTimeout(verifyTimerRef.current);
        verifyTimerRef.current = null;
      }
      return;
    }
    void verifyArmedAsk();
    const recheck = () => {
      scheduleVerify();
    };
    const recheckIfSession = (data?: { session_id?: string | null }) => {
      if (!data?.session_id || data.session_id === sessionId) {
        scheduleVerify();
      }
    };
    const unsubscribeEvents = connectWorkbenchEvents({
      onConnected: recheck,
      onInboxSessionUpdated: recheck,
      onTurnEnd: recheckIfSession,
      onSessionActivity: recheckIfSession,
      onAuthorizationChanged: recheck,
    });
    const unsubscribeLocalEnvelope = subscribeLocalEnvelopeMutation((event) => {
      if (armedReplyRef.current?.messageId === event.messageId) {
        scheduleVerify();
      }
    });
    return () => {
      unsubscribeEvents();
      unsubscribeLocalEnvelope();
    };
  }, [armedKey, connectWorkbenchEvents, scheduleVerify, sessionId, verifyArmedAsk]);

  const beginBoundSend = useCallback((
    text: string,
    attachmentTokens?: readonly string[],
  ): BoundSendTicket | null => {
    const current = armedReplyRef.current;
    const sid = sessionIdRef.current;
    if (!active || !sid || !current || current.sessionId !== sid) return null;
    const operationId = opTracker.operationIdFor({
      sessionId: sid,
      messageId: current.messageId,
      revision: current.revision,
      text,
      attachmentTokens,
    });
    const clearGeneration = sessionDraftReplyCache.clear(sid);
    setArmedReplyValue(null, null);
    return {
      sessionId: sid,
      reply: current,
      operationId,
      clearGeneration,
    };
  }, [active, opTracker, setArmedReplyValue]);

  const confirmBoundSend = useCallback(() => {
    opTracker.clear();
  }, [opTracker]);

  const discardBoundSend = useCallback(() => {
    opTracker.clear();
  }, [opTracker]);

  const restoreBoundSend = useCallback((
    ticket: BoundSendTicket,
    opts?: { resetOperationId?: boolean },
  ) => {
    if (opts?.resetOperationId) {
      opTracker.clear();
    }
    const restored = sessionDraftReplyCache.writeIfGeneration(
      ticket.sessionId,
      ticket.clearGeneration,
      ticket.reply,
    );
    if (restored && mountedRef.current && sessionIdRef.current === ticket.sessionId) {
      setArmedReplyValue(ticket.reply, null);
    }
  }, [opTracker, setArmedReplyValue]);

  const recoverBoundReply = useCallback((
    recovered: ArmedReplyAsk & { operationId: string },
    text: string,
    attachmentTokens?: readonly string[],
  ) => {
    if (!active || sessionIdRef.current !== recovered.sessionId) return;
    // Do not clobber a newer reply target the user already armed in this chat.
    if (armedReplyRef.current) return;
    const reply: ArmedReplyAsk = {
      sessionId: recovered.sessionId,
      messageId: recovered.messageId,
      subject: recovered.subject,
      revision: recovered.revision,
    };
    sessionDraftReplyCache.write(reply.sessionId, reply);
    opTracker.seed({
      sessionId: reply.sessionId,
      messageId: reply.messageId,
      revision: reply.revision,
      text,
      attachmentTokens,
      operationId: recovered.operationId,
    });
    setArmedReplyValue(reply, { kind: 'armed', subject: reply.subject });
  }, [active, opTracker, setArmedReplyValue]);

  return {
    armedReply,
    armedReplyRef,
    replyNotice,
    clearClosedNotice,
    dismissReply,
    beginBoundSend,
    confirmBoundSend,
    discardBoundSend,
    restoreBoundSend,
    recoverBoundReply,
    markMessageAnswered,
  };
}
