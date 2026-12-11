import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { apiFetch } from '../lib/apiFetch';
import { onPageReactivated } from '../lib/pageActivity';
import { StatusContext, type RuntimeStatus } from './StatusContext';

function sameJsonValue(a: unknown, b: unknown): boolean {
  if (Object.is(a, b)) return true;
  if (typeof a !== typeof b || a === null || b === null) return false;
  if (Array.isArray(a)) {
    if (!Array.isArray(b) || a.length !== b.length) return false;
    for (let i = 0; i < a.length; i += 1) {
      if (!sameJsonValue(a[i], b[i])) return false;
    }
    return true;
  }
  if (Array.isArray(b) || typeof a !== 'object') return false;
  const recA = a as Record<string, unknown>;
  const recB = b as Record<string, unknown>;
  const keysA = Object.keys(recA);
  const keysB = Object.keys(recB);
  if (keysA.length !== keysB.length) return false;
  for (const key of keysA) {
    if (!Object.prototype.hasOwnProperty.call(recB, key)) return false;
    if (!sameJsonValue(recA[key], recB[key])) return false;
  }
  return true;
}

const isDocumentVisible = (): boolean =>
  typeof document === 'undefined' || document.visibilityState === 'visible';

// Polling cadence for GET /status. The probe is cheap server-side (it reads a
// small state file plus a process-liveness check), so the steady-state interval
// is tuned to keep background chatter low rather than to maximize freshness:
// the cases where the user actually waits on a state change are already covered
// by event-driven refreshes (control actions wake the poller; tab focus and
// visibility changes refresh immediately).
const IDLE_POLL_MS = 30_000;
// A web-UI-triggered restart bounces the service (and the UI server itself),
// leaving the runtime state at "restarting" for a few seconds. Poll fast during
// that window so the status flips back to "running" promptly instead of lagging
// up to a full idle interval behind reality.
const RESTARTING_POLL_MS = 2_000;
// Bound the fast window. A failed restart can leave the runtime state stuck at
// "restarting" (the supervisor records failure in a separate restart-status
// file and does not reset the runtime state), so we must not poll fast forever.
// The supervisor's start step has a 30s timeout, so 45s comfortably covers a
// slow-but-successful restart before we fall back to the idle cadence.
const RESTARTING_FAST_WINDOW_MS = 45_000;

export const StatusProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const [status, setStatus] = useState<RuntimeStatus>({});
  const [health, setHealth] = useState(false);
  const [controlPending, setControlPending] = useState<string | null>(null);
  const controlInFlightRef = useRef(false);
  // Set by the polling effect; lets out-of-effect callers (control actions)
  // poke the poll loop so it re-evaluates its cadence immediately instead of
  // waiting out the current idle interval. The boolean opens the fast restart
  // window so a restart stays tracked even if the first poll fails before it
  // can observe "restarting".
  const wakePollRef = useRef<((enterRestartWindow?: boolean) => void) | null>(null);

  const refreshStatus = useCallback(async (): Promise<RuntimeStatus | null> => {
    try {
      const res = await fetch('/status');
      if (res.ok) {
        const data = await res.json();
        // Keep the existing reference when the payload is deeply identical so
        // steady-state 30s polls do not trigger whole-shell re-renders.
        setStatus((prev) => (sameJsonValue(prev, data) ? prev : data));
        setHealth(true);
        return data;
      }
      setHealth(false);
      return null;
    } catch (e) {
      setHealth(false);
      console.error('Failed to fetch status', e);
      return null;
    }
  }, []);

  const control = useCallback(async (action: string, payload: any = {}) => {
    if (controlInFlightRef.current) {
      const err = new Error(`Control action ${action} rejected: another control action is already in progress`) as Error & {
        code?: string;
      };
      err.code = 'control_in_progress';
      throw err;
    }
    controlInFlightRef.current = true;
    setControlPending(action);
    try {
      const res = await apiFetch('/api/control', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action, ...payload }),
      });
      if (!res.ok) {
        // Surface non-2xx responses as rejections so callers do not mistake a
        // failed restart/start for success and emit positive UI feedback. Carry
        // the server ``code`` (e.g. "restart_in_progress") so callers can react
        // specifically instead of only showing a generic failure. Apply any
        // nested ``status`` from the refusal payload immediately so callers see
        // updated state (such as ``startup_refusal``) without waiting for the
        // next poll.
        const body = await res.json().catch(() => ({}));
        if (body?.status && typeof body.status === 'object' && !Array.isArray(body.status)) {
          setStatus((prev) => (sameJsonValue(prev, body.status) ? prev : body.status));
          setHealth(true);
        }
        const err = new Error(`Control action ${action} failed with status ${res.status}`) as Error & {
          code?: string;
        };
        err.code = body?.code;
        throw err;
      }
      const body = await res.json().catch(() => null);
      if (body?.status && typeof body.status === 'object' && !Array.isArray(body.status)) {
        setStatus((prev) => (sameJsonValue(prev, body.status) ? prev : body.status));
        setHealth(true);
      }
      await refreshStatus();
      // A restart bounces the service (and this UI server), so the next poll may
      // fail before it ever observes "restarting". Wake the loop and open the
      // fast window from the action itself rather than from a (possibly failing)
      // read, so recovery is tracked at the fast cadence right away.
      wakePollRef.current?.(action === 'restart');
      return body;
    } catch (e) {
      console.error('Control action failed', e);
      throw e;
    } finally {
      controlInFlightRef.current = false;
      setControlPending(null);
    }
  }, [refreshStatus]);

  useEffect(() => {
    let timer: number | undefined;
    let cancelled = false;
    let inFlight = false;
    // A wake/focus that lands while a poll is in flight sets this so the
    // current tick polls once more when it settles, instead of dropping the
    // trigger (the in-flight fetch may predate the state change that woke us).
    let pendingWake = false;
    // Timestamp (ms) of when the runtime state first entered "restarting", or
    // null whenever the state is anything else. Used to bound the fast-poll
    // window so a stuck/failed restart cannot pin us at the fast cadence.
    let restartingSince: number | null = null;

    const nextDelayFor = (state: string | undefined): number => {
      if (state === 'restarting') {
        const now = Date.now();
        if (restartingSince === null) restartingSince = now;
        return now - restartingSince < RESTARTING_FAST_WINDOW_MS
          ? RESTARTING_POLL_MS
          : IDLE_POLL_MS;
      }
      restartingSince = null;
      return IDLE_POLL_MS;
    };

    // Single self-rescheduling poll. Using a recursive setTimeout (instead of
    // setInterval) lets each tick pick its own delay from the current state,
    // and the inFlight guard plus the clearTimeout below ensure exactly one
    // poll and one pending timer are ever live, so overlapping triggers (a tab
    // focus or control action landing mid-fetch) cannot leak a second timer and
    // double the rate.
    const tick = async () => {
      if (cancelled) return;
      // Collapse overlapping triggers onto the in-flight poll, remembering that
      // another was requested so we re-poll once this one settles.
      if (inFlight) {
        pendingWake = true;
        return;
      }
      inFlight = true;
      window.clearTimeout(timer);
      timer = undefined;
      let data: RuntimeStatus | null = null;
      try {
        data = await refreshStatus();
      } finally {
        inFlight = false;
      }
      if (cancelled) return;
      if (pendingWake) {
        pendingWake = false;
        void tick();
        return;
      }
      // Pause background polling while the document is hidden; returning to
      // visibility (or page reactivation) immediately refreshes and re-arms.
      if (!isDocumentVisible()) return;
      // On fetch failure (e.g. the UI server is itself mid-restart) keep the
      // fast cadence if we were already tracking a restart, so recovery is
      // noticed quickly; otherwise treat it as the steady idle state.
      const effectiveState = data?.state ?? (restartingSince !== null ? 'restarting' : undefined);
      timer = window.setTimeout(tick, nextDelayFor(effectiveState));
    };

    const refreshNow = (enterRestartWindow = false) => {
      // Seed the restart window on intent (a control restart) so that a poll
      // failing immediately after — the UI server bouncing — still counts as
      // restarting and holds the fast cadence, instead of falling back to idle.
      if (enterRestartWindow) restartingSince = Date.now();
      void tick();
    };
    wakePollRef.current = refreshNow;

    if (isDocumentVisible()) {
      void tick();
    }

    const onVisibilityChange = () => {
      if (cancelled) return;
      if (!isDocumentVisible()) {
        window.clearTimeout(timer);
        timer = undefined;
        return;
      }
      // Defer by a macrotask so a synchronous onPageReactivated firing on the
      // same visibilitychange clears this timer and issues one single fetch,
      // while a visible-without-focus return still refreshes and re-arms.
      if (!inFlight && timer === undefined) {
        timer = window.setTimeout(() => {
          timer = undefined;
          if (!cancelled && isDocumentVisible()) void tick();
        }, 0);
      }
    };
    document.addEventListener('visibilitychange', onVisibilityChange);

    // Wrap so the reactivation callback's arguments are not forwarded as
    // `enterRestartWindow`, which would wrongly open the fast restart window.
    const stopReactivation = onPageReactivated(() => refreshNow());

    return () => {
      cancelled = true;
      wakePollRef.current = null;
      window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', onVisibilityChange);
      stopReactivation();
    };
  }, [refreshStatus]);

  const value = useMemo(
    () => ({ status, health, refreshStatus, control, controlPending }),
    [status, health, refreshStatus, control, controlPending],
  );

  return (
    <StatusContext.Provider value={value}>
      {children}
    </StatusContext.Provider>
  );
};
