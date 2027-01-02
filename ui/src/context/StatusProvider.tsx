import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { apiFetch } from '../lib/apiFetch';
import { onPageReactivated } from '../lib/pageActivity';
import {
  isFastPollReadiness,
  MIGRATING_CEILING_MS,
  NON_MIGRATING_FAST_POLL_WINDOW_MS,
  probeServiceReadiness,
  publishLiveServiceMigrating,
  READY_SERVICE_READINESS,
  sameServiceReadiness,
  SERVICE_READINESS_FAST_POLL_MS,
  SERVICE_READINESS_IDLE_POLL_MS,
  ServiceReadinessContext,
  STOPPED_SERVICE_READINESS,
  UNREACHABLE_SERVICE_READINESS,
  type ServiceReadiness,
} from '../lib/useServiceReadiness';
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
const IDLE_POLL_MS = SERVICE_READINESS_IDLE_POLL_MS;
// Poll fast (2 s) while migrating (up to MIGRATING_CEILING_MS) and for the first
// NON_MIGRATING_FAST_POLL_WINDOW_MS of unreachable or non-migrating restarting states.
const FAST_POLL_MS = SERVICE_READINESS_FAST_POLL_MS;
// Short grace window right after a UI-triggered restart/upgrade while the old
// process may still report "running" before the supervisor cycles it.
const POST_RESTART_GRACE_MS = 15_000;

export const StatusProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const [status, setStatus] = useState<RuntimeStatus>({});
  const [health, setHealth] = useState(false);
  const [readiness, setReadiness] = useState<ServiceReadiness>(READY_SERVICE_READINESS);
  const readinessRef = useRef<ServiceReadiness>(READY_SERVICE_READINESS);
  // Wall-clock bounds for continuous migrating (30 min, matching Desktop) and
  // unreachable/non-migrating restarting (3 min) so a hung migration or down host
  // cannot trap surfaces, timers, or 2 s polling indefinitely.
  const migratingSinceRef = useRef<number | null>(null);
  const nonMigratingFastSinceRef = useRef<number | null>(null);
  const fastPollCappedRef = useRef(false);
  const [controlPending, setControlPending] = useState<string | null>(null);
  const controlInFlightRef = useRef(false);
  // Set by the polling effect; lets out-of-effect callers (control actions,
  // upgrade triggers) poke the poll loop so it re-evaluates its cadence
  // immediately instead of waiting out the current idle interval.
  const wakePollRef = useRef<((enterRestartGrace?: boolean) => void) | null>(null);

  const applyReadiness = useCallback((raw: ServiceReadiness) => {
    const now = Date.now();
    let effective = raw;
    if (raw.migrating) {
      nonMigratingFastSinceRef.current = null;
      if (migratingSinceRef.current === null) migratingSinceRef.current = now;
      if (now - migratingSinceRef.current >= MIGRATING_CEILING_MS) {
        effective = { ...UNREACHABLE_SERVICE_READINESS, healthOk: raw.healthOk };
        fastPollCappedRef.current = true;
      } else {
        fastPollCappedRef.current = false;
      }
    } else {
      migratingSinceRef.current = null;
      if (raw.state === 'restarting' || raw.state === 'unreachable') {
        if (nonMigratingFastSinceRef.current === null) nonMigratingFastSinceRef.current = now;
        if (now - nonMigratingFastSinceRef.current >= NON_MIGRATING_FAST_POLL_WINDOW_MS) {
          fastPollCappedRef.current = true;
          if (raw.state === 'restarting') {
            effective = { ...UNREACHABLE_SERVICE_READINESS, healthOk: raw.healthOk };
          }
        } else {
          fastPollCappedRef.current = false;
        }
      } else {
        nonMigratingFastSinceRef.current = null;
        fastPollCappedRef.current = false;
      }
    }
    readinessRef.current = effective;
    publishLiveServiceMigrating(effective.migrating);
    setReadiness((prev) => (sameServiceReadiness(prev, effective) ? prev : effective));
  }, []);

  const refreshStatus = useCallback(async (): Promise<RuntimeStatus | null> => {
    let data: RuntimeStatus | null = null;
    try {
      const res = await fetch('/status');
      if (res.ok) {
        data = await res.json();
        // Keep the existing reference when the payload is deeply identical so
        // steady-state 30s polls do not trigger whole-shell re-renders.
        setStatus((prev) => (sameJsonValue(prev, data) ? prev : (data as RuntimeStatus)));
        setHealth(true);
      } else {
        setHealth(false);
      }
    } catch (e) {
      setHealth(false);
      console.error('Failed to fetch status', e);
    }

    // In steady-state running or explicitly stopped, skip extra /health and /ready
    // probes to preserve the single-request 30s polling budget.
    if (data?.state === 'running') {
      applyReadiness(READY_SERVICE_READINESS);
      return data;
    }
    if (data?.state === 'stopped') {
      applyReadiness(STOPPED_SERVICE_READINESS);
      return data;
    }

    // Service is starting, restarting, or unreachable: probe /health (optional
    // phase: database_migrating) and /ready (code: database_migrating), falling
    // back to the /status payload already read above.
    const nextReadiness = await probeServiceReadiness({ status: data });
    applyReadiness(nextReadiness);
    return data;
  }, [applyReadiness]);

  const notifyRestarting = useCallback(() => {
    wakePollRef.current?.(true);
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
      // still see the old "running" state briefly or fail before observing
      // "restarting"/"starting". Wake the loop at the fast cadence right away.
      wakePollRef.current?.(action === 'restart' || action === 'start');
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
    // Brief grace deadline right after an explicit restart/upgrade trigger,
    // before the service transitions out of "running".
    let restartGraceUntil: number | null = null;

    const nextDelayFor = (readinessState: ServiceReadiness['state']): number => {
      if (isFastPollReadiness(readinessState)) {
        restartGraceUntil = null;
        return fastPollCappedRef.current ? IDLE_POLL_MS : FAST_POLL_MS;
      }
      if (restartGraceUntil !== null && Date.now() < restartGraceUntil) {
        return FAST_POLL_MS;
      }
      restartGraceUntil = null;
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
      try {
        await refreshStatus();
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
      timer = window.setTimeout(tick, nextDelayFor(readinessRef.current.state));
    };

    const refreshNow = (enterRestartGrace = false) => {
      if (enterRestartGrace) {
        restartGraceUntil = Date.now() + POST_RESTART_GRACE_MS;
        nonMigratingFastSinceRef.current = null;
        fastPollCappedRef.current = false;
      }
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
    // `enterRestartGrace`, which would wrongly open the fast restart grace window.
    const stopReactivation = onPageReactivated(() => refreshNow());

    return () => {
      cancelled = true;
      wakePollRef.current = null;
      publishLiveServiceMigrating(false);
      window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', onVisibilityChange);
      stopReactivation();
    };
  }, [refreshStatus]);

  const value = useMemo(
    () => ({ status, health, readiness, refreshStatus, notifyRestarting, control, controlPending }),
    [status, health, readiness, refreshStatus, notifyRestarting, control, controlPending],
  );

  return (
    <StatusContext.Provider value={value}>
      <ServiceReadinessContext.Provider value={readiness}>
        {children}
      </ServiceReadinessContext.Provider>
    </StatusContext.Provider>
  );
};
