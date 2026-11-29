// State & lifecycle hook for Find within the current conversation (avibe-bot/avibe#4238).
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { useApi, type WorkbenchMessage } from '@/context/ApiContext';
import { isTranscriptMessage } from '@/lib/chatMessageTypes';
import {
  buildLocalFindMatches,
  findFlatIndexForAnchor,
  mergeFindMatches,
  pickInitialFlatIndex,
  resolveMatchAtIndex,
  stepFindIndex,
  totalFindMatches,
  type ActiveFindMatch,
  type FindMessageMatch,
} from '@/lib/chatFind';
import { isComposingKey } from '@/lib/imeComposition';
import { useRouteSurfaceWindowEvent } from '@/lib/routeSurfaceActivity';

import { inForegroundSurface, isFindInChatKeydown } from './chatShortcuts';

interface PreFindReadingPosition {
  followingTail: boolean;
  scrollTop: number;
  historicalWindow: boolean;
}

interface ServerFindState {
  sessionId: string;
  query: string;
  includeHarness: boolean;
  matches: FindMessageMatch[] | null;
}

export interface UseChatFindOptions {
  sessionId: string | undefined;
  messages: readonly WorkbenchMessage[];
  showHarnessMessages: boolean;
  showPageActive: boolean;
  historicalWindow: boolean;
  followingTailRef: React.MutableRefObject<boolean>;
  transcriptScrollRef: React.MutableRefObject<HTMLDivElement | null>;
  onLoadAroundWindow: (window: {
    messages: WorkbenchMessage[];
    nextBeforeId: string | null;
    historicalWindow: boolean;
  }) => void;
  onReloadLatest: () => Promise<boolean>;
}

export interface ChatFindController {
  open: boolean;
  query: string;
  focusNonce: number;
  scrollNonce: number;
  totalMatches: number;
  currentMatch: number;
  activeMatch: ActiveFindMatch | null;
  searching: boolean;
  loadingOlder: boolean;
  openFind: () => void;
  closeFind: () => void;
  setQuery: (next: string) => void;
  step: (delta: 1 | -1) => void;
  clearSavedReadingPosition: () => void;
}

const FIND_SERVER_DEBOUNCE_MS = 120;

export function useChatFind({
  sessionId,
  messages,
  showHarnessMessages,
  showPageActive,
  historicalWindow,
  followingTailRef,
  transcriptScrollRef,
  onLoadAroundWindow,
  onReloadLatest,
}: UseChatFindOptions): ChatFindController {
  const api = useApi();
  // Scope open/query state to the session it was opened in so switching sessions or
  // entering Show Page mode closes Find in the same render without cascading effects.
  const [findSession, setFindSession] = useState<{
    sessionId: string;
    query: string;
    activeIndex: number;
  } | null>(null);
  const [focusNonce, setFocusNonce] = useState(0);
  const [scrollNonce, setScrollNonce] = useState(0);
  const [serverState, setServerState] = useState<ServerFindState | null>(null);
  const [settledAroundKey, setSettledAroundKey] = useState<string | null>(null);

  const preFindPositionRef = useRef<PreFindReadingPosition | null>(null);
  const jumpedWindowRef = useRef(false);
  const aroundSeqRef = useRef(0);
  const messagesRef = useRef(messages);
  const activeAnchorRef = useRef<{ messageId: string; occurrenceInMessage: number } | null>(null);

  useEffect(() => {
    messagesRef.current = messages;
  }, [messages]);

  // Clear refs on session switch (refs only — state is already scoped by sessionId).
  useEffect(() => {
    aroundSeqRef.current += 1;
    preFindPositionRef.current = null;
    jumpedWindowRef.current = false;
  }, [sessionId]);

  const open = Boolean(sessionId && !showPageActive && findSession?.sessionId === sessionId);
  const query = open ? (findSession?.query ?? '') : '';
  const activeIndex = open ? (findSession?.activeIndex ?? -1) : -1;

  const loadedMessageIds = useMemo(() => new Set(messages.map((m) => m.id)), [messages]);
  const localMatches = useMemo(
    () => (open && query.trim() ? buildLocalFindMatches(messages, query, showHarnessMessages) : []),
    [open, query, messages, showHarnessMessages],
  );
  const serverSettledForQuery =
    serverState !== null &&
    serverState.sessionId === sessionId &&
    serverState.query === query &&
    serverState.includeHarness === showHarnessMessages;
  const matchingServerMatches = serverSettledForQuery ? serverState.matches : null;

  const mergedMatches = useMemo(
    () => mergeFindMatches(matchingServerMatches, localMatches, loadedMessageIds),
    [matchingServerMatches, localMatches, loadedMessageIds],
  );
  const totalMatches = useMemo(() => totalFindMatches(mergedMatches), [mergedMatches]);
  const clampedActiveIndex =
    totalMatches === 0 ? -1 : activeIndex >= 0 && activeIndex < totalMatches ? activeIndex : totalMatches - 1;
  const activeMatch = useMemo(
    () => (open && query.trim() ? resolveMatchAtIndex(mergedMatches, clampedActiveIndex) : null),
    [open, query, mergedMatches, clampedActiveIndex],
  );

  useEffect(() => {
    activeAnchorRef.current = activeMatch
      ? { messageId: activeMatch.messageId, occurrenceInMessage: activeMatch.occurrenceInMessage }
      : null;
  }, [activeMatch]);

  const searching = Boolean(open && query.trim() && !serverSettledForQuery);
  const aroundKey =
    open && sessionId && activeMatch && !loadedMessageIds.has(activeMatch.messageId)
      ? `${sessionId}:${activeMatch.messageId}`
      : null;
  const loadingOlder = Boolean(aroundKey && settledAroundKey !== aroundKey);

  const clearSavedReadingPosition = useCallback(() => {
    preFindPositionRef.current = null;
    jumpedWindowRef.current = false;
  }, []);

  const closeFind = useCallback(() => {
    aroundSeqRef.current += 1;
    setFindSession(null);
    setServerState(null);
    setSettledAroundKey(null);

    const saved = preFindPositionRef.current;
    const jumped = jumpedWindowRef.current;
    preFindPositionRef.current = null;
    jumpedWindowRef.current = false;
    if (!saved) return;

    if (jumped && !saved.historicalWindow) {
      void onReloadLatest();
      return;
    }

    requestAnimationFrame(() => {
      const el = transcriptScrollRef.current;
      if (!el) return;
      if (saved.followingTail && !historicalWindow) {
        followingTailRef.current = true;
        el.scrollTop = el.scrollHeight;
      } else {
        el.scrollTop = saved.scrollTop;
      }
    });
  }, [followingTailRef, historicalWindow, onReloadLatest, transcriptScrollRef]);

  const openFind = useCallback(() => {
    if (!sessionId || showPageActive) return;
    if (!open) {
      preFindPositionRef.current = {
        followingTail: followingTailRef.current && !historicalWindow,
        scrollTop: transcriptScrollRef.current?.scrollTop ?? 0,
        historicalWindow,
      };
      jumpedWindowRef.current = false;
      setFindSession({ sessionId, query: '', activeIndex: -1 });
      setServerState(null);
      setSettledAroundKey(null);
    }
    setFocusNonce((n) => n + 1);
  }, [followingTailRef, historicalWindow, open, sessionId, showPageActive, transcriptScrollRef]);

  const setQuery = useCallback(
    (next: string) => {
      if (!sessionId) return;
      aroundSeqRef.current += 1;
      setSettledAroundKey(null);
      if (!next.trim()) {
        setFindSession({ sessionId, query: next, activeIndex: -1 });
        setServerState(null);
        return;
      }
      const liveLoadedIds = new Set(messagesRef.current.map((m) => m.id));
      const immediateLocal = buildLocalFindMatches(messagesRef.current, next, showHarnessMessages);
      const initial = pickInitialFlatIndex(immediateLocal, liveLoadedIds);
      setFindSession({ sessionId, query: next, activeIndex: initial });
      if (initial >= 0) setScrollNonce((n) => n + 1);
    },
    [sessionId, showHarnessMessages],
  );

  const step = useCallback(
    (delta: 1 | -1) => {
      if (!sessionId || totalMatches <= 0) return;
      setSettledAroundKey(null);
      setFindSession((prev) => {
        if (!prev || prev.sessionId !== sessionId) return prev;
        return {
          ...prev,
          activeIndex: stepFindIndex(prev.activeIndex, totalMatches, delta),
        };
      });
      setScrollNonce((n) => n + 1);
    },
    [sessionId, totalMatches],
  );

  // Desktop Cmd/Ctrl+F opens/focuses Find only when chat owns the keyboard; Esc closes it.
  useRouteSurfaceWindowEvent(
    'keydown',
    (event) => {
      const target = event.target as Element | null;
      if (isFindInChatKeydown(event, target, { showPageActive })) {
        event.preventDefault();
        openFind();
        return;
      }
      if (
        open &&
        event.key === 'Escape' &&
        !event.defaultPrevented &&
        !isComposingKey(event) &&
        !inForegroundSurface(target)
      ) {
        event.preventDefault();
        closeFind();
      }
    },
    Boolean(sessionId),
  );

  // Query the full stored conversation on the server (debounced + abortable) so matches
  // in unloaded older history are counted accurately and reachable via next/previous.
  useEffect(() => {
    if (!open || !sessionId || !query.trim()) return;
    const controller = new AbortController();
    const requestSessionId = sessionId;
    const requestQuery = query;
    const requestIncludeHarness = showHarnessMessages;

    const timer = window.setTimeout(() => {
      void api
        .findSessionMessages(requestSessionId, requestQuery, {
          includeHarness: requestIncludeHarness,
          signal: controller.signal,
        })
        .then((res) => {
          if (controller.signal.aborted) return;
          const serverMatches = Array.isArray(res?.matches) ? res.matches : [];
          setServerState({
            sessionId: requestSessionId,
            query: requestQuery,
            includeHarness: requestIncludeHarness,
            matches: serverMatches,
          });
          const liveIds = new Set(messagesRef.current.map((m) => m.id));
          const liveLocal = buildLocalFindMatches(messagesRef.current, requestQuery, requestIncludeHarness);
          const nextMerged = mergeFindMatches(serverMatches, liveLocal, liveIds);
          const preserved = findFlatIndexForAnchor(nextMerged, activeAnchorRef.current);
          const nextIndex = preserved !== null ? preserved : pickInitialFlatIndex(nextMerged, liveIds);
          setFindSession((prev) =>
            prev && prev.sessionId === requestSessionId && prev.query === requestQuery
              ? { ...prev, activeIndex: nextIndex }
              : prev,
          );
          if (preserved === null && nextIndex >= 0) setScrollNonce((n) => n + 1);
        })
        .catch(() => {
          if (controller.signal.aborted) return;
          // Offline / failed read: fall back gracefully to loaded-window matches without alarming the user.
          setServerState({
            sessionId: requestSessionId,
            query: requestQuery,
            includeHarness: requestIncludeHarness,
            matches: null,
          });
        });
    }, FIND_SERVER_DEBOUNCE_MS);

    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [api, open, query, sessionId, showHarnessMessages]);

  // Bring an unloaded match into view via the existing ?around_id= endpoint.
  useEffect(() => {
    if (!aroundKey || !sessionId || !activeMatch) return;
    if (settledAroundKey === aroundKey) return;

    const seq = ++aroundSeqRef.current;
    const targetSessionId = sessionId;
    const targetMessageId = activeMatch.messageId;
    const requestKey = aroundKey;
    jumpedWindowRef.current = true;

    void api
      .listSessionMessages(targetSessionId, { aroundId: targetMessageId, cache: false })
      .then((res) => {
        if (aroundSeqRef.current !== seq) return;
        const windowMessages = (res?.messages ?? []).filter(isTranscriptMessage);
        if (windowMessages.length > 0) {
          onLoadAroundWindow({
            messages: windowMessages,
            nextBeforeId: res.next_before_id ?? null,
            historicalWindow: Boolean(res.next_after_id),
          });
          setScrollNonce((n) => n + 1);
        }
        setSettledAroundKey(requestKey);
      })
      .catch(() => {
        if (aroundSeqRef.current !== seq) return;
        setSettledAroundKey(requestKey);
      });
  }, [activeMatch, api, aroundKey, onLoadAroundWindow, sessionId, settledAroundKey]);

  return {
    open,
    query,
    focusNonce,
    scrollNonce,
    totalMatches,
    currentMatch: activeMatch?.globalIndex ?? 0,
    activeMatch,
    searching,
    loadingOlder,
    openFind,
    closeFind,
    setQuery,
    step,
    clearSavedReadingPosition,
  };
}
