import { createContext, useContext, useEffect, useState } from 'react';
import type { RuntimeStatus } from '../context/StatusContext';
import { onPageReactivated } from './pageActivity';

/**
 * Dedicated context populated by `<StatusProvider>` and `<DesignShell>` so
 * readiness consumers share the single provider polling loop without coupling
 * to `StatusContext` module mocks in isolated unit tests.
 */
export const ServiceReadinessContext = createContext<ServiceReadiness | undefined>(undefined);

export const SERVICE_READINESS_FAST_POLL_MS = 2_000;
export const SERVICE_READINESS_IDLE_POLL_MS = 30_000;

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

/** Fallback classification from GET /status when neither /health nor /ready gave a verdict. */
export function deriveReadinessFromStatus(status: RuntimeStatus | null | undefined): ServiceReadiness {
  const state = status?.state;
  if (state === 'running' || state === 'ready') return READY_SERVICE_READINESS;
  if (state === 'starting') return MIGRATING_SERVICE_READINESS;
  if (state === 'restarting') return RESTARTING_SERVICE_READINESS;
  if (state === 'stopped') return STOPPED_SERVICE_READINESS;
  return READY_SERVICE_READINESS;
}

interface JsonProbeResponse {
  ok: boolean;
  status: number;
  body: Record<string, unknown> | null;
}

async function fetchJsonProbe(
  url: string,
  fetchImpl: typeof fetch,
  signal?: AbortSignal,
): Promise<JsonProbeResponse | null> {
  try {
    const res = await fetchImpl(url, { cache: 'no-store', signal });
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
  fetchImpl?: typeof fetch;
  signal?: AbortSignal;
}

/**
 * Learn whether the service is ready, migrating its database, starting/restarting,
 * stopped, or unreachable from the backend's own readiness endpoints:
 * 1. GET /health optional `phase: "database_migrating"` (unauthenticated, works through tunnels)
 * 2. GET /ready `code: "database_migrating"` / `ready: true` / `service_starting` / `controller_unavailable`
 *    (tolerates optional future `step`/`step_name` and `elapsed_seconds` fields)
 * 3. GET /status `state: "starting"` as the fallback when neither /health nor /ready gave an authoritative verdict.
 */
export async function probeServiceReadiness(
  options: ProbeServiceReadinessOptions = {},
): Promise<ServiceReadiness> {
  const fetchImpl = options.fetchImpl ?? globalThis.fetch.bind(globalThis);
  const { signal } = options;

  // 1. Auth-exempt GET /health: only `phase === "database_migrating"` means migrating.
  const healthProbe = await fetchJsonProbe('/health', fetchImpl, signal);
  const healthOk = Boolean(healthProbe?.ok);
  if (healthOk && healthProbe?.body?.phase === 'database_migrating') {
    return { ...MIGRATING_SERVICE_READINESS, healthOk: true };
  }

  // 2. Same-origin GET /ready (signed-in / loopback).
  const readyProbe = await fetchJsonProbe('/ready', fetchImpl, signal);
  if (readyProbe?.body) {
    const { body } = readyProbe;
    const code = typeof body.code === 'string' ? body.code : null;
    if (code === 'database_migrating') {
      const step = parseOptionalStep(body);
      const elapsedSeconds = parseOptionalElapsedSeconds(body);
      return {
        state: 'migrating',
        migrating: true,
        step,
        elapsedSeconds,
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
        : await fetchStatusFallback(fetchImpl, signal);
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
  const status = options.status !== undefined
    ? options.status
    : await fetchStatusFallback(fetchImpl, signal);
  if (status?.state === 'running') return READY_SERVICE_READINESS;
  if (status?.state === 'starting') return healthOk ? { ...MIGRATING_SERVICE_READINESS, healthOk: true } : MIGRATING_SERVICE_READINESS;
  if (status?.state === 'restarting') return healthOk ? { ...RESTARTING_SERVICE_READINESS, healthOk: true } : RESTARTING_SERVICE_READINESS;
  if (status?.state === 'stopped') return STOPPED_SERVICE_READINESS;
  return healthOk ? { ...UNREACHABLE_SERVICE_READINESS, healthOk: true } : UNREACHABLE_SERVICE_READINESS;
}

async function fetchStatusFallback(
  fetchImpl: typeof fetch,
  signal?: AbortSignal,
): Promise<RuntimeStatus | null> {
  const res = await fetchJsonProbe('/status', fetchImpl, signal);
  if (!res?.ok || !res.body) return null;
  return res.body as RuntimeStatus;
}

const isDocumentVisible = (): boolean =>
  typeof document === 'undefined' || document.visibilityState === 'visible';

export interface UseServiceReadinessOptions {
  /** Run an isolated polling loop instead of reading from StatusContext. */
  standalone?: boolean;
  fetchImpl?: typeof fetch;
}

/**
 * Read service readiness from the nearest `<StatusProvider>` without starting
 * a standalone polling loop when rendered outside a provider (e.g. in isolated
 * component tests).
 */
export function useObservedServiceReadiness(): ServiceReadiness {
  const readiness = useContext(ServiceReadinessContext);
  return readiness ?? READY_SERVICE_READINESS;
}

/**
 * Subscribe to the service's readiness state (`ready` / `migrating` / `restarting` / `unreachable` / `stopped`).
 * Inside `<StatusProvider>`, shares the provider's single polling loop; outside it (or with `standalone: true`),
 * polls `/health`, `/ready`, and `/status` directly every 2 s while not ready/stopped and every 30 s otherwise.
 */
export function useServiceReadiness(options: UseServiceReadinessOptions = {}): ServiceReadiness {
  const providerReadiness = useContext(ServiceReadinessContext);
  const useProvider = !options.standalone && providerReadiness !== undefined;
  const fetchImpl = options.fetchImpl;
  const [polled, setPolled] = useState<ServiceReadiness>(READY_SERVICE_READINESS);

  useEffect(() => {
    if (useProvider) return undefined;
    let cancelled = false;
    let inFlight = false;
    let pendingWake = false;
    let timer: number | undefined;

    const tick = async () => {
      if (cancelled) return;
      if (inFlight) {
        pendingWake = true;
        return;
      }
      inFlight = true;
      window.clearTimeout(timer);
      timer = undefined;
      let next: ServiceReadiness = UNREACHABLE_SERVICE_READINESS;
      try {
        next = await probeServiceReadiness({ fetchImpl });
        if (!cancelled) {
          setPolled((prev) => (sameServiceReadiness(prev, next) ? prev : next));
        }
      } finally {
        inFlight = false;
      }
      if (cancelled) return;
      if (pendingWake) {
        pendingWake = false;
        void tick();
        return;
      }
      if (!isDocumentVisible()) return;
      const delay = isFastPollReadiness(next.state)
        ? SERVICE_READINESS_FAST_POLL_MS
        : SERVICE_READINESS_IDLE_POLL_MS;
      timer = window.setTimeout(() => void tick(), delay);
    };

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
      if (!inFlight && timer === undefined) {
        timer = window.setTimeout(() => {
          timer = undefined;
          if (!cancelled && isDocumentVisible()) void tick();
        }, 0);
      }
    };
    document.addEventListener('visibilitychange', onVisibilityChange);
    const stopReactivation = onPageReactivated(() => {
      if (!cancelled) void tick();
    });

    return () => {
      cancelled = true;
      window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', onVisibilityChange);
      stopReactivation();
    };
  }, [useProvider, fetchImpl]);

  if (useProvider) {
    return providerReadiness;
  }
  return polled;
}
