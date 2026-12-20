import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { useApi } from '@/context/ApiContext';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { prefersReducedMotion, readMotionMs } from '@/lib/motion';

import { envelopesApi } from './envelopesApi';
import {
  askCounts,
  askMessagePath,
  filterAsksByBot,
  groupAsks,
  tierOfAsk,
} from './groupAsks';
import type { AskActionError, AskCounts, AskGroup, AskTier, EnvelopeRow } from './types';
import { useWhiteboardEnabled } from './useWhiteboardEnabled';

/** Default in-place hold after a quick-reply tap before the row moves to `你回过`. */
export const DEFAULT_REPLY_HOLD_MS = 1000;

export interface UseAsksOptions {
  /** Scope rows to one Bot's lane; omit for all Bots. */
  botHandle?: string | null;
  /** Overrides `useWhiteboardEnabled()` (which defaults to false: zero network reads, zero SSE subscriptions). */
  enabled?: boolean;
  /** How long a tapped row stays in place showing 「你 刚刚 回过：…」 before moving to 你回过. */
  replyHoldMs?: number;
}

export interface UseAsksResult {
  /** True only when caller enabled the hook and the endpoint reported enabled. */
  enabled: boolean;
  loading: boolean;
  truncated: boolean;
  /** Visible open rows for the current scope (excludes rows exiting or dismissed). */
  rows: EnvelopeRow[];
  /** Grouped rows (including any row briefly playing its collapse exit animation). */
  groups: AskGroup[];
  /** Counts for the current scope (excludes exiting/dismissed rows). */
  counts: AskCounts;
  /** Most recently dismissed row (shown in the pinned undo footer), or null. */
  lastDismissed: EnvelopeRow | null;
  /** Latest failed action (`answer`, `dismiss`, or `undo`) for inline feedback, or null. */
  actionError: AskActionError | null;
  /** Message ids currently playing their collapse exit animation. */
  exitingIds: ReadonlySet<string>;
  /** Optimistically clear a row and POST .../dismiss; rolls back on error. */
  dismiss: (messageId: string, opts?: { recordUndo?: boolean }) => Promise<boolean>;
  /** Reverse the latest clear via POST .../reopen; 409 author_closed keeps it gone silently. */
  undo: () => Promise<boolean>;
  /** Dismiss the undo footer and any inline action error (e.g. when the popover or sheet closes). */
  clearUndo: () => void;
  /** Send the message's quick-reply label via `quick_reply_for`; holds in place ~1 s then moves to 你回过. */
  answer: (messageId: string, choice: string) => Promise<boolean>;
  /** Open a row: silently closes `expects === 'read'` rows and returns `/chat/<sid>?msg=<mid>`. */
  openRow: (row: EnvelopeRow) => string;
  /** Re-read `GET /api/inbox/envelopes`. */
  refresh: () => Promise<void>;
}

const EMPTY_COUNTS: AskCounts = {
  reply: 0,
  blocked: 0,
  today: 0,
  whenever: 0,
  read: 0,
  answered: 0,
  total: 0,
};

const EMPTY_SET: ReadonlySet<string> = new Set();

interface AsksSnapshot {
  rows: EnvelopeRow[];
  truncated: boolean;
}

// Module-level last-known asks snapshot keyed by `(ApiProvider instance, readerPrincipal)` so
// returning to the Inbox renders the summary at its final height on frame 1, then refreshes quietly.
const asksCacheByApi = new WeakMap<object, Map<string, AsksSnapshot>>();

function readAsksCache(api: object, principal: string): AsksSnapshot | null {
  return asksCacheByApi.get(api)?.get(principal) ?? null;
}

function writeAsksCache(api: object, principal: string, snapshot: AsksSnapshot | null): void {
  if (!snapshot) {
    asksCacheByApi.get(api)?.delete(principal);
    return;
  }
  let byPrincipal = asksCacheByApi.get(api);
  if (!byPrincipal) {
    byPrincipal = new Map();
    asksCacheByApi.set(api, byPrincipal);
  }
  byPrincipal.set(principal, snapshot);
}

function upsertRow(list: EnvelopeRow[], row: EnvelopeRow): EnvelopeRow[] {
  if (list.some((item) => item.message_id === row.message_id)) return list;
  return [row, ...list];
}

function exitAnimationMs(): number {
  if (prefersReducedMotion()) return 0;
  return readMotionMs('--motion-duration-base');
}

function parseAlreadyAnswered(value: unknown): { choice: string | null } | null {
  if (!value || typeof value !== 'object') return null;
  const record = value as Record<string, unknown>;
  const answer = record.answer && typeof record.answer === 'object'
    ? (record.answer as Record<string, unknown>)
    : null;
  const already = record.already_answered === true || answer?.outcome === 'already_handled';
  if (!already) return null;
  if (answer?.answer_kind === 'text') return { choice: null };
  const choice = typeof answer?.choice === 'string' && answer.choice.length > 0 ? answer.choice : null;
  return { choice };
}

export function useAsks(options: UseAsksOptions = {}): UseAsksResult {
  const whiteboardEnabled = useWhiteboardEnabled();
  const { botHandle = null, enabled: enabledOverride, replyHoldMs = DEFAULT_REPLY_HOLD_MS } = options;
  const callerEnabled = enabledOverride ?? whiteboardEnabled;
  const api = useApi();
  const { connectWorkbenchEvents, sendSessionMessage } = api;
  const principal = useInstanceAuthorization().readerPrincipal ?? '__default__';
  const cacheOwnerRef = useRef<object>(api);

  const initialCache = callerEnabled ? readAsksCache(api, principal) : null;

  // `null` = not yet checked, `true` = server reported enabled, `false` = off (404/403/enabled:false).
  const [serverEnabled, setServerEnabled] = useState<boolean | null>(() => (initialCache ? true : null));
  const [loading, setLoading] = useState<boolean>(() => callerEnabled && !initialCache);
  const [truncated, setTruncated] = useState<boolean>(() => initialCache?.truncated ?? false);
  const [allRows, setAllRows] = useState<EnvelopeRow[]>(() => initialCache?.rows ?? []);
  const [lastDismissed, setLastDismissed] = useState<EnvelopeRow | null>(null);
  const [actionError, setActionError] = useState<AskActionError | null>(null);
  const [exitingIds, setExitingIds] = useState<Set<string>>(() => new Set());
  const [heldTiers, setHeldTiers] = useState<Map<string, AskTier>>(() => new Map());

  const mountedRef = useRef(true);
  const serverEnabledRef = useRef<boolean | null>(initialCache ? true : null);
  const allRowsRef = useRef<EnvelopeRow[]>(initialCache?.rows ?? []);
  const truncatedRef = useRef<boolean>(initialCache?.truncated ?? false);
  const lastDismissedRef = useRef<EnvelopeRow | null>(null);
  const fetchInFlightRef = useRef(false);
  const fetchPendingRef = useRef(false);
  const fetchGenerationRef = useRef(0);
  const abortRef = useRef<AbortController | null>(null);

  // Optimistic mutation bookkeeping so concurrent refreshes and dismiss/reopen races stay serialized.
  const opSeqRef = useRef(0);
  const latestOpRef = useRef<Map<string, number>>(new Map());
  const pendingDismissalsRef = useRef<Set<string>>(new Set());
  const completedDismissalsRef = useRef<Map<string, number>>(new Map());
  const pendingReopensRef = useRef<Map<string, EnvelopeRow>>(new Map());
  const completedReopensRef = useRef<Map<string, { row: EnvelopeRow; seq: number }>>(new Map());
  const inFlightMutationRef = useRef<Map<string, Promise<{ serverClosed: boolean }>>>(new Map());
  const pendingAnswersRef = useRef<Map<string, { answered_at: string; chosen: string; inFlight: boolean }>>(new Map());
  const exitTimersRef = useRef<Map<string, ReturnType<typeof setTimeout>>>(new Map());
  const holdTimersRef = useRef<Map<string, ReturnType<typeof setTimeout>>>(new Map());

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      abortRef.current?.abort();
      for (const timer of exitTimersRef.current.values()) clearTimeout(timer);
      exitTimersRef.current.clear();
      for (const timer of holdTimersRef.current.values()) clearTimeout(timer);
      holdTimersRef.current.clear();
    };
  }, []);

  const clearExitTimer = useCallback((messageId: string) => {
    const timer = exitTimersRef.current.get(messageId);
    if (timer !== undefined) {
      clearTimeout(timer);
      exitTimersRef.current.delete(messageId);
    }
    setExitingIds((prev) => {
      if (!prev.has(messageId)) return prev;
      const next = new Set(prev);
      next.delete(messageId);
      return next;
    });
  }, []);

  const clearHoldTimer = useCallback((messageId: string) => {
    const timer = holdTimersRef.current.get(messageId);
    if (timer !== undefined) {
      clearTimeout(timer);
      holdTimersRef.current.delete(messageId);
    }
    setHeldTiers((prev) => {
      if (!prev.has(messageId)) return prev;
      const next = new Map(prev);
      next.delete(messageId);
      return next;
    });
  }, []);

  const applyFetchedRows = useCallback((rows: EnvelopeRow[], readSeq: number) => {
    // Prune tombstones for mutations committed before this read started: the server's answer is now authoritative.
    for (const [id, dismissedAtSeq] of completedDismissalsRef.current) {
      if (dismissedAtSeq < readSeq) {
        completedDismissalsRef.current.delete(id);
      }
    }
    for (const [id, entry] of completedReopensRef.current) {
      if (entry.seq < readSeq) {
        completedReopensRef.current.delete(id);
      }
    }

    const next: EnvelopeRow[] = [];
    const seen = new Set<string>();
    for (const row of rows) {
      if (pendingDismissalsRef.current.has(row.message_id)) continue;
      const dismissedAtSeq = completedDismissalsRef.current.get(row.message_id);
      if (dismissedAtSeq !== undefined && dismissedAtSeq > readSeq) continue;
      seen.add(row.message_id);
      const pendingAnswer = pendingAnswersRef.current.get(row.message_id);
      if (pendingAnswer) {
        if (row.answered_at) {
          pendingAnswersRef.current.delete(row.message_id);
          next.push(row.chosen ? row : { ...row, chosen: pendingAnswer.chosen });
        } else {
          // Send is still in flight or read raced ahead of indexing; keep optimistic display.
          next.push({
            ...row,
            answered_at: pendingAnswer.answered_at,
            chosen: pendingAnswer.chosen,
          });
        }
      } else {
        next.push(row);
      }
    }

    // Protect rows optimistically restored by Undo while reopen is in flight or against pre-reopen reads.
    for (const [id, restored] of pendingReopensRef.current) {
      if (!seen.has(id) && !pendingDismissalsRef.current.has(id)) {
        seen.add(id);
        next.push(restored);
      }
    }
    for (const [id, entry] of completedReopensRef.current) {
      if (entry.seq > readSeq && !seen.has(id) && !pendingDismissalsRef.current.has(id)) {
        seen.add(id);
        next.push(entry.row);
      }
    }

    allRowsRef.current = next;
    setAllRows(next);
    if (serverEnabledRef.current === true) {
      writeAsksCache(cacheOwnerRef.current, principal, { rows: next, truncated: truncatedRef.current });
    }
  }, [principal]);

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
        const readSeq = ++opSeqRef.current;
        const controller = new AbortController();
        abortRef.current = controller;
        if (serverEnabledRef.current === null && mountedRef.current) {
          setLoading(true);
        }
        try {
          const result = await envelopesApi.list(controller.signal);
          if (!mountedRef.current || fetchGenerationRef.current !== generation) continue;
          if (!result.enabled) {
            writeAsksCache(cacheOwnerRef.current, principal, null);
            serverEnabledRef.current = false;
            setServerEnabled(false);
            truncatedRef.current = false;
            setTruncated(false);
            allRowsRef.current = [];
            setAllRows([]);
            lastDismissedRef.current = null;
            setLastDismissed(null);
          } else {
            serverEnabledRef.current = true;
            setServerEnabled(true);
            truncatedRef.current = result.truncated;
            setTruncated(result.truncated);
            applyFetchedRows(result.rows, readSeq);
          }
        } catch (error) {
          if (controller.signal.aborted || !mountedRef.current) continue;
          // Preserve current rows on transient network errors; never flip a known-on feature off.
          console.debug('[board] failed to fetch envelopes', error);
        } finally {
          if (mountedRef.current && fetchGenerationRef.current === generation) {
            setLoading(false);
          }
        }
      } while (fetchPendingRef.current && mountedRef.current && callerEnabled);
    } finally {
      fetchInFlightRef.current = false;
    }
  }, [applyFetchedRows, callerEnabled, principal]);

  // Initial read when enabled; abort in-flight work if caller turns the hook off.
  useEffect(() => {
    if (!callerEnabled) {
      abortRef.current?.abort();
      fetchPendingRef.current = false;
      serverEnabledRef.current = null;
      return;
    }
    void runFetch();
  }, [callerEnabled, runFetch]);

  // Reuse WorkbenchInboxProvider's SSE signals to stay fresh with zero polling loop.
  // Subscribe ONLY while caller enabled the hook AND the server has not explicitly reported off (`false`).
  const sseActive = callerEnabled && serverEnabled !== false;
  useEffect(() => {
    if (!sseActive) return;
    const refreshIfNotDisabled = () => {
      if (serverEnabledRef.current !== false) void runFetch();
    };
    return connectWorkbenchEvents({
      onConnected: refreshIfNotDisabled,
      onInboxSessionUpdated: refreshIfNotDisabled,
      onTurnEnd: refreshIfNotDisabled,
      onSessionActivity: refreshIfNotDisabled,
      onBotsChanged: refreshIfNotDisabled,
      onAuthorizationChanged: () => {
        // Authorization changes void cached rows and may change whether the reader sees the feature.
        writeAsksCache(cacheOwnerRef.current, principal, null);
        fetchGenerationRef.current += 1;
        completedDismissalsRef.current.clear();
        pendingReopensRef.current.clear();
        completedReopensRef.current.clear();
        allRowsRef.current = [];
        setAllRows([]);
        lastDismissedRef.current = null;
        setLastDismissed(null);
        setActionError(null);
        serverEnabledRef.current = null;
        setServerEnabled(null);
        void runFetch();
      },
    });
  }, [connectWorkbenchEvents, principal, runFetch, sseActive]);

  const dismiss = useCallback(
    async (messageId: string, opts?: { recordUndo?: boolean }): Promise<boolean> => {
      const recordUndo = opts?.recordUndo ?? true;
      const target = allRowsRef.current.find((row) => row.message_id === messageId);
      if (!target || pendingDismissalsRef.current.has(messageId)) return false;

      const opId = ++opSeqRef.current;
      latestOpRef.current.set(messageId, opId);
      clearHoldTimer(messageId);
      setActionError(null);
      pendingReopensRef.current.delete(messageId);
      completedReopensRef.current.delete(messageId);
      pendingDismissalsRef.current.add(messageId);

      if (recordUndo) {
        lastDismissedRef.current = target;
        setLastDismissed(target);
      }

      const animMs = exitAnimationMs();
      if (animMs > 0) {
        setExitingIds((prev) => {
          const next = new Set(prev);
          next.add(messageId);
          return next;
        });
        const timer = setTimeout(() => {
          exitTimersRef.current.delete(messageId);
          if (!mountedRef.current) return;
          setExitingIds((prev) => {
            if (!prev.has(messageId)) return prev;
            const next = new Set(prev);
            next.delete(messageId);
            return next;
          });
          setAllRows((prev) => {
            const filtered = prev.filter((row) => row.message_id !== messageId);
            allRowsRef.current = filtered;
            return filtered;
          });
        }, animMs);
        exitTimersRef.current.set(messageId, timer);
      } else {
        const filtered = allRowsRef.current.filter((row) => row.message_id !== messageId);
        allRowsRef.current = filtered;
        setAllRows(filtered);
      }

      // Serialize behind any in-flight mutation (e.g. reopen) on the same message so wire order matches intent.
      const prior = inFlightMutationRef.current.get(messageId);
      let succeeded = false;
      const chainPromise = (async (): Promise<{ serverClosed: boolean }> => {
        const prevOutcome = prior ? await prior : null;
        if (prevOutcome?.serverClosed === true) {
          // A prior reopen failed or author-closed, so the envelope is already closed on the server.
          succeeded = true;
          if (latestOpRef.current.get(messageId) === opId) {
            completedDismissalsRef.current.set(messageId, ++opSeqRef.current);
          }
          return { serverClosed: true };
        }
        try {
          await envelopesApi.dismiss(messageId);
          succeeded = true;
          if (latestOpRef.current.get(messageId) === opId) {
            completedDismissalsRef.current.set(messageId, ++opSeqRef.current);
          }
          return { serverClosed: true };
        } catch (error) {
          console.debug('[board] dismiss envelope failed', error);
          if (mountedRef.current && latestOpRef.current.get(messageId) === opId) {
            clearExitTimer(messageId);
            setAllRows((prev) => {
              const restored = upsertRow(prev, target);
              allRowsRef.current = restored;
              return restored;
            });
            if (lastDismissedRef.current?.message_id === messageId) {
              lastDismissedRef.current = null;
              setLastDismissed(null);
            }
            if (recordUndo) {
              setActionError({ messageId, action: 'dismiss' });
            }
          }
          return { serverClosed: false };
        } finally {
          if (latestOpRef.current.get(messageId) === opId) {
            pendingDismissalsRef.current.delete(messageId);
          }
        }
      })();
      inFlightMutationRef.current.set(messageId, chainPromise);
      void chainPromise.finally(() => {
        if (inFlightMutationRef.current.get(messageId) === chainPromise) {
          inFlightMutationRef.current.delete(messageId);
        }
      });
      await chainPromise;
      return succeeded;
    },
    [clearExitTimer, clearHoldTimer],
  );

  const undo = useCallback(async (): Promise<boolean> => {
    const target = lastDismissedRef.current;
    if (!target) return false;
    const messageId = target.message_id;

    const opId = ++opSeqRef.current;
    latestOpRef.current.set(messageId, opId);
    setActionError(null);
    lastDismissedRef.current = null;
    setLastDismissed(null);
    pendingDismissalsRef.current.delete(messageId);
    completedDismissalsRef.current.delete(messageId);
    pendingReopensRef.current.set(messageId, target);
    clearExitTimer(messageId);

    setAllRows((prev) => {
      const restored = upsertRow(prev, target);
      allRowsRef.current = restored;
      return restored;
    });

    // Serialize behind any in-flight mutation (e.g. dismiss) on the same message.
    const prior = inFlightMutationRef.current.get(messageId);
    let succeeded = false;
    const chainPromise = (async (): Promise<{ serverClosed: boolean }> => {
      const prevOutcome = prior ? await prior : null;
      if (prevOutcome?.serverClosed === false) {
        // The prior dismiss never took effect on the server, so the optimistic restore is already true.
        if (latestOpRef.current.get(messageId) === opId) {
          pendingReopensRef.current.delete(messageId);
        }
        succeeded = true;
        return { serverClosed: false };
      }

      try {
        const result = await envelopesApi.reopen(messageId);
        if (latestOpRef.current.get(messageId) === opId) {
          pendingReopensRef.current.delete(messageId);
        }
        if (!result.ok) {
          // 409 author_closed: the author has since closed it — keep it gone and say nothing more.
          if (mountedRef.current && latestOpRef.current.get(messageId) === opId) {
            completedReopensRef.current.delete(messageId);
            completedDismissalsRef.current.set(messageId, ++opSeqRef.current);
            setAllRows((prev) => {
              const filtered = prev.filter((row) => row.message_id !== messageId);
              allRowsRef.current = filtered;
              return filtered;
            });
          }
          return { serverClosed: true };
        }
        succeeded = true;
        if (mountedRef.current && latestOpRef.current.get(messageId) === opId) {
          completedReopensRef.current.set(messageId, { row: target, seq: ++opSeqRef.current });
          setAllRows((prev) => {
            const restored = upsertRow(prev, target);
            allRowsRef.current = restored;
            return restored;
          });
        }
        return { serverClosed: false };
      } catch (error) {
        if (latestOpRef.current.get(messageId) === opId) {
          pendingReopensRef.current.delete(messageId);
        }
        console.debug('[board] reopen envelope failed', error);
        if (mountedRef.current && latestOpRef.current.get(messageId) === opId) {
          // Roll back the optimistic restore and keep the undo line available if nothing replaced it.
          completedReopensRef.current.delete(messageId);
          completedDismissalsRef.current.set(messageId, ++opSeqRef.current);
          setAllRows((prev) => {
            const filtered = prev.filter((row) => row.message_id !== messageId);
            allRowsRef.current = filtered;
            return filtered;
          });
          if (lastDismissedRef.current === null) {
            lastDismissedRef.current = target;
            setLastDismissed(target);
          }
          setActionError({ messageId, action: 'undo' });
        }
        return { serverClosed: true };
      }
    })();
    inFlightMutationRef.current.set(messageId, chainPromise);
    void chainPromise.finally(() => {
      if (inFlightMutationRef.current.get(messageId) === chainPromise) {
        inFlightMutationRef.current.delete(messageId);
      }
    });
    await chainPromise;
    return succeeded;
  }, [clearExitTimer]);

  const clearUndo = useCallback(() => {
    lastDismissedRef.current = null;
    setLastDismissed(null);
    setActionError(null);
  }, []);

  const answer = useCallback(
    async (messageId: string, choice: string): Promise<boolean> => {
      const target = allRowsRef.current.find((row) => row.message_id === messageId);
      if (!target || target.answered_at || pendingAnswersRef.current.get(messageId)?.inFlight) {
        return false;
      }

      setActionError(null);
      const originalTier = tierOfAsk(target);
      const answeredAt = new Date().toISOString();
      pendingAnswersRef.current.set(messageId, { answered_at: answeredAt, chosen: choice, inFlight: true });

      setAllRows((prev) => {
        const updated = prev.map((row) =>
          row.message_id === messageId
            ? { ...row, answered_at: answeredAt, chosen: choice }
            : row,
        );
        allRowsRef.current = updated;
        return updated;
      });

      if (originalTier !== 'answered' && replyHoldMs > 0) {
        setHeldTiers((prev) => {
          const next = new Map(prev);
          next.set(messageId, originalTier);
          return next;
        });
        const existingTimer = holdTimersRef.current.get(messageId);
        if (existingTimer !== undefined) clearTimeout(existingTimer);
        const timer = setTimeout(() => {
          holdTimersRef.current.delete(messageId);
          if (!mountedRef.current) return;
          setHeldTiers((prev) => {
            if (!prev.has(messageId)) return prev;
            const next = new Map(prev);
            next.delete(messageId);
            return next;
          });
        }, replyHoldMs);
        holdTimersRef.current.set(messageId, timer);
      }

      const reconcileAlreadyAnswered = (acceptedChoice: string | null) => {
        pendingAnswersRef.current.delete(messageId);
        if (!mountedRef.current) return;
        clearHoldTimer(messageId);
        setAllRows((prev) => {
          const reconciled = prev.map((row) =>
            row.message_id === messageId
              ? { ...row, answered_at: row.answered_at ?? answeredAt, chosen: acceptedChoice }
              : row,
          );
          allRowsRef.current = reconciled;
          return reconciled;
        });
        // Refresh so the row adopts the server's exact `answered_at` and latest state.
        void runFetch();
      };

      try {
        const response = await sendSessionMessage(target.session_id, {
          text: choice,
          metadata: { quick_reply_for: target.message_id, input_surface: 'board' },
        });
        const already = parseAlreadyAnswered(response);
        if (already) {
          reconcileAlreadyAnswered(already.choice);
          return false;
        }
        const entry = pendingAnswersRef.current.get(messageId);
        if (entry) entry.inFlight = false;
        return true;
      } catch (error) {
        const errPayload =
          error && typeof error === 'object'
            ? ((error as { body?: unknown; payload?: unknown }).body ??
              (error as { payload?: unknown }).payload)
            : null;
        const already = parseAlreadyAnswered(errPayload);
        if (already) {
          reconcileAlreadyAnswered(already.choice);
          return false;
        }
        console.debug('[board] quick reply send failed', error);
        pendingAnswersRef.current.delete(messageId);
        if (mountedRef.current) {
          clearHoldTimer(messageId);
          setAllRows((prev) => {
            const rolledBack = prev.map((row) =>
              row.message_id === messageId
                ? { ...row, answered_at: target.answered_at, chosen: target.chosen }
                : row,
            );
            allRowsRef.current = rolledBack;
            return rolledBack;
          });
          setActionError({ messageId, action: 'answer' });
        }
        return false;
      }
    },
    [clearHoldTimer, replyHoldMs, runFetch, sendSessionMessage],
  );

  const openRow = useCallback(
    (row: EnvelopeRow): string => {
      if (row.expects === 'read' && !row.answered_at) {
        void dismiss(row.message_id, { recordUndo: false });
      }
      return askMessagePath(row);
    },
    [dismiss],
  );

  const isEnabled = callerEnabled && serverEnabled === true;

  useEffect(() => {
    if (isEnabled) {
      writeAsksCache(cacheOwnerRef.current, principal, { rows: allRows, truncated });
    }
  }, [allRows, isEnabled, principal, truncated]);

  const scopedAllRows = useMemo(
    () => (isEnabled ? filterAsksByBot(allRows, botHandle) : []),
    [allRows, botHandle, isEnabled],
  );

  const visibleRows = useMemo(
    () => (exitingIds.size === 0 ? scopedAllRows : scopedAllRows.filter((row) => !exitingIds.has(row.message_id))),
    [exitingIds, scopedAllRows],
  );

  const groups = useMemo(
    () => (isEnabled ? groupAsks(scopedAllRows, undefined, heldTiers.size > 0 ? heldTiers : undefined) : []),
    [heldTiers, isEnabled, scopedAllRows],
  );

  const counts = useMemo(
    () => (isEnabled ? askCounts(visibleRows) : EMPTY_COUNTS),
    [isEnabled, visibleRows],
  );

  const scopedLastDismissed = useMemo(() => {
    if (!isEnabled || !lastDismissed) return null;
    if (!botHandle) return lastDismissed;
    return (lastDismissed.lane_bot_handle ?? lastDismissed.bot_handle) === botHandle ? lastDismissed : null;
  }, [botHandle, isEnabled, lastDismissed]);

  return {
    enabled: isEnabled,
    loading: callerEnabled ? loading : false,
    truncated: isEnabled ? truncated : false,
    rows: visibleRows,
    groups,
    counts,
    lastDismissed: scopedLastDismissed,
    actionError: isEnabled ? actionError : null,
    exitingIds: isEnabled ? exitingIds : EMPTY_SET,
    dismiss,
    undo,
    clearUndo,
    answer,
    openRow,
    refresh: runFetch,
  };
}

/**
 * Derive a single-Bot view from a shared all-Bots `UseAsksResult` without issuing a second
 * `/api/inbox/envelopes` request. Preserves held tiers and keeps mutations synchronized between
 * the summary strip and an open `AsksListPopover`.
 */
export function scopeAsksResult(
  asks: UseAsksResult,
  botHandle: string | null | undefined,
): UseAsksResult {
  if (!botHandle) return asks;
  const rows = filterAsksByBot(asks.rows, botHandle);
  const groups: AskGroup[] = [];
  for (const group of asks.groups) {
    const filtered = filterAsksByBot(group.rows, botHandle);
    if (filtered.length > 0) groups.push({ tier: group.tier, rows: filtered });
  }
  const counts = asks.enabled ? askCounts(rows) : EMPTY_COUNTS;
  const lastDismissed =
    asks.lastDismissed && (asks.lastDismissed.lane_bot_handle ?? asks.lastDismissed.bot_handle) === botHandle
      ? asks.lastDismissed
      : null;

  return {
    ...asks,
    rows,
    groups,
    counts,
    lastDismissed,
  };
}
