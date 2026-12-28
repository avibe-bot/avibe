// State & lifecycle hook for Find within the current conversation (avibe-bot/avibe#4238).
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { ApiError, useApi, type WorkbenchMessage } from '@/context/ApiContext';
import { isTranscriptMessage } from '@/lib/chatMessageTypes';
import { fenceWindowAgainstHeld } from '@/lib/messageRevision';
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
import type { Counted } from './useConversationBot';

export interface WindowSliceSnapshot extends Counted {
  messages: WorkbenchMessage[];
  nextBeforeId: string | null;
  historicalWindow: boolean;
}

export interface PreserveLatestWindowOptions {
  messages: WorkbenchMessage[];
  nextBeforeId: string | null;
  anchorMessageId: string | null;
}

export interface ReloadLatestWindowOptions {
  preserveWindow?: PreserveLatestWindowOptions | null;
  isCancelled?: () => boolean;
}

type ReconciledLatestWindow =
  | {
      kind: 'window';
      messages: WorkbenchMessage[];
      nextBeforeId: string | null;
      historicalWindow: boolean;
    }
  | { kind: 'need_around' };

interface SessionMessagesPageFetcher {
  listSessionMessages: (
    sessionId: string,
    params?: { aroundId?: string; limit?: number; tail?: boolean; cache?: boolean },
  ) => Promise<{
    messages: WorkbenchMessage[];
    details_hidden?: boolean;
    last_detail_at?: string | null;
    next_after_id: string | null;
    next_before_id?: string | null;
  }>;
}

/**
 * Fetch the live tail (`limit: 50`) and reconcile it with an optional pre-Find paginated
 * latest window, falling back to `aroundId` when >50 new replies arrived while Find was open.
 */
export async function loadRestoredLatestWindow(
  fetcher: SessionMessagesPageFetcher,
  sessionId: string,
  preserveWindow: PreserveLatestWindowOptions | null | undefined,
  maxRetained: number,
): Promise<WindowSliceSnapshot | null> {
  const res = await fetcher.listSessionMessages(sessionId, { limit: 50, tail: true, cache: false });
  const tailMessages = res.messages.filter(isTranscriptMessage);
  // Nothing but what this chat leaves out is a window too: an empty one.
  if (tailMessages.length === 0 && !res.details_hidden) return null;

  let nextMessages = tailMessages;
  let nextBeforeId = res.next_before_id ?? null;
  let nextHistorical = false;

  if (preserveWindow && preserveWindow.messages.length > 0) {
    const reconciled = reconcileLatestWithSavedWindow(
      preserveWindow,
      tailMessages,
      res.next_before_id ?? null,
      maxRetained,
    );
    if (reconciled.kind === 'window') {
      nextMessages = reconciled.messages;
      nextBeforeId = reconciled.nextBeforeId;
      nextHistorical = reconciled.historicalWindow;
    } else if (preserveWindow.anchorMessageId) {
      // More than 50 new replies arrived while Find was open, pushing the saved anchor
      // out of the newest-50 tail: reload around the saved anchor using camelCase `aroundId`.
      try {
        const aroundRes = await fetcher.listSessionMessages(sessionId, {
          aroundId: preserveWindow.anchorMessageId,
          limit: 50,
          cache: false,
        });
        const aroundMessages = aroundRes.messages.filter(isTranscriptMessage);
        if (aroundMessages.some((m) => m.id === preserveWindow.anchorMessageId)) {
          nextMessages = aroundMessages;
          nextBeforeId = aroundRes.next_before_id ?? null;
          nextHistorical = Boolean(aroundRes.next_after_id);
        }
      } catch {
        // Anchor no longer exists or aroundId failed: fall back to the fresh live tail.
      }
    }
  }

  return {
    messages: nextMessages,
    nextBeforeId,
    historicalWindow: nextHistorical,
    details_hidden: res.details_hidden,
    last_detail_at: res.last_detail_at,
  };
}

/**
 * Reconcile a freshly loaded live tail (`limit: 50`) with a pre-Find paginated latest window
 * (`historicalWindow: false`) so restoring reading position keeps an anchor paged above the
 * newest 50 messages while still adopting newly arrived or edited live-tail rows.
 */
function reconcileLatestWithSavedWindow(
  savedWindow: PreserveLatestWindowOptions,
  tailMessages: WorkbenchMessage[],
  tailNextBeforeId: string | null,
  maxRetained: number,
): ReconciledLatestWindow {
  if (tailMessages.length === 0) {
    return {
      kind: 'window',
      messages: savedWindow.messages,
      nextBeforeId: savedWindow.nextBeforeId,
      historicalWindow: false,
    };
  }
  const tailIds = new Set(tailMessages.map((m) => m.id));
  const firstOverlapIdx = savedWindow.messages.findIndex((m) => tailIds.has(m.id));
  if (firstOverlapIdx < 0) {
    return { kind: 'need_around' };
  }
  const fencedTail = fenceWindowAgainstHeld(savedWindow.messages, tailMessages);
  if (firstOverlapIdx === 0) {
    return {
      kind: 'window',
      messages: fencedTail,
      nextBeforeId: tailNextBeforeId,
      historicalWindow: false,
    };
  }
  const merged = [...savedWindow.messages.slice(0, firstOverlapIdx), ...fencedTail];
  if (merged.length <= maxRetained) {
    return {
      kind: 'window',
      messages: merged,
      nextBeforeId: savedWindow.nextBeforeId,
      historicalWindow: false,
    };
  }
  const tailSlice = merged.slice(merged.length - maxRetained);
  if (!savedWindow.anchorMessageId || tailSlice.some((m) => m.id === savedWindow.anchorMessageId)) {
    return {
      kind: 'window',
      messages: tailSlice,
      nextBeforeId: tailSlice[0]?.id ?? null,
      historicalWindow: false,
    };
  }
  // Keeping the newest maxRetained rows would drop the reader's saved anchor: retain the
  // contiguous older slice containing that anchor as a detached historical window.
  return {
    kind: 'window',
    messages: merged.slice(0, maxRetained),
    nextBeforeId: savedWindow.nextBeforeId,
    historicalWindow: true,
  };
}

interface PreFindReadingPosition {
  followingTail: boolean;
  scrollTop: number;
  historicalWindow: boolean;
  anchorMessageId: string | null;
  anchorOffsetTop: number;
  /** Snapshot of the raw `messages` state (never pending sends): restored directly when
   *  `historicalWindow` was true, or reconciled against the live tail when the reader had
   *  paginated above the newest 50 messages while still attached to the latest window. */
  windowSnapshot: WindowSliceSnapshot | null;
}

interface FindAnchor {
  messageId: string;
  occurrenceInMessage: number;
}

interface ServerFindState {
  sessionId: string;
  query: string;
  includeHarness: boolean;
  attempt: number;
  matches: FindMessageMatch[] | null;
  failed: boolean;
  refused: boolean;
}

export interface UseChatFindOptions {
  sessionId: string | undefined;
  /** Rendered transcript rows (including optimistic pending sends) for live local matching. */
  messages: readonly WorkbenchMessage[];
  /** Raw persisted `messages` state (excluding optimistic pending sends) for window snapshot restore. */
  storedMessages?: readonly WorkbenchMessage[];
  olderCursor: string | null;
  showHarnessMessages: boolean;
  showPageActive: boolean;
  historicalWindow: boolean;
  followingTailRef: React.MutableRefObject<boolean>;
  transcriptScrollRef: React.MutableRefObject<HTMLDivElement | null>;
  onLoadAroundWindow: (window: WindowSliceSnapshot) => void;
  onReloadLatest: (options?: ReloadLatestWindowOptions) => Promise<boolean>;
  onFocusFallback?: () => void;
}

export interface ChatFindController {
  open: boolean;
  query: string;
  focusNonce: number;
  scrollNonce: number;
  totalMatches: number;
  currentMatch: number;
  activeMatch: ActiveFindMatch | null;
  matchedMessageIds: ReadonlySet<string>;
  searching: boolean;
  searchError: boolean;
  loadingOlder: boolean;
  openFind: () => void;
  closeFind: () => void;
  setQuery: (next: string) => void;
  retryFind: () => void;
  step: (delta: 1 | -1) => void;
  clearSavedReadingPosition: () => void;
}

const FIND_SERVER_DEBOUNCE_MS = 120;
const EMPTY_MATCHED_IDS: ReadonlySet<string> = new Set();
const EMPTY_FIND_MATCHES: FindMessageMatch[] = [];

function captureVisibleRowAnchor(el: HTMLDivElement | null): { messageId: string | null; offsetTop: number } {
  if (!el) return { messageId: null, offsetTop: 0 };
  const containerTop = el.getBoundingClientRect().top;
  const rows = el.querySelectorAll<HTMLElement>('[data-message-id]');
  for (const row of rows) {
    const rect = row.getBoundingClientRect();
    if (rect.bottom > containerTop) {
      const id = row.getAttribute('data-message-id');
      if (id) return { messageId: id, offsetTop: rect.top - containerTop };
    }
  }
  return { messageId: null, offsetTop: 0 };
}

function restoreReadingScroll(
  el: HTMLDivElement | null,
  saved: PreFindReadingPosition,
  followingTailRef: React.MutableRefObject<boolean>,
  historicalWindow: boolean,
  fallbackToBottom = false,
): void {
  if (!el) return;
  if (saved.followingTail && !historicalWindow) {
    followingTailRef.current = true;
    el.scrollTop = el.scrollHeight;
    return;
  }
  if (saved.anchorMessageId) {
    const escaped =
      typeof CSS !== 'undefined' && typeof CSS.escape === 'function'
        ? CSS.escape(saved.anchorMessageId)
        : saved.anchorMessageId.replace(/["\\]/g, '\\$&');
    const row = el.querySelector<HTMLElement>(`[data-message-id="${escaped}"]`);
    if (row) {
      const containerTop = el.getBoundingClientRect().top;
      const currentOffset = row.getBoundingClientRect().top - containerTop;
      el.scrollTop = Math.max(0, el.scrollTop + (currentOffset - saved.anchorOffsetTop));
      return;
    }
  }
  if (fallbackToBottom && !historicalWindow) {
    followingTailRef.current = true;
    el.scrollTop = el.scrollHeight;
    return;
  }
  el.scrollTop = saved.scrollTop;
}

export function useChatFind({
  sessionId,
  messages,
  storedMessages,
  olderCursor,
  showHarnessMessages,
  showPageActive,
  historicalWindow,
  followingTailRef,
  transcriptScrollRef,
  onLoadAroundWindow,
  onReloadLatest,
  onFocusFallback,
}: UseChatFindOptions): ChatFindController {
  const api = useApi();
  // Anchor the active match by (messageId, occurrenceInMessage) instead of flat index so
  // live arrivals, Hide-details toggles, or server reconciliation never drift the highlight.
  const [findSession, setFindSession] = useState<{
    sessionId: string;
    query: string;
    anchor: FindAnchor | null;
    localSeed?: {
      messages: readonly WorkbenchMessage[];
      showHarnessMessages: boolean;
      matches: FindMessageMatch[];
    } | null;
  } | null>(null);
  const [focusNonce, setFocusNonce] = useState(0);
  const [scrollNonce, setScrollNonce] = useState(0);
  const [retryNonce, setRetryNonce] = useState(0);
  const [serverState, setServerState] = useState<ServerFindState | null>(null);
  const [settledAroundKey, setSettledAroundKey] = useState<string | null>(null);

  // Immediately clear stale Find state when switching sessions or entering Show Page mode
  // so returning to an earlier session or leaving Show Page never resurrects an old Find bar.
  if (findSession && (findSession.sessionId !== sessionId || showPageActive)) {
    setFindSession(null);
    setServerState(null);
    setSettledAroundKey(null);
  }

  const preFindPositionRef = useRef<PreFindReadingPosition | null>(null);
  const previousFocusRef = useRef<HTMLElement | null>(null);
  const jumpedWindowRef = useRef(false);
  const aroundSeqRef = useRef(0);
  // Separate generation counter for close-time restores so the around_id effect's cleanup
  // (when closing Find clears aroundKey) cannot cancel the restore's scroll/focus callbacks.
  const restoreSeqRef = useRef(0);
  const messagesRef = useRef(messages);
  const storedMessagesRef = useRef(storedMessages ?? messages);
  const olderCursorRef = useRef(olderCursor);

  useEffect(() => {
    messagesRef.current = messages;
  }, [messages]);

  useEffect(() => {
    storedMessagesRef.current = storedMessages ?? messages;
  }, [storedMessages, messages]);

  useEffect(() => {
    olderCursorRef.current = olderCursor;
  }, [olderCursor]);

  useEffect(() => {
    aroundSeqRef.current += 1;
    restoreSeqRef.current += 1;
    preFindPositionRef.current = null;
    previousFocusRef.current = null;
    jumpedWindowRef.current = false;
  }, [sessionId]);

  const restoreSavedPosition = useCallback(
    (saved: PreFindReadingPosition, jumped: boolean, afterRestore?: () => void) => {
      const restoreSeq = ++restoreSeqRef.current;
      if (jumped) {
        if (!saved.historicalWindow) {
          // Latest window: always reload the live tail so replies delivered while in a
          // historical Find window are never lost. When the reader was scrolled up inside a
          // paginated latest window, pass the pre-Find slice so the saved reading anchor
          // above the newest 50 messages is preserved across reconciliation.
          const preserveWindow: PreserveLatestWindowOptions | null =
            !saved.followingTail && saved.windowSnapshot && saved.windowSnapshot.messages.length > 0
              ? {
                  messages: saved.windowSnapshot.messages,
                  nextBeforeId: saved.windowSnapshot.nextBeforeId,
                  anchorMessageId: saved.anchorMessageId,
                }
              : null;
          void onReloadLatest({
            preserveWindow,
            isCancelled: () => restoreSeqRef.current !== restoreSeq,
          }).then((applied) => {
            if (restoreSeqRef.current !== restoreSeq) return;
            requestAnimationFrame(() => {
              if (restoreSeqRef.current !== restoreSeq) return;
              if (!applied) {
                afterRestore?.();
                return;
              }
              requestAnimationFrame(() => {
                if (restoreSeqRef.current !== restoreSeq) return;
                restoreReadingScroll(transcriptScrollRef.current, saved, followingTailRef, false, true);
                afterRestore?.();
              });
            });
          });
          return;
        }
        if (saved.windowSnapshot && saved.windowSnapshot.messages.length > 0) {
          onLoadAroundWindow(saved.windowSnapshot);
          requestAnimationFrame(() => {
            if (restoreSeqRef.current !== restoreSeq) return;
            requestAnimationFrame(() => {
              if (restoreSeqRef.current !== restoreSeq) return;
              restoreReadingScroll(transcriptScrollRef.current, saved, followingTailRef, true);
              afterRestore?.();
            });
          });
          return;
        }
      }

      requestAnimationFrame(() => {
        if (restoreSeqRef.current !== restoreSeq) return;
        restoreReadingScroll(transcriptScrollRef.current, saved, followingTailRef, historicalWindow);
        afterRestore?.();
      });
    },
    [followingTailRef, historicalWindow, onLoadAroundWindow, onReloadLatest, transcriptScrollRef],
  );

  // Entering Show Page mode closes Find; if Find had already jumped to older history,
  // restore the pre-Find window cleanly so leaving Show Page never strands the reader in old history.
  useEffect(() => {
    if (!showPageActive) return;
    aroundSeqRef.current += 1;
    previousFocusRef.current = null;
    const saved = preFindPositionRef.current;
    const jumped = jumpedWindowRef.current;
    preFindPositionRef.current = null;
    jumpedWindowRef.current = false;
    if (saved && jumped) {
      restoreSavedPosition(saved, true);
    }
  }, [showPageActive, restoreSavedPosition]);

  const open = Boolean(sessionId && !showPageActive && findSession?.sessionId === sessionId);
  const query = open ? (findSession?.query ?? '') : '';

  const loadedMessageIds = useMemo(() => new Set(messages.map((m) => m.id)), [messages]);
  const localMatches = useMemo(() => {
    if (!open || !query.trim()) return EMPTY_FIND_MATCHES;
    const seed = findSession?.localSeed;
    if (seed && seed.messages === messages && seed.showHarnessMessages === showHarnessMessages) {
      return seed.matches;
    }
    return buildLocalFindMatches(messages, query, showHarnessMessages);
  }, [open, query, messages, showHarnessMessages, findSession?.localSeed]);
  const latestLocalMatchesRef = useRef<{
    messages: readonly WorkbenchMessage[];
    query: string;
    showHarnessMessages: boolean;
    matches: FindMessageMatch[];
  } | null>(null);
  useEffect(() => {
    latestLocalMatchesRef.current =
      open && query.trim()
        ? { messages, query, showHarnessMessages, matches: localMatches }
        : null;
  }, [open, query, messages, showHarnessMessages, localMatches]);
  const serverSettledForQuery =
    serverState !== null &&
    serverState.sessionId === sessionId &&
    serverState.query === query &&
    serverState.includeHarness === showHarnessMessages &&
    serverState.attempt === retryNonce;
  const serverMatchesForQuery =
    serverState !== null &&
    serverState.sessionId === sessionId &&
    serverState.query === query &&
    serverState.includeHarness === showHarnessMessages
      ? serverState.matches
      : null;
  const searchFailed = Boolean(open && query.trim() && serverSettledForQuery && serverState.failed);
  const searchRefused = Boolean(open && query.trim() && serverSettledForQuery && serverState.refused);
  const matchingServerMatches = searchRefused ? null : serverMatchesForQuery;

  const persistedSource = storedMessages ?? messages;
  const loadedStoredMessageIds = useMemo(
    () => new Set(persistedSource.map((m) => m.id)),
    [persistedSource],
  );
  const persistedLocalMatches = useMemo(
    () => localMatches.filter((entry) => loadedStoredMessageIds.has(entry.message_id)),
    [localMatches, loadedStoredMessageIds],
  );

  // Retain live matches from newly arrived or updated persisted replies in the session-wide
  // index during render so jumping away to an older `?around_id=` window never drops them
  // from total/Next (and without triggering a cascading setState inside useEffect).
  const reconciledServerMatches = useMemo(() => {
    if (!open || !query.trim() || !serverSettledForQuery || !serverState?.matches) {
      return null;
    }
    const next = mergeFindMatches(serverState.matches, persistedLocalMatches, loadedStoredMessageIds);
    if (
      next.length === serverState.matches.length &&
      next.every(
        (entry, idx) =>
          entry.message_id === serverState.matches![idx].message_id &&
          entry.count === serverState.matches![idx].count,
      )
    ) {
      return serverState.matches;
    }
    return next;
  }, [
    open,
    query,
    serverSettledForQuery,
    serverState,
    persistedLocalMatches,
    loadedStoredMessageIds,
  ]);

  if (serverState && reconciledServerMatches && reconciledServerMatches !== serverState.matches) {
    setServerState({ ...serverState, matches: reconciledServerMatches });
  }

  const mergedMatches = useMemo(
    () => (searchRefused ? EMPTY_FIND_MATCHES : mergeFindMatches(matchingServerMatches, localMatches, loadedMessageIds)),
    [searchRefused, matchingServerMatches, localMatches, loadedMessageIds],
  );
  const totalMatches = useMemo(() => totalFindMatches(mergedMatches), [mergedMatches]);
  const matchedMessageIds = useMemo<ReadonlySet<string>>(
    () => (open && query.trim() && mergedMatches.length > 0
      ? new Set(mergedMatches.map((entry) => entry.message_id))
      : EMPTY_MATCHED_IDS),
    [open, query, mergedMatches],
  );

  const resolvedFlatIndex = useMemo(() => {
    if (!open || !query.trim() || totalMatches === 0) return -1;
    const anchored = findFlatIndexForAnchor(mergedMatches, findSession?.anchor ?? null);
    return anchored !== null ? anchored : pickInitialFlatIndex(mergedMatches, loadedMessageIds);
  }, [open, query, totalMatches, mergedMatches, findSession?.anchor, loadedMessageIds]);

  const activeMatch = useMemo(
    () => (open && query.trim() ? resolveMatchAtIndex(mergedMatches, resolvedFlatIndex) : null),
    [open, query, mergedMatches, resolvedFlatIndex],
  );

  const searching = Boolean(open && query.trim() && !serverSettledForQuery);
  const aroundTargetId =
    open && sessionId && activeMatch && !loadedMessageIds.has(activeMatch.messageId)
      ? activeMatch.messageId
      : null;
  const aroundKey = aroundTargetId && sessionId ? `${sessionId}:${aroundTargetId}` : null;
  const loadingOlder = Boolean(aroundKey && settledAroundKey !== aroundKey);

  const clearSavedReadingPosition = useCallback(() => {
    // Composer submission takes ownership of the live tail: retire any in-flight Find
    // navigation or close-time restore so an older around_id load cannot overwrite it.
    aroundSeqRef.current += 1;
    restoreSeqRef.current += 1;
    preFindPositionRef.current = null;
    previousFocusRef.current = null;
    jumpedWindowRef.current = false;
    setFindSession(null);
    setServerState(null);
    setSettledAroundKey(null);
  }, []);

  const closeFind = useCallback(() => {
    aroundSeqRef.current += 1;
    setFindSession(null);
    setServerState(null);
    setSettledAroundKey(null);

    const prevFocus = previousFocusRef.current;
    previousFocusRef.current = null;

    const saved = preFindPositionRef.current;
    const jumped = jumpedWindowRef.current;
    preFindPositionRef.current = null;
    jumpedWindowRef.current = false;

    const restoreFocus = () => {
      if (prevFocus && prevFocus.isConnected) {
        prevFocus.focus({ preventScroll: true });
      } else {
        onFocusFallback?.();
      }
    };

    if (!saved) {
      requestAnimationFrame(restoreFocus);
      return;
    }

    restoreSavedPosition(saved, jumped, restoreFocus);
  }, [onFocusFallback, restoreSavedPosition]);

  const openFind = useCallback(() => {
    if (!sessionId || showPageActive) return;
    if (!open) {
      // Invalidate any in-flight close-time restore before opening a new Find cycle.
      aroundSeqRef.current += 1;
      restoreSeqRef.current += 1;
      const activeEl = typeof document !== 'undefined' ? document.activeElement : null;
      previousFocusRef.current =
        activeEl instanceof HTMLElement && activeEl !== document.body ? activeEl : null;
      const el = transcriptScrollRef.current;
      const rowAnchor = captureVisibleRowAnchor(el);
      preFindPositionRef.current = {
        followingTail: followingTailRef.current && !historicalWindow,
        scrollTop: el?.scrollTop ?? 0,
        historicalWindow,
        anchorMessageId: rowAnchor.messageId,
        anchorOffsetTop: rowAnchor.offsetTop,
        windowSnapshot:
          storedMessagesRef.current.length > 0
            ? {
                messages: [...storedMessagesRef.current],
                nextBeforeId: olderCursorRef.current,
                historicalWindow,
              }
            : null,
      };
      jumpedWindowRef.current = false;
      setFindSession({ sessionId, query: '', anchor: null });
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
        setFindSession({ sessionId, query: next, anchor: null });
        setServerState(null);
        return;
      }
      const currentMessages = messagesRef.current;
      const liveLoadedIds = new Set(currentMessages.map((m) => m.id));
      const immediateLocal = buildLocalFindMatches(currentMessages, next, showHarnessMessages);
      const initialIndex = pickInitialFlatIndex(immediateLocal, liveLoadedIds);
      const initialMatch = resolveMatchAtIndex(immediateLocal, initialIndex);
      setFindSession({
        sessionId,
        query: next,
        anchor: initialMatch
          ? { messageId: initialMatch.messageId, occurrenceInMessage: initialMatch.occurrenceInMessage }
          : null,
        localSeed: {
          messages: currentMessages,
          showHarnessMessages,
          matches: immediateLocal,
        },
      });
      if (initialMatch) setScrollNonce((n) => n + 1);
    },
    [sessionId, showHarnessMessages],
  );

  const retryFind = useCallback(() => {
    if (!open || !query.trim()) return;
    setRetryNonce((n) => n + 1);
  }, [open, query]);

  const step = useCallback(
    (delta: 1 | -1) => {
      if (!sessionId || totalMatches <= 0) return;
      setSettledAroundKey(null);
      const nextIndex = stepFindIndex(resolvedFlatIndex, totalMatches, delta);
      const nextMatch = resolveMatchAtIndex(mergedMatches, nextIndex);
      if (!nextMatch) return;
      setFindSession((prev) =>
        prev && prev.sessionId === sessionId
          ? {
              ...prev,
              anchor: {
                messageId: nextMatch.messageId,
                occurrenceInMessage: nextMatch.occurrenceInMessage,
              },
            }
          : prev,
      );
      setScrollNonce((n) => n + 1);
    },
    [mergedMatches, resolvedFlatIndex, sessionId, totalMatches],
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
    const requestAttempt = retryNonce;

    const timer = window.setTimeout(() => {
      void api
        .findSessionMessages(requestSessionId, requestQuery, {
          includeHarness: requestIncludeHarness,
          signal: controller.signal,
        })
        .then((res) => {
          if (controller.signal.aborted) return;
          if (!res || !Array.isArray(res.matches)) {
            throw new Error('Invalid find response');
          }
          const serverMatches = res.matches;
          setServerState({
            sessionId: requestSessionId,
            query: requestQuery,
            includeHarness: requestIncludeHarness,
            attempt: requestAttempt,
            matches: serverMatches,
            failed: false,
            refused: false,
          });
          // If no local hit existed when the user typed, anchor onto the newest server hit.
          const currentMessages = messagesRef.current;
          const liveIds = new Set(currentMessages.map((m) => m.id));
          const cachedLocal = latestLocalMatchesRef.current;
          const liveLocal =
            cachedLocal &&
            cachedLocal.messages === currentMessages &&
            cachedLocal.query === requestQuery &&
            cachedLocal.showHarnessMessages === requestIncludeHarness
              ? cachedLocal.matches
              : buildLocalFindMatches(currentMessages, requestQuery, requestIncludeHarness);
          const nextMerged = mergeFindMatches(serverMatches, liveLocal, liveIds);
          setFindSession((prev) => {
            if (!prev || prev.sessionId !== requestSessionId || prev.query !== requestQuery) return prev;
            if (prev.anchor && findFlatIndexForAnchor(nextMerged, prev.anchor) !== null) return prev;
            const nextIdx = pickInitialFlatIndex(nextMerged, liveIds);
            const nextMatch = resolveMatchAtIndex(nextMerged, nextIdx);
            return {
              ...prev,
              anchor: nextMatch
                ? { messageId: nextMatch.messageId, occurrenceInMessage: nextMatch.occurrenceInMessage }
                : null,
            };
          });
        })
        .catch((err) => {
          if (controller.signal.aborted) return;
          const refused = err instanceof ApiError && (err.status === 401 || err.status === 403);
          setServerState((prev) => {
            const keepPrior =
              !refused &&
              prev !== null &&
              prev.sessionId === requestSessionId &&
              prev.query === requestQuery &&
              prev.includeHarness === requestIncludeHarness &&
              !prev.refused;
            return {
              sessionId: requestSessionId,
              query: requestQuery,
              includeHarness: requestIncludeHarness,
              attempt: requestAttempt,
              matches: keepPrior ? prev.matches : null,
              failed: true,
              refused,
            };
          });
        });
    }, FIND_SERVER_DEBOUNCE_MS);

    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [api, open, query, retryNonce, sessionId, showHarnessMessages]);

  // Bring an unloaded match into view via the existing ?around_id= endpoint.
  // Depend strictly on primitive target values (never the memoized activeMatch object) so live
  // message arrivals while the request is in flight never cancel and restart the load.
  // Cleanup invalidates any in-flight request when aroundKey changes or becomes null.
  useEffect(() => {
    if (!aroundKey || !aroundTargetId || !sessionId) return;
    if (settledAroundKey === aroundKey) return;

    const seq = ++aroundSeqRef.current;
    const targetSessionId = sessionId;
    const targetMessageId = aroundTargetId;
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
            details_hidden: res.details_hidden,
            last_detail_at: res.last_detail_at,
          });
          setScrollNonce((n) => n + 1);
        }
        setSettledAroundKey(requestKey);
      })
      .catch(() => {
        if (aroundSeqRef.current !== seq) return;
        setSettledAroundKey(requestKey);
      });

    return () => {
      aroundSeqRef.current += 1;
    };
  }, [api, aroundKey, aroundTargetId, onLoadAroundWindow, sessionId, settledAroundKey]);

  return {
    open,
    query,
    focusNonce,
    scrollNonce,
    totalMatches,
    currentMatch: activeMatch?.globalIndex ?? 0,
    activeMatch,
    matchedMessageIds,
    searching,
    searchError: searchFailed,
    loadingOlder,
    openFind,
    closeFind,
    setQuery,
    retryFind,
    step,
    clearSavedReadingPosition,
  };
}
