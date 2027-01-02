import { createContext, useContext } from 'react';
import type { RuntimeStatus } from '../context/StatusContext';

export const SERVICE_READINESS_FAST_POLL_MS = 2_000;
export const SERVICE_READINESS_IDLE_POLL_MS = 30_000;
/** Match Desktop's 30-minute ceiling so a hung migration never traps surfaces or timers forever. */
export const MIGRATING_CEILING_MS = 30 * 60_000;
/** Bound fast 2 s polling for unreachable or non-migrating restarting states before returning to 30 s idle polls. */
export const NON_MIGRATING_FAST_POLL_WINDOW_MS = 3 * 60_000;

let liveServiceMigrating = false;

/** Publish the active provider's migrating verdict for page-lifetime callbacks (e.g. post-upgrade reload). */
export function publishLiveServiceMigrating(migrating: boolean): void {
  liveServiceMigrating = migrating;
}

/** Read the latest migrating verdict published by `<StatusProvider>`. */
export function isServiceMigratingNow(): boolean {
  return liveServiceMigrating;
}

export type ServiceReadinessState =
  | 'ready'
  | 'migrating'
  | 'restarting'
  | 'unreachable'
  | 'stopped';

export interface ServiceReadiness {
  state: ServiceReadinessState;
  /** True while the backend reports an active database migration. */
  migrating: boolean;
  /** Optional forward-compatible migration step name from GET /ready (absent today). */
  step: string | null;
  /** Optional forward-compatible elapsed migration seconds from GET /ready (absent today). */
  elapsedSeconds: number | null;
  /** Raw readiness code from GET /ready (or 'database_migrating' from GET /health), when present. */
  readyCode: string | null;
  /** True when auth-exempt GET /health answered 200 ok on this probe. */
  healthOk?: boolean;
}

export interface ServiceDisplayState {
  isRunning: boolean;
  isMigrating: boolean;
  isStarting: boolean;
  /** This page cannot reach Avibe at all, which says nothing of whether Avibe runs. */
  isOffline: boolean;
}

/**
 * Dedicated context populated by `<StatusProvider>` and `<DesignShell>` so
 * readiness consumers share the single provider polling loop without coupling
 * to `StatusContext` module mocks in isolated unit tests.
 */
export const ServiceReadinessContext = createContext<ServiceReadiness | undefined>(undefined);

export const READY_SERVICE_READINESS: ServiceReadiness = {
  state: 'ready',
  migrating: false,
  step: null,
  elapsedSeconds: null,
  readyCode: null,
};

export const STOPPED_SERVICE_READINESS: ServiceReadiness = {
  state: 'stopped',
  migrating: false,
  step: null,
  elapsedSeconds: null,
  readyCode: null,
};

export const UNREACHABLE_SERVICE_READINESS: ServiceReadiness = {
  state: 'unreachable',
  migrating: false,
  step: null,
  elapsedSeconds: null,
  readyCode: null,
};

export const MIGRATING_SERVICE_READINESS: ServiceReadiness = {
  state: 'migrating',
  migrating: true,
  step: null,
  elapsedSeconds: null,
  readyCode: 'database_migrating',
};

export const RESTARTING_SERVICE_READINESS: ServiceReadiness = {
  state: 'restarting',
  migrating: false,
  step: null,
  elapsedSeconds: null,
  readyCode: null,
};

export function sameServiceReadiness(a: ServiceReadiness, b: ServiceReadiness): boolean {
  return (
    a.state === b.state
    && a.migrating === b.migrating
    && a.step === b.step
    && a.elapsedSeconds === b.elapsedSeconds
    && a.readyCode === b.readyCode
    && Boolean(a.healthOk) === Boolean(b.healthOk)
  );
}

/** Poll fast (2 s) while the service is migrating, starting/restarting, or unreachable. */
export function isFastPollReadiness(state: ServiceReadinessState): boolean {
  return state === 'migrating' || state === 'restarting' || state === 'unreachable';
}

/** Fallback classification from GET /status when neither /health nor /ready gave a verdict.
 *  Plain `/status` `state: "starting"` covers ordinary spawns and restarts, never implies a database migration. */
export function deriveReadinessFromStatus(status: RuntimeStatus | null | undefined): ServiceReadiness {
  const state = status?.state;
  if (state === 'running' || state === 'ready') return READY_SERVICE_READINESS;
  if (state === 'starting' || state === 'restarting') return RESTARTING_SERVICE_READINESS;
  if (state === 'stopped') return STOPPED_SERVICE_READINESS;
  return READY_SERVICE_READINESS;
}

/**
 * Resolve what service-status surfaces display, giving live readiness precedence
 * over stale cached `/status` values:
 * - active migration/restarting overrides a stale cached `status.state === 'running'`
 * - unreachable/stopped readiness ignores a stale cached `starting`/`restarting`/`running`
 *   so a lost or failed startup is shown as neither and keeps Start reachable.
 */
export function resolveServiceDisplayState(
  status: RuntimeStatus | null | undefined,
  readiness: ServiceReadiness,
): ServiceDisplayState {
  const isMigrating = readiness.migrating;
  const unreachableOrStopped = readiness.state === 'unreachable' || readiness.state === 'stopped';
  const isStarting = isMigrating
    || readiness.state === 'restarting'
    || (!unreachableOrStopped && (status?.state === 'starting' || status?.state === 'restarting'));
  const isRunning = !isStarting && !unreachableOrStopped && status?.state === 'running';
  // Stopped is what Avibe itself says, or its page server for it; no answer at all is not that.
  const isOffline = readiness.state === 'unreachable' && !readiness.healthOk;
  return { isRunning, isMigrating, isStarting, isOffline };
}

/** The one word for it, on every surface that shows whether this Avibe runs. */
export function serviceStateKey(display: Pick<ServiceDisplayState, 'isRunning' | 'isStarting' | 'isOffline'>) {
  return display.isRunning ? 'common.running' as const
    : display.isStarting ? 'common.starting' as const
      : display.isOffline ? 'common.offline' as const : 'common.stopped' as const;
}

interface JsonProbeResponse {
  ok: boolean;
  status: number;
  body: Record<string, unknown> | null;
}

async function fetchJsonProbe(url: string, signal?: AbortSignal): Promise<JsonProbeResponse | null> {
  try {
    const res = await fetch(url, { cache: 'no-store', ...(signal ? { signal } : {}) });
    const raw = await res.json().catch(() => null);
    const body = raw && typeof raw === 'object' && !Array.isArray(raw)
      ? (raw as Record<string, unknown>)
      : null;
    return { ok: res.ok, status: res.status, body };
  } catch {
    return null;
  }
}

function parseOptionalStep(body: Record<string, unknown>): string | null {
  const candidate = typeof body.step === 'string'
    ? body.step
    : typeof body.step_name === 'string'
      ? body.step_name
      : null;
  const trimmed = candidate?.trim();
  return trimmed ? trimmed : null;
}

function parseOptionalElapsedSeconds(body: Record<string, unknown>): number | null {
  const raw = body.elapsed_seconds;
  return typeof raw === 'number' && Number.isFinite(raw) && raw >= 0 ? raw : null;
}

export interface ProbeServiceReadinessOptions {
  /** Pre-fetched GET /status payload (avoids a duplicate /status request when StatusProvider already read it). */
  status?: RuntimeStatus | null;
  /** Gives the question up: what has not answered by then counts as no answer. */
  signal?: AbortSignal;
}

/**
 * Learn whether the service is ready, migrating its database, starting/restarting,
 * stopped, or unreachable from the backend's own readiness endpoints:
 * 1. GET /health optional `phase: "database_migrating"` (unauthenticated, works through tunnels)
 * 2. GET /ready `code: "database_migrating"` / `ready: true` / `service_starting` / `controller_unavailable`
 *    (tolerates optional future `step`/`step_name` and `elapsed_seconds` fields)
 * 3. GET /status `state: "starting"` / `"restarting"` as a neutral `restarting` fallback
 *    (never `migrating`) when neither /health nor /ready gave an authoritative verdict.
 */
export async function probeServiceReadiness(
  options: ProbeServiceReadinessOptions = {},
): Promise<ServiceReadiness> {
  // 1. Auth-exempt GET /health: only `phase === "database_migrating"` means migrating.
  const healthProbe = await fetchJsonProbe('/health', options.signal);
  const healthOk = Boolean(healthProbe?.ok);
  if (healthOk && healthProbe?.body?.phase === 'database_migrating') {
    return { ...MIGRATING_SERVICE_READINESS, healthOk: true };
  }

  // 2. Same-origin GET /ready (signed-in / loopback).
  const readyProbe = await fetchJsonProbe('/ready', options.signal);
  if (readyProbe?.body) {
    const { body } = readyProbe;
    const code = typeof body.code === 'string' ? body.code : null;
    if (code === 'database_migrating') {
      return {
        state: 'migrating',
        migrating: true,
        step: parseOptionalStep(body),
        elapsedSeconds: parseOptionalElapsedSeconds(body),
        readyCode: code,
        healthOk,
      };
    }
    if (readyProbe.ok && body.ready === true) {
      return READY_SERVICE_READINESS;
    }
    if (code === 'service_starting' || code === 'controller_unavailable') {
      return {
        state: 'restarting',
        migrating: false,
        step: parseOptionalStep(body),
        elapsedSeconds: parseOptionalElapsedSeconds(body),
        readyCode: code,
        healthOk,
      };
    }
    if (code === 'service_unavailable') {
      const status = options.status !== undefined
        ? options.status
        : await fetchStatusFallback(options.signal);
      if (status?.state === 'restarting' || status?.state === 'starting') {
        return {
          state: 'restarting',
          migrating: false,
          step: null,
          elapsedSeconds: null,
          readyCode: code,
          healthOk,
        };
      }
      if (status?.state === 'stopped') {
        return STOPPED_SERVICE_READINESS;
      }
      return healthOk ? { ...UNREACHABLE_SERVICE_READINESS, healthOk: true } : UNREACHABLE_SERVICE_READINESS;
    }
  }

  // 3. Fallback to GET /status when /health did not signal migration and /ready did not give a verdict.
  // Plain `/status` `state: "starting"` can mean an ordinary spawn before readiness settles, so it never
  // implies `migrating`; only `/health` `phase: "database_migrating"` or `/ready` `code: "database_migrating"` does.
  const status = options.status !== undefined
    ? options.status
    : await fetchStatusFallback(options.signal);
  if (status?.state === 'running') return READY_SERVICE_READINESS;
  if (status?.state === 'starting' || status?.state === 'restarting') {
    return healthOk ? { ...RESTARTING_SERVICE_READINESS, healthOk: true } : RESTARTING_SERVICE_READINESS;
  }
  if (status?.state === 'stopped') return STOPPED_SERVICE_READINESS;
  return healthOk ? { ...UNREACHABLE_SERVICE_READINESS, healthOk: true } : UNREACHABLE_SERVICE_READINESS;
}

async function fetchStatusFallback(signal?: AbortSignal): Promise<RuntimeStatus | null> {
  const res = await fetchJsonProbe('/status', signal);
  if (!res?.ok || !res.body) return null;
  return res.body as RuntimeStatus;
}

/**
 * Read service readiness from `<StatusProvider>` (or `<DesignShell>`), sharing
 * the single provider polling loop. Falls back to `READY_SERVICE_READINESS`
 * when rendered outside a provider.
 */
export function useServiceReadiness(): ServiceReadiness {
  return useContext(ServiceReadinessContext) ?? READY_SERVICE_READINESS;
}
