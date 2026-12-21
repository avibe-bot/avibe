import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { useApi } from '@/context/ApiContext';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { getLocalSnapshotEpoch } from '@/lib/localSnapshots';
import { prefersReducedMotion, readMotionMs } from '@/lib/motion';
import { useRouteSurfaceActive } from '@/lib/routeSurfaceActivity';
import { useLatestRef } from '@/lib/useLatestRef';

import { envelopesApi, notifyLocalEnvelopeMutation } from './envelopesApi';
import {
  askCounts,
  askMessagePath,
  filterAsksByBot,
  groupAsks,
  tierOfAsk,
} from './groupAsks';
import {
  createReadThrottle,
  isDocumentHidden,
  streamConnectHandlers,
  type ReadPriority,
  type ReadThrottle,
} from './readThrottle';
import { createBoardSummaryCache } from './summaryCache';
import type { AskActionError, AskCounts, AskGroup, AskTier, EnvelopeRow } from './types';
import { useWhiteboardEnabled } from './useWhiteboardEnabled';

/** Default in-place hold after a quick-reply tap before the row moves to `你回过`. */
export const DEFAULT_REPLY_HOLD_MS = 1000;

export interface UseAsksOptions {
  /** Scope rows to one Bot's lane, `null` for 其他会话 (no Bot's lane), or omit (`undefined`) for all asks. */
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
  truncated: false,
};

const EMPTY_SET: ReadonlySet<string> = new Set();
const EMPTY_MAP: ReadonlyMap<string, AskTier> = new Map();
const EMPTY_ROWS: EnvelopeRow[] = [];

interface AsksSnapshot {
  rows: EnvelopeRow[];
  truncated: boolean;
}

interface AsksStoreState {
  serverEnabled: boolean | null;
  loading: boolean;
  truncated: boolean;
  allRows: EnvelopeRow[];
  lastDismissed: EnvelopeRow | null;
  actionError: AskActionError | null;
  exitingIds: ReadonlySet<string>;
  heldTiers: ReadonlyMap<string, AskTier>;
}

interface AsksConsumer {
  active: boolean;
  api: object;
  onUpdate: (state: AsksStoreState) => void;
}

type ApiShape = ReturnType<typeof useApi>;
type ConnectWorkbenchEventsFn = ApiShape['connectWorkbenchEvents'];
type SendSessionMessageFn = ApiShape['sendSessionMessage'];

const asksCache = createBoardSummaryCache<AsksSnapshot>();
const asksStores = new WeakMap<ConnectWorkbenchEventsFn, Map<string, AsksStore>>();

function peekAsksStore(
  connectWorkbenchEvents: ConnectWorkbenchEventsFn,
  principal: string,
): AsksStore | null {
  return asksStores.get(connectWorkbenchEvents)?.get(principal) ?? null;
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
  const answer =
    record.answer && typeof record.answer === 'object'
      ? (record.answer as Record<string, unknown>)
      : null;
  const already = record.already_answered === true || answer?.outcome === 'already_handled';
  if (!already) return null;
  if (answer?.answer_kind === 'text') return { choice: null };
  const choice =
    typeof answer?.choice === 'string' && answer.choice.length > 0 ? answer.choice : null;
  return { choice };
}

class AsksStore {
  private readonly connectWorkbenchEvents: ConnectWorkbenchEventsFn;
  private readonly principal: string;
  private readonly consumers = new Set<AsksConsumer>();
  private readonly throttle: ReadThrottle;
  private cacheOwner: object;
  private state: AsksStoreState;
  private snapshotEpoch: number = getLocalSnapshotEpoch();
  private fetchGeneration = 0;
  private abortController: AbortController | null = null;
  private unsubscribeEvents: (() => void) | null = null;
  private visibilityListener: (() => void) | null = null;
  private started = false;
  private disposed = false;

  // Optimistic mutation bookkeeping so concurrent refreshes and dismiss/reopen races stay serialized.
  private opSeq = 0;
  private readonly latestOp = new Map<string, number>();
  private readonly pendingDismissals = new Set<string>();
  private readonly completedDismissals = new Map<string, number>();
  private readonly pendingReopens = new Map<string, EnvelopeRow>();
  private readonly completedReopens = new Map<string, { row: EnvelopeRow; seq: number }>();
  private readonly inFlightMutation = new Map<string, Promise<{ serverClosed: boolean }>>();
  private readonly pendingAnswers = new Map<
    string,
    { answered_at: string; chosen: string; inFlight: boolean }
  >();
  private readonly exitTimers = new Map<string, ReturnType<typeof setTimeout>>();
  private readonly holdTimers = new Map<string, ReturnType<typeof setTimeout>>();

  constructor(
    connectWorkbenchEvents: ConnectWorkbenchEventsFn,
    principal: string,
    api: object,
    initialCache: AsksSnapshot | null,
  ) {
    this.connectWorkbenchEvents = connectWorkbenchEvents;
    this.principal = principal;
    this.cacheOwner = api;
    this.state = {
      serverEnabled: initialCache ? true : null,
      loading: !initialCache,
      truncated: initialCache?.truncated ?? false,
      allRows: initialCache?.rows ?? EMPTY_ROWS,
      lastDismissed: null,
      actionError: null,
      exitingIds: EMPTY_SET,
      heldTiers: EMPTY_MAP,
    };
    this.throttle = createReadThrottle({
      run: () => this.performFetch(),
      isActive: () => this.isActive(),
    });
  }

  getState(): AsksStoreState {
    return this.state;
  }

  attach(consumer: AsksConsumer): void {
    this.consumers.add(consumer);
    this.cacheOwner = consumer.api;
    if (!this.started) {
      this.started = true;
      this.subscribeVisibility();
      this.subscribeEvents();
      this.throttle.request('normal');
    } else {
      this.syncActive();
    }
  }

  detach(consumer: AsksConsumer): void {
    this.consumers.delete(consumer);
    if (this.consumers.size === 0) {
      this.dispose();
      const byPrincipal = asksStores.get(this.connectWorkbenchEvents);
      if (byPrincipal?.get(this.principal) === this) {
        byPrincipal.delete(this.principal);
      }
      return;
    }
    const nextConsumer = this.consumers.values().next().value;
    if (nextConsumer) this.cacheOwner = nextConsumer.api;
    this.syncActive();
  }

  syncActive(): void {
    if (this.state.serverEnabled === false) return;
    this.throttle.syncActive();
  }

  refresh(): Promise<void> {
    return this.throttle.runNow();
  }

  private isActive(): boolean {
    if (this.disposed || isDocumentHidden()) return false;
    for (const consumer of this.consumers) {
      if (consumer.active) return true;
    }
    return false;
  }

  private setState(partial: Partial<AsksStoreState>, writeCache = false): void {
    this.state = { ...this.state, ...partial };
    if (writeCache && this.state.serverEnabled === true) {
      asksCache.write(
        this.cacheOwner,
        this.principal,
        { rows: this.state.allRows, truncated: this.state.truncated },
        this.snapshotEpoch,
      );
    }
    for (const consumer of [...this.consumers]) {
      consumer.onUpdate(this.state);
    }
  }

  private subscribeVisibility(): void {
    if (typeof document === 'undefined' || this.visibilityListener) return;
    const handler = () => {
      this.syncActive();
    };
    this.visibilityListener = handler;
    document.addEventListener('visibilitychange', handler);
  }

  private unsubscribeVisibility(): void {
    if (typeof document !== 'undefined' && this.visibilityListener) {
      document.removeEventListener('visibilitychange', this.visibilityListener);
      this.visibilityListener = null;
    }
  }

  private subscribeEvents(): void {
    if (this.unsubscribeEvents || this.state.serverEnabled === false) return;
    const requestIfNotDisabled = (priority: ReadPriority) => {
      if (this.state.serverEnabled !== false) {
        this.throttle.request(priority);
      }
    };
    const requestNormal = () => requestIfNotDisabled('normal');

    this.unsubscribeEvents = this.connectWorkbenchEvents({
      ...streamConnectHandlers(this.throttle, () => this.state.serverEnabled !== false),
      onInboxSessionUpdated: requestNormal,
      onTurnEnd: requestNormal,
      onSessionActivity: requestNormal,
      onBotsChanged: requestNormal,
      onAuthorizationChanged: () => {
        // Authorization changes void cached rows and may change whether the reader sees the feature.
        asksCache.write(this.cacheOwner, this.principal, null);
        this.fetchGeneration += 1;
        this.abortController?.abort();
        this.completedDismissals.clear();
        this.pendingReopens.clear();
        this.completedReopens.clear();
        this.setState({
          serverEnabled: null,
          allRows: EMPTY_ROWS,
          lastDismissed: null,
          actionError: null,
        });
        this.throttle.request('bypass');
      },
    });
  }

  private disconnectEvents(): void {
    this.unsubscribeEvents?.();
    this.unsubscribeEvents = null;
  }

  private clearExitTimer(messageId: string): void {
    const timer = this.exitTimers.get(messageId);
    if (timer !== undefined) {
      clearTimeout(timer);
      this.exitTimers.delete(messageId);
    }
    if (this.state.exitingIds.has(messageId)) {
      const next = new Set(this.state.exitingIds);
      next.delete(messageId);
      this.setState({ exitingIds: next });
    }
  }

  private clearHoldTimer(messageId: string): void {
    const timer = this.holdTimers.get(messageId);
    if (timer !== undefined) {
      clearTimeout(timer);
      this.holdTimers.delete(messageId);
    }
    if (this.state.heldTiers.has(messageId)) {
      const next = new Map(this.state.heldTiers);
      next.delete(messageId);
      this.setState({ heldTiers: next });
    }
  }

  private mergeFetchedRows(rows: EnvelopeRow[], readSeq: number): EnvelopeRow[] {
    // Prune tombstones for mutations committed before this read started: the server's answer is now authoritative.
    for (const [id, dismissedAtSeq] of this.completedDismissals) {
      if (dismissedAtSeq < readSeq) {
        this.completedDismissals.delete(id);
      }
    }
    for (const [id, entry] of this.completedReopens) {
      if (entry.seq < readSeq) {
        this.completedReopens.delete(id);
      }
    }

    const next: EnvelopeRow[] = [];
    const seen = new Set<string>();
    for (const row of rows) {
      if (this.pendingDismissals.has(row.message_id)) continue;
      const dismissedAtSeq = this.completedDismissals.get(row.message_id);
      if (dismissedAtSeq !== undefined && dismissedAtSeq > readSeq) continue;
      seen.add(row.message_id);
      const pendingAnswer = this.pendingAnswers.get(row.message_id);
      if (pendingAnswer) {
        if (row.answered_at) {
          this.pendingAnswers.delete(row.message_id);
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
    for (const [id, restored] of this.pendingReopens) {
      if (!seen.has(id) && !this.pendingDismissals.has(id)) {
        seen.add(id);
        next.push(restored);
      }
    }
    for (const [id, entry] of this.completedReopens) {
      if (entry.seq > readSeq && !seen.has(id) && !this.pendingDismissals.has(id)) {
        seen.add(id);
        next.push(entry.row);
      }
    }

    return next;
  }

  private async performFetch(): Promise<boolean> {
    if (this.disposed) return true;
    const generation = ++this.fetchGeneration;
    const readEpoch = getLocalSnapshotEpoch();
    const readSeq = ++this.opSeq;
    const controller = new AbortController();
    this.abortController = controller;
    if (this.state.serverEnabled === null && !this.state.loading) {
      this.setState({ loading: true });
    }
    try {
      const result = await envelopesApi.list(controller.signal);
      if (this.disposed || this.fetchGeneration !== generation) return true;
      if (readEpoch !== getLocalSnapshotEpoch()) return true;
      if (!result.enabled) {
        asksCache.write(this.cacheOwner, this.principal, null);
        this.disconnectEvents();
        this.throttle.resetPending();
        this.setState({
          serverEnabled: false,
          loading: false,
          truncated: false,
          allRows: EMPTY_ROWS,
          lastDismissed: null,
        });
      } else {
        this.snapshotEpoch = readEpoch;
        const merged = this.mergeFetchedRows(result.rows, readSeq);
        this.setState(
          {
            serverEnabled: true,
            loading: false,
            truncated: result.truncated,
            allRows: merged,
          },
          true,
        );
      }
      return true;
    } catch (error) {
      if (controller.signal.aborted || this.disposed) return true;
      // Preserve current rows on transient network errors; never flip a known-on feature off.
      console.debug('[board] failed to fetch envelopes', error);
      if (this.fetchGeneration === generation && this.state.loading) {
        this.setState({ loading: false });
      }
      return false;
    } finally {
      if (this.abortController === controller) {
        this.abortController = null;
      }
    }
  }

  async dismiss(messageId: string, opts?: { recordUndo?: boolean }): Promise<boolean> {
    const recordUndo = opts?.recordUndo ?? true;
    const target = this.state.allRows.find((row) => row.message_id === messageId);
    if (!target || this.pendingDismissals.has(messageId)) return false;

    const opId = ++this.opSeq;
    this.latestOp.set(messageId, opId);
    this.clearHoldTimer(messageId);
    this.pendingReopens.delete(messageId);
    this.completedReopens.delete(messageId);
    this.pendingDismissals.add(messageId);

    const animMs = exitAnimationMs();
    if (animMs > 0) {
      const nextExiting = new Set(this.state.exitingIds);
      nextExiting.add(messageId);
      this.setState({
        actionError: null,
        exitingIds: nextExiting,
        ...(recordUndo ? { lastDismissed: target } : {}),
      });
      const timer = setTimeout(() => {
        this.exitTimers.delete(messageId);
        if (this.disposed) return;
        const exitingAfter = new Set(this.state.exitingIds);
        exitingAfter.delete(messageId);
        this.setState(
          {
            exitingIds: exitingAfter,
            allRows: this.state.allRows.filter((row) => row.message_id !== messageId),
          },
          true,
        );
      }, animMs);
      this.exitTimers.set(messageId, timer);
    } else {
      this.setState(
        {
          actionError: null,
          allRows: this.state.allRows.filter((row) => row.message_id !== messageId),
          ...(recordUndo ? { lastDismissed: target } : {}),
        },
        true,
      );
    }

    // Serialize behind any in-flight mutation (e.g. reopen) on the same message so wire order matches intent.
    const prior = this.inFlightMutation.get(messageId);
    let succeeded = false;
    const chainPromise = (async (): Promise<{ serverClosed: boolean }> => {
      const prevOutcome = prior ? await prior : null;
      if (prevOutcome?.serverClosed === true) {
        // A prior reopen failed or author-closed, so the envelope is already closed on the server.
        succeeded = true;
        if (this.latestOp.get(messageId) === opId) {
          this.completedDismissals.set(messageId, ++this.opSeq);
        }
        return { serverClosed: true };
      }
      try {
        await envelopesApi.dismiss(messageId);
        succeeded = true;
        if (this.latestOp.get(messageId) === opId) {
          this.completedDismissals.set(messageId, ++this.opSeq);
        }
        return { serverClosed: true };
      } catch (error) {
        console.debug('[board] dismiss envelope failed', error);
        if (!this.disposed && this.latestOp.get(messageId) === opId) {
          this.clearExitTimer(messageId);
          this.setState(
            {
              allRows: upsertRow(this.state.allRows, target),
              ...(this.state.lastDismissed?.message_id === messageId ? { lastDismissed: null } : {}),
              ...(recordUndo ? { actionError: { messageId, action: 'dismiss' } } : {}),
            },
            true,
          );
        }
        return { serverClosed: false };
      } finally {
        if (this.latestOp.get(messageId) === opId) {
          this.pendingDismissals.delete(messageId);
        }
      }
    })();
    this.inFlightMutation.set(messageId, chainPromise);
    void chainPromise.finally(() => {
      if (this.inFlightMutation.get(messageId) === chainPromise) {
        this.inFlightMutation.delete(messageId);
      }
    });
    await chainPromise;
    return succeeded;
  }

  async undo(): Promise<boolean> {
    const target = this.state.lastDismissed;
    if (!target) return false;
    const messageId = target.message_id;

    const opId = ++this.opSeq;
    this.latestOp.set(messageId, opId);
    this.pendingDismissals.delete(messageId);
    this.completedDismissals.delete(messageId);
    this.pendingReopens.set(messageId, target);
    this.clearExitTimer(messageId);

    this.setState(
      {
        actionError: null,
        lastDismissed: null,
        allRows: upsertRow(this.state.allRows, target),
      },
      true,
    );

    // Serialize behind any in-flight mutation (e.g. dismiss) on the same message.
    const prior = this.inFlightMutation.get(messageId);
    let succeeded = false;
    const chainPromise = (async (): Promise<{ serverClosed: boolean }> => {
      const prevOutcome = prior ? await prior : null;
      if (prevOutcome?.serverClosed === false) {
        // The prior dismiss never took effect on the server, so the optimistic restore is already true.
        if (this.latestOp.get(messageId) === opId) {
          this.pendingReopens.delete(messageId);
        }
        succeeded = true;
        return { serverClosed: false };
      }

      try {
        const result = await envelopesApi.reopen(messageId);
        if (this.latestOp.get(messageId) === opId) {
          this.pendingReopens.delete(messageId);
        }
        if (!result.ok) {
          // 409 author_closed: the author has since closed it — keep it gone and say nothing more.
          if (!this.disposed && this.latestOp.get(messageId) === opId) {
            this.completedReopens.delete(messageId);
            this.completedDismissals.set(messageId, ++this.opSeq);
            this.setState(
              { allRows: this.state.allRows.filter((row) => row.message_id !== messageId) },
              true,
            );
          }
          return { serverClosed: true };
        }
        succeeded = true;
        if (!this.disposed && this.latestOp.get(messageId) === opId) {
          this.completedReopens.set(messageId, { row: target, seq: ++this.opSeq });
          this.setState({ allRows: upsertRow(this.state.allRows, target) }, true);
        }
        return { serverClosed: false };
      } catch (error) {
        if (this.latestOp.get(messageId) === opId) {
          this.pendingReopens.delete(messageId);
        }
        console.debug('[board] reopen envelope failed', error);
        if (!this.disposed && this.latestOp.get(messageId) === opId) {
          // Roll back the optimistic restore and keep the undo line available if nothing replaced it.
          this.completedReopens.delete(messageId);
          this.completedDismissals.set(messageId, ++this.opSeq);
          this.setState(
            {
              allRows: this.state.allRows.filter((row) => row.message_id !== messageId),
              ...(this.state.lastDismissed === null ? { lastDismissed: target } : {}),
              actionError: { messageId, action: 'undo' },
            },
            true,
          );
        }
        return { serverClosed: true };
      }
    })();
    this.inFlightMutation.set(messageId, chainPromise);
    void chainPromise.finally(() => {
      if (this.inFlightMutation.get(messageId) === chainPromise) {
        this.inFlightMutation.delete(messageId);
      }
    });
    await chainPromise;
    return succeeded;
  }

  clearUndo(): void {
    if (this.state.lastDismissed === null && this.state.actionError === null) return;
    this.setState({ lastDismissed: null, actionError: null });
  }

  async answer(
    messageId: string,
    choice: string,
    sendSessionMessage: SendSessionMessageFn,
    replyHoldMs: number,
  ): Promise<boolean> {
    const target = this.state.allRows.find((row) => row.message_id === messageId);
    if (!target || target.answered_at || this.pendingAnswers.get(messageId)?.inFlight) {
      return false;
    }

    const originalTier = tierOfAsk(target);
    const answeredAt = new Date().toISOString();
    this.pendingAnswers.set(messageId, { answered_at: answeredAt, chosen: choice, inFlight: true });

    let nextHeldTiers = this.state.heldTiers;
    if (originalTier !== 'answered' && replyHoldMs > 0) {
      const mutable = new Map(this.state.heldTiers);
      mutable.set(messageId, originalTier);
      nextHeldTiers = mutable;
      const existingTimer = this.holdTimers.get(messageId);
      if (existingTimer !== undefined) clearTimeout(existingTimer);
      const timer = setTimeout(() => {
        this.holdTimers.delete(messageId);
        if (this.disposed || !this.state.heldTiers.has(messageId)) return;
        const after = new Map(this.state.heldTiers);
        after.delete(messageId);
        this.setState({ heldTiers: after });
      }, replyHoldMs);
      this.holdTimers.set(messageId, timer);
    }

    this.setState(
      {
        actionError: null,
        heldTiers: nextHeldTiers,
        allRows: this.state.allRows.map((row) =>
          row.message_id === messageId ? { ...row, answered_at: answeredAt, chosen: choice } : row,
        ),
      },
      true,
    );

    const reconcileAlreadyAnswered = (acceptedChoice: string | null) => {
      this.pendingAnswers.delete(messageId);
      if (this.disposed) return;
      this.clearHoldTimer(messageId);
      this.setState(
        {
          allRows: this.state.allRows.map((row) =>
            row.message_id === messageId
              ? { ...row, answered_at: row.answered_at ?? answeredAt, chosen: acceptedChoice }
              : row,
          ),
        },
        true,
      );
      // Refresh via bypass (max once per 1 s) so the row adopts the server's exact `answered_at`.
      this.throttle.request('bypass');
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
      const entry = this.pendingAnswers.get(messageId);
      if (entry) entry.inFlight = false;
      notifyLocalEnvelopeMutation({ messageId, action: 'answer' });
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
      this.pendingAnswers.delete(messageId);
      if (!this.disposed) {
        this.clearHoldTimer(messageId);
        this.setState(
          {
            allRows: this.state.allRows.map((row) =>
              row.message_id === messageId
                ? { ...row, answered_at: target.answered_at, chosen: target.chosen }
                : row,
            ),
            actionError: { messageId, action: 'answer' },
          },
          true,
        );
      }
      return false;
    }
  }

  private dispose(): void {
    this.disposed = true;
    this.throttle.dispose();
    this.abortController?.abort();
    this.abortController = null;
    this.disconnectEvents();
    this.unsubscribeVisibility();
    for (const timer of this.exitTimers.values()) clearTimeout(timer);
    this.exitTimers.clear();
    for (const timer of this.holdTimers.values()) clearTimeout(timer);
    this.holdTimers.clear();
  }
}

function acquireAsksStore(
  connectWorkbenchEvents: ConnectWorkbenchEventsFn,
  principal: string,
  api: object,
): AsksStore {
  let byPrincipal = asksStores.get(connectWorkbenchEvents);
  if (!byPrincipal) {
    byPrincipal = new Map();
    asksStores.set(connectWorkbenchEvents, byPrincipal);
  }
  let store = byPrincipal.get(principal);
  if (!store) {
    const initialCache = asksCache.read(api, principal);
    store = new AsksStore(connectWorkbenchEvents, principal, api, initialCache);
    byPrincipal.set(principal, store);
  }
  return store;
}

function initialAsksState(
  callerEnabled: boolean,
  connectWorkbenchEvents: ConnectWorkbenchEventsFn,
  principal: string,
  api: object,
): AsksStoreState {
  if (!callerEnabled) {
    return {
      serverEnabled: null,
      loading: false,
      truncated: false,
      allRows: EMPTY_ROWS,
      lastDismissed: null,
      actionError: null,
      exitingIds: EMPTY_SET,
      heldTiers: EMPTY_MAP,
    };
  }
  const existing = peekAsksStore(connectWorkbenchEvents, principal);
  if (existing) return existing.getState();
  const cached = asksCache.read(api, principal);
  return {
    serverEnabled: cached ? true : null,
    loading: !cached,
    truncated: cached?.truncated ?? false,
    allRows: cached?.rows ?? EMPTY_ROWS,
    lastDismissed: null,
    actionError: null,
    exitingIds: EMPTY_SET,
    heldTiers: EMPTY_MAP,
  };
}

export function useAsks(options: UseAsksOptions = {}): UseAsksResult {
  const whiteboardEnabled = useWhiteboardEnabled();
  const { botHandle, enabled: enabledOverride, replyHoldMs = DEFAULT_REPLY_HOLD_MS } = options;
  const callerEnabled = enabledOverride ?? whiteboardEnabled;
  const routeSurfaceActive = useRouteSurfaceActive();
  const api = useApi();
  const { connectWorkbenchEvents, sendSessionMessage } = api;
  const principal = useInstanceAuthorization().readerPrincipal ?? '__default__';

  const apiRef = useLatestRef<object>(api);
  const sendSessionMessageRef = useLatestRef<SendSessionMessageFn>(sendSessionMessage);
  const routeSurfaceActiveRef = useLatestRef(routeSurfaceActive);

  const [storeState, setStoreState] = useState<AsksStoreState>(() =>
    initialAsksState(callerEnabled, connectWorkbenchEvents, principal, api),
  );

  const storeRef = useRef<AsksStore | null>(null);
  const consumerRef = useRef<AsksConsumer | null>(null);

  useEffect(() => {
    if (!callerEnabled) {
      storeRef.current = null;
      consumerRef.current = null;
      return;
    }

    const store = acquireAsksStore(connectWorkbenchEvents, principal, apiRef.current);
    const consumer: AsksConsumer = {
      active: routeSurfaceActiveRef.current,
      api: apiRef.current,
      onUpdate: (nextState) => {
        setStoreState(nextState);
      },
    };
    storeRef.current = store;
    consumerRef.current = consumer;
    store.attach(consumer);
    setStoreState(store.getState());

    return () => {
      store.detach(consumer);
      if (storeRef.current === store) storeRef.current = null;
      if (consumerRef.current === consumer) consumerRef.current = null;
    };
  }, [callerEnabled, connectWorkbenchEvents, principal]);

  useEffect(() => {
    const consumer = consumerRef.current;
    const store = storeRef.current;
    if (!consumer || !store) return;
    consumer.active = routeSurfaceActive;
    store.syncActive();
  }, [routeSurfaceActive]);

  const dismiss = useCallback(
    async (messageId: string, opts?: { recordUndo?: boolean }): Promise<boolean> => {
      if (!callerEnabled || !storeRef.current) return false;
      return storeRef.current.dismiss(messageId, opts);
    },
    [callerEnabled],
  );

  const undo = useCallback(async (): Promise<boolean> => {
    if (!callerEnabled || !storeRef.current) return false;
    return storeRef.current.undo();
  }, [callerEnabled]);

  const clearUndo = useCallback(() => {
    storeRef.current?.clearUndo();
  }, []);

  const answer = useCallback(
    async (messageId: string, choice: string): Promise<boolean> => {
      if (!callerEnabled || !storeRef.current) return false;
      return storeRef.current.answer(messageId, choice, sendSessionMessageRef.current, replyHoldMs);
    },
    [callerEnabled, replyHoldMs],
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

  const refresh = useCallback(async () => {
    if (!callerEnabled || !storeRef.current) return;
    await storeRef.current.refresh();
  }, [callerEnabled]);

  const isEnabled = callerEnabled && storeState.serverEnabled === true;

  const scopedAllRows = useMemo(
    () => (isEnabled ? filterAsksByBot(storeState.allRows, botHandle) : EMPTY_ROWS),
    [botHandle, isEnabled, storeState.allRows],
  );

  const visibleRows = useMemo(
    () =>
      storeState.exitingIds.size === 0
        ? scopedAllRows
        : scopedAllRows.filter((row) => !storeState.exitingIds.has(row.message_id)),
    [scopedAllRows, storeState.exitingIds],
  );

  const groups = useMemo(
    () =>
      isEnabled
        ? groupAsks(
            scopedAllRows,
            undefined,
            storeState.heldTiers.size > 0 ? storeState.heldTiers : undefined,
          )
        : [],
    [isEnabled, scopedAllRows, storeState.heldTiers],
  );

  const counts = useMemo(
    () => (isEnabled ? askCounts(visibleRows, storeState.truncated) : EMPTY_COUNTS),
    [isEnabled, storeState.truncated, visibleRows],
  );

  const scopedLastDismissed = useMemo(() => {
    if (!isEnabled || !storeState.lastDismissed) return null;
    if (botHandle === undefined) return storeState.lastDismissed;
    return (storeState.lastDismissed.lane_bot_handle ?? storeState.lastDismissed.bot_handle) ===
      botHandle
      ? storeState.lastDismissed
      : null;
  }, [botHandle, isEnabled, storeState.lastDismissed]);

  return {
    enabled: isEnabled,
    loading: callerEnabled ? storeState.loading : false,
    truncated: isEnabled ? storeState.truncated : false,
    rows: visibleRows,
    groups,
    counts,
    lastDismissed: scopedLastDismissed,
    actionError: isEnabled ? storeState.actionError : null,
    exitingIds: isEnabled ? storeState.exitingIds : EMPTY_SET,
    dismiss,
    undo,
    clearUndo,
    answer,
    openRow,
    refresh,
  };
}

/**
 * Derive a single-lane view (one Bot handle, or `null` for 其他会话) from a shared all-asks
 * `UseAsksResult` without issuing a second `/api/inbox/envelopes` request. Preserves held tiers
 * and keeps mutations synchronized between the summary strip and an open `AsksListPopover`.
 */
export function scopeAsksResult(
  asks: UseAsksResult,
  botHandle: string | null | undefined,
): UseAsksResult {
  if (botHandle === undefined) return asks;
  const rows = filterAsksByBot(asks.rows, botHandle);
  const groups: AskGroup[] = [];
  for (const group of asks.groups) {
    const filtered = filterAsksByBot(group.rows, botHandle);
    if (filtered.length > 0) groups.push({ tier: group.tier, rows: filtered });
  }
  const counts = asks.enabled ? askCounts(rows, asks.truncated) : EMPTY_COUNTS;
  const lastDismissed =
    asks.lastDismissed &&
    (asks.lastDismissed.lane_bot_handle ?? asks.lastDismissed.bot_handle) === botHandle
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
