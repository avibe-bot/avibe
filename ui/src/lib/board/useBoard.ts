import { useCallback, useEffect, useRef, useState } from 'react';

import { useApi } from '@/context/ApiContext';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { getLocalSnapshotEpoch } from '@/lib/localSnapshots';

import { boardFeedApi, type BoardBot, type BoardSession } from './boardFeed';
import { subscribeLocalEnvelopeMutation } from './envelopesApi';
import { createBoardSummaryCache } from './summaryCache';
import { useWhiteboardEnabled } from './useWhiteboardEnabled';

export interface UseBoardOptions {
  /** Overrides `useWhiteboardEnabled()`. When false, stays completely inert (no fetch, no SSE). */
  enabled?: boolean;
}

export interface UseBoardResult {
  /** True only when enabled and the server confirmed `GET /api/board` is active. */
  enabled: boolean;
  loading: boolean;
  bots: BoardBot[];
  sessions: BoardSession[];
  /** Re-read `GET /api/board`. */
  refresh: () => Promise<void>;
}

const EMPTY_BOTS: BoardBot[] = [];
const EMPTY_SESSIONS: BoardSession[] = [];

interface BoardSnapshot {
  bots: BoardBot[];
  sessions: BoardSession[];
}

const boardCache = createBoardSummaryCache<BoardSnapshot>();

export function useBoard(options: UseBoardOptions = {}): UseBoardResult {
  const whiteboardEnabled = useWhiteboardEnabled();
  const callerEnabled = options.enabled ?? whiteboardEnabled;
  const api = useApi();
  const { connectWorkbenchEvents } = api;
  const principal = useInstanceAuthorization().readerPrincipal ?? '__default__';
  const cacheOwnerRef = useRef<object>(api);

  const initialCache = callerEnabled ? boardCache.read(api, principal) : null;

  // `null` = not yet checked, `true` = active, `false` = server reported off (404/403/enabled:false).
  const [serverEnabled, setServerEnabled] = useState<boolean | null>(() => (initialCache ? true : null));
  const [loading, setLoading] = useState<boolean>(() => callerEnabled && !initialCache);
  const [bots, setBots] = useState<BoardBot[]>(() => initialCache?.bots ?? EMPTY_BOTS);
  const [sessions, setSessions] = useState<BoardSession[]>(() => initialCache?.sessions ?? EMPTY_SESSIONS);

  const mountedRef = useRef(true);
  const serverEnabledRef = useRef<boolean | null>(initialCache ? true : null);
  const fetchInFlightRef = useRef(false);
  const fetchPendingRef = useRef(false);
  const fetchGenerationRef = useRef(0);
  const abortRef = useRef<AbortController | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      abortRef.current?.abort();
    };
  }, []);

  const runFetch = useCallback(async () => {
    if (!callerEnabled) return;
    if (fetchInFlightRef.current) {
      fetchPendingRef.current = true;
      return;
    }
    fetchInFlightRef.current = true;
    try {
      do {
        fetchPendingRef.current = false;
        const generation = ++fetchGenerationRef.current;
        const readEpoch = getLocalSnapshotEpoch();
        const controller = new AbortController();
        abortRef.current = controller;
        if (serverEnabledRef.current === null && mountedRef.current) {
          setLoading(true);
        }
        try {
          const result = await boardFeedApi.get(controller.signal);
          if (!mountedRef.current || fetchGenerationRef.current !== generation) continue;
          if (readEpoch !== getLocalSnapshotEpoch()) continue;
          if (!result.enabled) {
            boardCache.write(cacheOwnerRef.current, principal, null);
            serverEnabledRef.current = false;
            setServerEnabled(false);
            setBots(EMPTY_BOTS);
            setSessions(EMPTY_SESSIONS);
          } else {
            boardCache.write(
              cacheOwnerRef.current,
              principal,
              { bots: result.bots, sessions: result.sessions },
              readEpoch,
            );
            serverEnabledRef.current = true;
            setServerEnabled(true);
            setBots(result.bots);
            setSessions(result.sessions);
          }
        } catch (error) {
          if (controller.signal.aborted || !mountedRef.current) continue;
          // Preserve current snapshot on transient errors; never flip a known-on feature off.
          console.debug('[board] failed to fetch board feed', error);
        } finally {
          if (mountedRef.current && fetchGenerationRef.current === generation) {
            setLoading(false);
          }
        }
      } while (fetchPendingRef.current && mountedRef.current && callerEnabled);
    } finally {
      fetchInFlightRef.current = false;
    }
  }, [callerEnabled, principal]);

  useEffect(() => {
    if (!callerEnabled) {
      abortRef.current?.abort();
      fetchPendingRef.current = false;
      serverEnabledRef.current = null;
      return;
    }
    void runFetch();
  }, [callerEnabled, runFetch]);

  // Refresh on SSE lifecycle and status signals (including turn.start / session.status so
  // working dots update as soon as a Session starts running) with zero polling loop.
  // Subscribe only while enabled and the server has not explicitly reported off (`false`).
  const sseActive = callerEnabled && serverEnabled !== false;
  useEffect(() => {
    if (!sseActive) return;
    const refreshIfNotDisabled = () => {
      if (serverEnabledRef.current !== false) void runFetch();
    };
    const unsubscribeEvents = connectWorkbenchEvents({
      onConnected: refreshIfNotDisabled,
      onInboxSessionUpdated: refreshIfNotDisabled,
      onTurnStart: refreshIfNotDisabled,
      onTurnEnd: refreshIfNotDisabled,
      onSessionStatus: refreshIfNotDisabled,
      onSessionActivity: refreshIfNotDisabled,
      onRunsUpdated: refreshIfNotDisabled,
      onDefinitionsUpdated: refreshIfNotDisabled,
      onQueueUpdated: refreshIfNotDisabled,
      onBotsChanged: refreshIfNotDisabled,
      onAuthorizationChanged: () => {
        boardCache.write(cacheOwnerRef.current, principal, null);
        fetchGenerationRef.current += 1;
        setBots(EMPTY_BOTS);
        setSessions(EMPTY_SESSIONS);
        serverEnabledRef.current = null;
        setServerEnabled(null);
        void runFetch();
      },
    });
    const unsubscribeLocalEnvelope = subscribeLocalEnvelopeMutation(refreshIfNotDisabled);
    return () => {
      unsubscribeEvents();
      unsubscribeLocalEnvelope();
    };
  }, [connectWorkbenchEvents, principal, runFetch, sseActive]);

  const isEnabled = callerEnabled && serverEnabled === true;

  return {
    enabled: isEnabled,
    loading: callerEnabled ? loading : false,
    bots: isEnabled ? bots : EMPTY_BOTS,
    sessions: isEnabled ? sessions : EMPTY_SESSIONS,
    refresh: runFetch,
  };
}
