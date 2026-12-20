import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { useApi } from '@/context/ApiContext';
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

/** Default in-place hold after a quick-reply tap before the row moves to `你回过`. */
export const DEFAULT_REPLY_HOLD_MS = 1000;

export interface UseAsksOptions {
  /** Scope rows to one Bot's lane; omit for all Bots. */
  botHandle?: string | null;
  /** Defaults to false (inert: zero network reads, zero SSE subscriptions) until caller passes the experimental switch. */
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
  const { botHandle = null, enabled: callerEnabled = false, replyHoldMs = DEFAULT_REPLY_HOLD_MS } = options;
  const { connectWorkbenchEvents, sendSessionMessage } = useApi();

  // `null` = not yet checked, `true` = server reported enabled, `false` = off (404/403/enabled:false).
  const [serverEnabled, setServerEnabled] = useState<boolean | null>(null);
  const [loading, setLoading] = useState(false);
  const [truncated, setTruncated] = useState(false);
  const [allRows, setAllRows] = useState<EnvelopeRow[]>([]);
  const [lastDismissed, setLastDismissed] = useState<EnvelopeRow | null>(null);
  const [actionError, setActionError] = useState<AskActionError | null>(null);
  const [exitingIds, setExitingIds] = useState<Set<string>>(() => new Set());
  const [heldTiers, setHeldTiers] = useState<Map<string, AskTier>>(() => new Map());

  const mountedRef = useRef(true);
  const serverEnabledRef = useRef<boolean | null>(null);
  const allRowsRef = useRef<EnvelopeRow[]>([]);
  const lastDismissedRef = useRef<EnvelopeRow | null>(null);
  const fetchInFlightRef = useRef(false);
  const fetchPendingRef = useRef(false);
  const fetchGenerationRef = useRef(0);
  const abortRef = useRef<AbortController | null>(null);

  // Optimistic mutation bookkeeping so concurrent refreshes and dismiss/undo races stay consistent.
  const opSeqRef = useRef(0);
  const pendingDismissalsRef = useRef<Set<string>>(new Set());
  const completedDismissalsRef = useRef<Map<string, number>>(new Map());
  const pendingReopensRef = useRef<Map<string, EnvelopeRow>>(new Map());
  const completedReopensRef = useRef<Map<string, { row: EnvelopeRow; seq: number }>>(new Map());
  const inFlightDismissRef = useRef<Map<string, Promise<boolean>>>(new Map());
  const undoneDismissalsRef = useRef<Set<string>>(new Set());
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
            serverEnabledRef.current = false;
            setServerEnabled(false);
            setTruncated(false);
            allRowsRef.current = [];
            setAllRows([]);
            lastDismissedRef.current = null;
            setLastDismissed(null);
          } else {
            serverEnabledRef.current = true;
            setServerEnabled(true);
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
  }, [applyFetchedRows, callerEnabled]);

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
  }, [connectWorkbenchEvents, runFetch, sseActive]);

  const dismiss = useCallback(
    async (messageId: string, opts?: { recordUndo?: boolean }): Promise<boolean> => {
      const recordUndo = opts?.recordUndo ?? true;
      const target = allRowsRef.current.find((row) => row.message_id === messageId);
      if (!target || pendingDismissalsRef.current.has(messageId)) return false;

      clearHoldTimer(messageId);
      setActionError(null);
      undoneDismissalsRef.current.delete(messageId);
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

      const opPromise = (async (): Promise<boolean> => {
        try {
          await envelopesApi.dismiss(messageId);
          if (!undoneDismissalsRef.current.has(messageId)) {
            completedDismissalsRef.current.set(messageId, ++opSeqRef.current);
          }
          return true;
        } catch (error) {
          console.debug('[board] dismiss envelope failed', error);
          if (mountedRef.current && !undoneDismissalsRef.current.has(messageId)) {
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
          return false;
        } finally {
          pendingDismissalsRef.current.delete(messageId);
        }
      })();
      inFlightDismissRef.current.set(messageId, opPromise);
      void opPromise.finally(() => {
        if (inFlightDismissRef.current.get(messageId) === opPromise) {
          inFlightDismissRef.current.delete(messageId);
        }
      });
      return opPromise;
    },
    [clearExitTimer, clearHoldTimer],
  );

  const undo = useCallback(async (): Promise<boolean> => {
    const target = lastDismissedRef.current;
    if (!target) return false;
    const messageId = target.message_id;

    const undoSeq = ++opSeqRef.current;
    setActionError(null);
    lastDismissedRef.current = null;
    setLastDismissed(null);
    undoneDismissalsRef.current.add(messageId);
    pendingDismissalsRef.current.delete(messageId);
    completedDismissalsRef.current.delete(messageId);
    pendingReopensRef.current.set(messageId, target);
    clearExitTimer(messageId);

    setAllRows((prev) => {
      const restored = upsertRow(prev, target);
      allRowsRef.current = restored;
      return restored;
    });

    // Wait for any in-flight dismiss on the same message so reopen cannot race ahead of it.
    const inFlight = inFlightDismissRef.current.get(messageId);
    if (inFlight) {
      const dismissSucceeded = await inFlight;
      if (!dismissSucceeded) {
        pendingReopensRef.current.delete(messageId);
        // The dismiss never took effect on the server, so the optimistic restore is already true.
        return true;
      }
    }

    const supersededByDismiss = () =>
      pendingDismissalsRef.current.has(messageId)
      || (completedDismissalsRef.current.get(messageId) ?? -1) > undoSeq;

    try {
      const result = await envelopesApi.reopen(messageId);
      pendingReopensRef.current.delete(messageId);
      if (!mountedRef.current || supersededByDismiss()) return false;
      if (!result.ok) {
        // 409 author_closed: the author has since closed it — keep it gone and say nothing more.
        completedReopensRef.current.delete(messageId);
        completedDismissalsRef.current.set(messageId, ++opSeqRef.current);
        setAllRows((prev) => {
          const filtered = prev.filter((row) => row.message_id !== messageId);
          allRowsRef.current = filtered;
          return filtered;
        });
        return false;
      }
      completedReopensRef.current.set(messageId, { row: target, seq: ++opSeqRef.current });
      setAllRows((prev) => {
        const restored = upsertRow(prev, target);
        allRowsRef.current = restored;
        return restored;
      });
      return true;
    } catch (error) {
      pendingReopensRef.current.delete(messageId);
      console.debug('[board] reopen envelope failed', error);
      if (mountedRef.current && !supersededByDismiss()) {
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
      return false;
    }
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
