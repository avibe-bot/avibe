import { reportNativeDevice, reportNativeDeviceV1 } from './deviceReport';
import {
  subscribeLocalSnapshotEpoch,
  subscribeLocalSnapshotPrincipal,
} from './localSnapshots';
import {
  hasNativeDeviceHealthApprovalV1,
  hasNativeDeviceLinkV1,
  nativeDeviceLinkChallenge,
  nativeDeviceLinkRedeem,
  type AvibeDeviceHealthApprovalResult,
  type AvibeDevicePageApi,
} from './native';
import { onPageReactivated } from './pageActivity';
import { readSignOutGeneration, SIGN_OUT_GENERATION_KEY } from './signOutGeneration';

export type DeviceLinkRequestFn = (input: string, init?: RequestInit) => Promise<Response>;

// Mirror event names from remoteAuth.ts / addressRetired.ts without importing
// addressRetired.ts's module-level window/document listeners on off builds.
const REMOTE_AUTH_REQUIRED_EVENT = 'avibe.remote-auth-required';
const REMOTE_AUTH_STATE_EVENT = 'avibe.remote-auth-state';
const ADDRESS_RETIRED_EVENT = 'instance.address-retired';

const ATTEMPT_RE = /^[A-Za-z0-9_-]{22}$/;
const TOKEN_RE = /^[A-Za-z0-9_-]{43}$/;
const DISPLAY_ID_RE = /^[0-9a-f]{32}$/;
const APPROVAL_RE = /^[\x21-\x7e]{1,512}$/;
const MAX_EXPIRES_AT_LEN = 64;
const MAX_DEVICE_ID_LEN = 128;

const VERSION_TIMEOUT_MS = 10_000;
const LINK_HTTP_TIMEOUT_MS = 15_000;
const APPROVAL_HTTP_TIMEOUT_MS = 15_000;
const NATIVE_BRIDGE_TIMEOUT_MS = 30_000;

const BACKOFF_DELAYS_MS = [2_000, 5_000, 15_000] as const;
const TAIL_RETRY_DELAY_MS = 30_000;
const DEFAULT_THROTTLE_BACKOFF_MS = 15_000;
const MAX_RETRY_AFTER_SECONDS = 86_400;

const EXCLUDED_PATH_PREFIXES = ['/show', '/p', '/api', '/auth', '/pet'] as const;

export type DeviceChannelVersionStatus = 'pending' | 'v1' | 'legacy' | 'indeterminate';

type VersionProbeStore = {
  /** One-way per-document pin: once v1 is seen, never fall back to legacy. */
  v1Pinned: boolean;
  /** Resolved version probe status for this document/bridge context. */
  status: DeviceChannelVersionStatus;
  /** Earliest timestamp (ms) when the next retry after `indeterminate` may run. */
  retryNotBefore: number;
  /** Automatic bounded backoff attempts consumed while `indeterminate`. */
  autoRetryCount: number;
  /** Shared bounded backoff timer for subscribed consumers while `indeterminate`. */
  retryTimer: ReturnType<typeof setTimeout> | null;
  /** Coalesced in-flight `/api/version` probe, if any. */
  inFlight: Promise<VersionProbeResult> | null;
  /** Abort controller for the active in-flight probe (aborted on auth/pagehide reset). */
  inFlightController: AbortController | null;
  /** Whether the last answered probe was `device_channel: 0` carrying the instance's restart sentence. */
  hintSeen: boolean;
  /** Shown to the person: the link failed through all three back-offs on an answer that carried the sentence. */
  restartHint: boolean;
  /** Subscribers of `restartHint` alone (they never arm the probe's retry timer). */
  hintListeners: Set<() => void>;
  /** Subscribers notified when `status` changes. */
  listeners: Set<() => void>;
  /** Active link-session owners notified when `v1Pinned` transitions from false to true. */
  v1Listeners: Set<() => void>;
};

type DocumentLinkState = {
  /** Whether POST /api/devices/self confirmed 200 { ok: true } for current principal. */
  deviceReportedConfirmed: boolean;
  /** Principal under which document attempt state was observed. */
  hasPrincipal: boolean;
  principal: string | null;
  /** Terminal outcome for this document + principal. */
  terminal: 'linked' | 'link_exists' | 'unsupported' | 'invalid_argument' | null;
  /** Whole-document consecutive link_changed count; resets only on non-link_changed outcomes. */
  consecutiveLinkChanged: number;
  /** Automatic foreground retry count for the current failure sequence. */
  autoRetryCount: number;
  /** Whether an automatic retry timer was armed before an unmount/remount. */
  autoRetryPending: boolean;
  /** Earliest timestamp (ms) when the next attempt may start. */
  retryNotBefore: number;
  /** Token of the currently running probe/link attempt, if any. */
  activeAttempt: symbol | null;
  /** Whether a reactivation arrived while an attempt was running. */
  pendingReactivation: boolean;
  /** The instance-assigned device_id confirmed for this iPhone on the current principal. */
  linkedDeviceId: string | null;
  /** Subscribers notified when linkedDeviceId changes. */
  linkedDeviceListeners: Set<() => void>;
};

/**
 * Module-scoped per-bridge state (matching `pages` in deviceReport.ts).
 * Survives NativeDeviceReporter remounts across AppShell branches without
 * ever persisting to storage; the App owns the cross-document v1 pin.
 */
const bridgeStates = new WeakMap<object, DocumentLinkState>();
const probeStores = new WeakMap<object, VersionProbeStore>();
const browserProbeKey = {};

function probeStoreFor(key: object): VersionProbeStore {
  let store = probeStores.get(key);
  if (!store) {
    store = {
      v1Pinned: false,
      status: 'pending',
      retryNotBefore: 0,
      autoRetryCount: 0,
      retryTimer: null,
      inFlight: null,
      inFlightController: null,
      hintSeen: false,
      restartHint: false,
      hintListeners: new Set(),
      listeners: new Set(),
      v1Listeners: new Set(),
    };
    probeStores.set(key, store);
  }
  return store;
}

function clearStoreRetryTimer(store: VersionProbeStore): void {
  if (store.retryTimer !== null) {
    clearTimeout(store.retryTimer);
    store.retryTimer = null;
  }
}

function armStoreRetryTimer(
  store: VersionProbeStore,
  request: DeviceLinkRequestFn,
  delayMs: number,
): void {
  clearStoreRetryTimer(store);
  if (store.listeners.size === 0) return;
  store.retryTimer = setTimeout(() => {
    store.retryTimer = null;
    if (store.v1Pinned || store.status === 'legacy' || store.listeners.size === 0) return;
    if (typeof document !== 'undefined' && document.visibilityState !== 'visible') return;
    void runSharedVersionProbe(store, request, {
      allowRetryIndeterminate: true,
      honorRetryNotBefore: true,
      scheduleAutoRetry: true,
    });
  }, Math.max(0, delayMs));
}

function currentProbeStore(): VersionProbeStore {
  const key = typeof window !== 'undefined' && window.avibeNative
    ? window.avibeNative
    : browserProbeKey;
  return probeStoreFor(key);
}

function setRestartHint(store: VersionProbeStore, on: boolean): void {
  if (store.restartHint === on) return;
  store.restartHint = on;
  for (const listener of [...store.hintListeners]) listener();
}

/** The one writer outside the link session: a design frame primes the notice with it. */
export function setDeviceChannelRestartHint(on: boolean): void {
  setRestartHint(currentProbeStore(), on);
}

export function getDeviceChannelRestartHint(): boolean {
  return currentProbeStore().restartHint;
}

export function subscribeDeviceChannelRestartHint(listener: () => void): () => void {
  const store = currentProbeStore();
  store.hintListeners.add(listener);
  return () => {
    store.hintListeners.delete(listener);
  };
}

function notifyProbeStore(store: VersionProbeStore): void {
  for (const listener of store.listeners) {
    listener();
  }
}

function resetProbeStore(store: VersionProbeStore): void {
  clearStoreRetryTimer(store);
  store.inFlightController?.abort();
  store.inFlightController = null;
  store.inFlight = null;
  store.retryNotBefore = 0;
  store.autoRetryCount = 0;
  store.hintSeen = false;
  setRestartHint(store, false);
  if (!store.v1Pinned && store.status !== 'pending') {
    store.status = 'pending';
    notifyProbeStore(store);
  }
}

function setLinkedDeviceId(state: DocumentLinkState, next: string | null): void {
  if (state.linkedDeviceId === next) return;
  state.linkedDeviceId = next;
  for (const listener of [...state.linkedDeviceListeners]) {
    try {
      listener();
    } catch {
      // Keep other subscribers running.
    }
  }
}

function documentLinkStateFor(native: object): DocumentLinkState {
  let state = bridgeStates.get(native);
  if (!state) {
    state = {
      deviceReportedConfirmed: false,
      hasPrincipal: false,
      principal: null,
      terminal: null,
      consecutiveLinkChanged: 0,
      autoRetryCount: 0,
      autoRetryPending: false,
      retryNotBefore: 0,
      activeAttempt: null,
      pendingReactivation: false,
      linkedDeviceId: null,
      linkedDeviceListeners: new Set(),
    };
    bridgeStates.set(native, state);
  }
  return state;
}

/** Returns the instance-assigned device_id for this iPhone once linked in the current document. */
export function getLinkedDeviceId(): string | null {
  const native = typeof window !== 'undefined' ? window.avibeNative : undefined;
  if (!native) return null;
  return bridgeStates.get(native)?.linkedDeviceId ?? null;
}

/** Subscribes to changes in the current document's linked iPhone device_id. */
export function subscribeLinkedDeviceId(listener: () => void): () => void {
  const native = typeof window !== 'undefined' ? window.avibeNative : undefined;
  if (!native) return () => {};
  const state = documentLinkStateFor(native);
  state.linkedDeviceListeners.add(listener);
  return () => {
    state.linkedDeviceListeners.delete(listener);
  };
}

function resetAttemptState(state: DocumentLinkState, probeStore: VersionProbeStore): void {
  state.deviceReportedConfirmed = false;
  state.hasPrincipal = false;
  state.principal = null;
  state.terminal = null;
  state.consecutiveLinkChanged = 0;
  state.autoRetryCount = 0;
  state.autoRetryPending = false;
  state.retryNotBefore = 0;
  state.activeAttempt = null;
  state.pendingReactivation = false;
  setLinkedDeviceId(state, null);
  resetProbeStore(probeStore);
}

/**
 * Forgets page-local attempt state when the signed-in Workbench session ends
 * without replacing the document, while preserving any one-way v1 pin.
 */
export function forgetDeviceLinkAttempts(): void {
  const native = typeof window !== 'undefined' ? window.avibeNative : undefined;
  const probeStore = currentProbeStore();
  if (native) {
    const state = bridgeStates.get(native);
    if (state) {
      resetAttemptState(state, probeStore);
      return;
    }
  }
  resetProbeStore(probeStore);
}

export function getDeviceChannelVersionStatus(): DeviceChannelVersionStatus {
  return currentProbeStore().status;
}

export function subscribeDeviceChannelVersion(listener: () => void): () => void {
  const store = currentProbeStore();
  store.listeners.add(listener);
  return () => {
    store.listeners.delete(listener);
    if (store.listeners.size === 0) {
      clearStoreRetryTimer(store);
    }
  };
}

async function withDeadline<T>(
  timeoutMs: number,
  parentSignal: AbortSignal | undefined,
  run: (signal: AbortSignal) => Promise<T>,
): Promise<T> {
  if (parentSignal?.aborted) {
    throw new DOMException('request aborted', 'AbortError');
  }
  const controller = new AbortController();
  let timer: ReturnType<typeof setTimeout> | null = null;
  let onParentAbort: (() => void) | null = null;
  try {
    return await new Promise<T>((resolve, reject) => {
      let settled = false;
      const fail = (reason: unknown) => {
        if (settled) return;
        settled = true;
        reject(reason);
      };
      onParentAbort = () => {
        const reason = parentSignal?.reason ?? new DOMException('request aborted', 'AbortError');
        controller.abort(reason);
        fail(reason);
      };
      parentSignal?.addEventListener('abort', onParentAbort, { once: true });
      timer = setTimeout(() => {
        const reason = new DOMException(`Request exceeded ${timeoutMs}ms deadline`, 'TimeoutError');
        controller.abort(reason);
        fail(reason);
      }, timeoutMs);
      Promise.resolve().then(() => run(controller.signal)).then(
        (value) => {
          if (settled) return;
          settled = true;
          resolve(value);
        },
        (error) => {
          fail(error);
        },
      );
    });
  } finally {
    if (timer !== null) clearTimeout(timer);
    if (onParentAbort) parentSignal?.removeEventListener('abort', onParentAbort);
  }
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function isFreshSameOriginResponse(response: Response, expectedStatus: number): boolean {
  return response.status === expectedStatus
    && !response.redirected
    && response.type !== 'opaque'
    && response.type !== 'opaqueredirect'
    && response.type !== 'error';
}

function parseRetryAfterHeaderMs(headerValue: string | null): number | null {
  if (!headerValue) return null;
  const trimmed = headerValue.trim();
  if (!trimmed) return null;
  if (/^\d+$/.test(trimmed)) {
    const seconds = Number.parseInt(trimmed, 10);
    if (!Number.isSafeInteger(seconds) || seconds < 0) return null;
    return Math.min(seconds, MAX_RETRY_AFTER_SECONDS) * 1000;
  }
  const timestamp = Date.parse(trimmed);
  if (!Number.isFinite(timestamp)) return null;
  return Math.max(0, Math.min(MAX_RETRY_AFTER_SECONDS * 1000, timestamp - Date.now()));
}

function parseNativeRetryAfterMs(value: unknown): number | null {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) return null;
  return Math.min(Math.ceil(value), MAX_RETRY_AFTER_SECONDS) * 1000;
}

export function isEligiblePrimaryWorkbenchPath(): boolean {
  if (typeof window === 'undefined' || typeof document === 'undefined') return false;
  try {
    if (window.self !== window.top) return false;
  } catch {
    return false;
  }
  const path = window.location?.pathname ?? '/';
  for (const prefix of EXCLUDED_PATH_PREFIXES) {
    if (path === prefix || path.startsWith(`${prefix}/`)) return false;
  }
  return true;
}

/**
 * Only the instance's own restart sentence (a quiet unmoved home) is a reason to say anything: a bare
 * `device_channel: 0`, which a starting home or one with device data that waits also answers, is not.
 */
function carriesRestartSentence(body: Record<string, unknown>): boolean {
  const hint = body.hint;
  return isPlainObject(hint)
    && typeof hint.en === 'string' && hint.en.length > 0
    && typeof hint.zh === 'string' && hint.zh.length > 0;
}

export type VersionProbeResult =
  | { kind: 'v1' }
  | { kind: 'legacy' }
  | { kind: 'indeterminate'; retryAfterMs: number | null; switched?: boolean; restartHint?: boolean };

/**
 * Reads `/api/version` directly (same-origin, no cache, no redirect) without
 * using ApiContext's cached snapshot.
 * - `v1`: fresh 200 JSON object with exact numeric `device_channel === 1`.
 * - `legacy`: fresh 200 JSON object with non-empty string `current` and no `device_channel` key.
 * - `indeterminate`: everything else (`switched: true` when fresh 200 JSON carries a non-1
 *   `device_channel` key; otherwise transport/HTTP/timeout/redirect/missing-`current` failure).
 */
export async function probeDeviceChannelVersion(
  request: DeviceLinkRequestFn,
  signal?: AbortSignal,
): Promise<VersionProbeResult> {
  if (signal?.aborted) return { kind: 'indeterminate', retryAfterMs: null };
  try {
    return await withDeadline(VERSION_TIMEOUT_MS, signal, async (reqSignal) => {
      const response = await request('/api/version', {
        method: 'GET',
        credentials: 'same-origin',
        cache: 'no-store',
        redirect: 'manual',
        headers: { Accept: 'application/json' },
        signal: reqSignal,
      });
      if (reqSignal.aborted) return { kind: 'indeterminate', retryAfterMs: null };
      if (!isFreshSameOriginResponse(response, 200)) {
        return {
          kind: 'indeterminate',
          retryAfterMs: parseRetryAfterHeaderMs(response.headers?.get?.('Retry-After') ?? null),
        };
      }
      const body = await response.json().catch(() => null);
      if (reqSignal.aborted || !isPlainObject(body)) {
        return { kind: 'indeterminate', retryAfterMs: null };
      }
      if (Object.prototype.hasOwnProperty.call(body, 'device_channel')) {
        return body.device_channel === 1
          ? { kind: 'v1' }
          : {
            kind: 'indeterminate',
            retryAfterMs: null,
            switched: true,
            ...(carriesRestartSentence(body) ? { restartHint: true } : {}),
          };
      }
      if (typeof body.current === 'string' && body.current.length > 0) {
        return { kind: 'legacy' };
      }
      return { kind: 'indeterminate', retryAfterMs: null };
    });
  } catch {
    return { kind: 'indeterminate', retryAfterMs: null };
  }
}

function awaitProbeWithSignal(
  pending: Promise<VersionProbeResult>,
  signal?: AbortSignal,
): Promise<VersionProbeResult> {
  if (!signal) return pending;
  if (signal.aborted) return Promise.resolve({ kind: 'indeterminate', retryAfterMs: null });
  return new Promise<VersionProbeResult>((resolve) => {
    const onAbort = () => resolve({ kind: 'indeterminate', retryAfterMs: null });
    signal.addEventListener('abort', onAbort, { once: true });
    pending.then(
      (result) => {
        signal.removeEventListener('abort', onAbort);
        resolve(signal.aborted ? { kind: 'indeterminate', retryAfterMs: null } : result);
      },
      () => {
        signal.removeEventListener('abort', onAbort);
        resolve({ kind: 'indeterminate', retryAfterMs: null });
      },
    );
  });
}

function runSharedVersionProbe(
  store: VersionProbeStore,
  request: DeviceLinkRequestFn,
  options: {
    allowRetryIndeterminate: boolean;
    honorRetryNotBefore?: boolean;
    reprobeLegacy?: boolean;
    scheduleAutoRetry?: boolean;
    signal?: AbortSignal;
  },
): Promise<VersionProbeResult> {
  if (store.v1Pinned) return Promise.resolve({ kind: 'v1' });
  if (store.status === 'legacy' && !options.reprobeLegacy) {
    return Promise.resolve({ kind: 'legacy' });
  }
  if (options.signal?.aborted) {
    return Promise.resolve({ kind: 'indeterminate', retryAfterMs: null });
  }
  if (store.inFlight) {
    return awaitProbeWithSignal(store.inFlight, options.signal);
  }
  if (store.status === 'indeterminate') {
    if (!options.allowRetryIndeterminate) {
      return Promise.resolve({ kind: 'indeterminate', retryAfterMs: null });
    }
    const remainingMs = store.retryNotBefore - Date.now();
    if (options.honorRetryNotBefore && remainingMs > 0) {
      if (
        options.scheduleAutoRetry
        && store.retryTimer === null
        && store.autoRetryCount < BACKOFF_DELAYS_MS.length
      ) {
        armStoreRetryTimer(store, request, remainingMs);
      }
      return Promise.resolve({
        kind: 'indeterminate',
        retryAfterMs: remainingMs,
      });
    }
  }
  clearStoreRetryTimer(store);
  const wasLegacy = store.status === 'legacy';
  const controller = new AbortController();
  store.inFlightController = controller;
  const run = probeDeviceChannelVersion(request, controller.signal).then((result): VersionProbeResult => {
    if (store.inFlight !== run) {
      return { kind: 'indeterminate', retryAfterMs: null };
    }
    store.inFlight = null;
    store.inFlightController = null;
    store.hintSeen = result.kind === 'indeterminate' && result.restartHint === true;
    // An answered `device_channel: 0` without the sentence (a home that is starting after the restart) ends the
    // notice; a dropped connection or a non-200 answer says nothing about the home and leaves it as it is.
    if (result.kind === 'indeterminate' && result.switched && !result.restartHint) setRestartHint(store, false);
    if (result.kind === 'v1') {
      const becameV1 = !store.v1Pinned;
      store.v1Pinned = true;
      setRestartHint(store, false);
      store.retryNotBefore = 0;
      store.autoRetryCount = 0;
      clearStoreRetryTimer(store);
      if (store.status !== 'v1') {
        store.status = 'v1';
        notifyProbeStore(store);
      }
      if (becameV1) {
        for (const listener of [...store.v1Listeners]) {
          listener();
        }
      }
      return result;
    }
    if (store.v1Pinned) {
      return { kind: 'v1' };
    }
    if (result.kind === 'legacy') {
      store.retryNotBefore = 0;
      store.autoRetryCount = 0;
      clearStoreRetryTimer(store);
      if (store.status !== 'legacy') {
        store.status = 'legacy';
        notifyProbeStore(store);
      }
      return result;
    }
    if (wasLegacy && store.status === 'legacy' && !result.switched) {
      // A legacy re-probe leaves `legacy` only on a fresh 200 JSON response carrying
      // `device_channel`. Transport errors, non-200 answers, timeouts, redirects, and
      // missing `current` keep the cached `legacy` state and arm nothing.
      return { kind: 'legacy' };
    }
    const baseDelay = BACKOFF_DELAYS_MS[Math.min(store.autoRetryCount, BACKOFF_DELAYS_MS.length - 1)];
    const delayMs = result.retryAfterMs !== null && result.retryAfterMs > 0
      ? result.retryAfterMs
      : baseDelay;
    if (options.scheduleAutoRetry) {
      store.retryNotBefore = Math.max(store.retryNotBefore, Date.now() + delayMs);
    } else if (result.retryAfterMs !== null && result.retryAfterMs > 0) {
      store.retryNotBefore = Math.max(store.retryNotBefore, Date.now() + result.retryAfterMs);
    }
    if (store.status !== 'indeterminate') {
      store.status = 'indeterminate';
      notifyProbeStore(store);
    }
    if (
      options.scheduleAutoRetry
      && store.listeners.size > 0
      && store.autoRetryCount < BACKOFF_DELAYS_MS.length
    ) {
      store.autoRetryCount += 1;
      armStoreRetryTimer(store, request, Math.max(0, store.retryNotBefore - Date.now()));
    }
    return result;
  });
  store.inFlight = run;
  return awaitProbeWithSignal(run, options.signal);
}

/**
 * Ensures the single shared `/api/version` probe has run for the current document/bridge.
 * On `indeterminate`, respects `retryNotBefore` and schedules bounded automatic backoff
 * (2 s, 5 s, 15 s, honoring `Retry-After`) while any consumer is subscribed.
 */
export function ensureDeviceChannelVersion(
  request: DeviceLinkRequestFn,
  signal?: AbortSignal,
): Promise<VersionProbeResult> {
  return runSharedVersionProbe(currentProbeStore(), request, {
    allowRetryIndeterminate: true,
    honorRetryNotBefore: true,
    scheduleAutoRetry: true,
    signal,
  });
}

/**
 * Runs or coalesces the shared `/api/version` probe, allowing a retry after an earlier
 * `indeterminate` outcome (once `retryNotBefore` passes) and optional re-probing of an
 * unpinned `legacy` cache (e.g. on stream reconnect or reactivation). Never re-probes
 * once `v1` is pinned.
 */
export function requestDeviceChannelVersion(
  request: DeviceLinkRequestFn,
  signal?: AbortSignal,
  options?: {
    honorRetryNotBefore?: boolean;
    reprobeLegacy?: boolean;
    scheduleAutoRetry?: boolean;
  },
): Promise<VersionProbeResult> {
  return runSharedVersionProbe(currentProbeStore(), request, {
    allowRetryIndeterminate: true,
    honorRetryNotBefore: options?.honorRetryNotBefore,
    reprobeLegacy: options?.reprobeLegacy,
    scheduleAutoRetry: options?.scheduleAutoRetry,
    signal,
  });
}

/**
 * Re-probes an already-probed unpinned document (`legacy` or `indeterminate`) after a
 * workbench stream reconnect so an in-place instance switch to `v1` makes legacy consumers
 * inert without a full page reload, and transient `indeterminate` failures recover once
 * `retryNotBefore` passes. Does nothing on documents that have not probed or are `v1`-pinned.
 */
export function reprobeDeviceChannelOnStreamReconnect(
  request: DeviceLinkRequestFn,
): Promise<VersionProbeResult> | null {
  const store = currentProbeStore();
  if (store.v1Pinned || store.status === 'pending') return null;
  return runSharedVersionProbe(store, request, {
    allowRetryIndeterminate: true,
    honorRetryNotBefore: true,
    reprobeLegacy: true,
    scheduleAutoRetry: store.listeners.size > 0,
  });
}

type ChallengeAnswer =
  | { state: 'linked'; device_id: string }
  | { state: 'unavailable'; reason: string }
  | { state: 'challenge'; attempt: string; challenge: string; mode?: 'rotate' };

function parseChallengeAnswer(raw: unknown): ChallengeAnswer | null {
  if (!isPlainObject(raw)) return null;
  if (raw.state === 'linked') {
    if (
      typeof raw.device_id === 'string'
      && raw.device_id.length > 0
      && raw.device_id.length <= MAX_DEVICE_ID_LEN
    ) {
      return { state: 'linked', device_id: raw.device_id };
    }
    return null;
  }
  if (raw.state === 'unavailable') {
    if (typeof raw.reason === 'string' && raw.reason.length > 0) {
      return { state: 'unavailable', reason: raw.reason };
    }
    return null;
  }
  if (raw.state === 'challenge') {
    if (typeof raw.attempt !== 'string' || !ATTEMPT_RE.test(raw.attempt)) return null;
    if (typeof raw.challenge !== 'string' || !TOKEN_RE.test(raw.challenge)) return null;
    if (Object.prototype.hasOwnProperty.call(raw, 'mode') && raw.mode !== undefined) {
      if (raw.mode !== 'rotate') return null;
      return {
        state: 'challenge',
        attempt: raw.attempt,
        challenge: raw.challenge,
        mode: 'rotate',
      };
    }
    return { state: 'challenge', attempt: raw.attempt, challenge: raw.challenge };
  }
  return null;
}

type RedeemAnswer =
  | { state: 'linked'; device_id: string }
  | { state: 'unavailable'; reason: string }
  | { state: 'failed'; reason: string; retryAfterMs: number | null };

function parseRedeemAnswer(raw: unknown): RedeemAnswer | null {
  if (!isPlainObject(raw)) return null;
  if (raw.state === 'linked') {
    if (
      typeof raw.device_id === 'string'
      && raw.device_id.length > 0
      && raw.device_id.length <= MAX_DEVICE_ID_LEN
    ) {
      return { state: 'linked', device_id: raw.device_id };
    }
    return null;
  }
  if (raw.state === 'unavailable') {
    if (typeof raw.reason === 'string' && raw.reason.length > 0) {
      return { state: 'unavailable', reason: raw.reason };
    }
    return null;
  }
  if (raw.state === 'failed') {
    if (typeof raw.reason === 'string' && raw.reason.length > 0) {
      const retryAfterMs = raw.retry_after === undefined
        ? null
        : parseNativeRetryAfterMs(raw.retry_after);
      return { state: 'failed', reason: raw.reason, retryAfterMs };
    }
    return null;
  }
  return null;
}

function nonRetryableNativeErrorCode(
  error: unknown,
): 'unsupported' | 'invalid_argument' | null {
  if (!error || typeof error !== 'object') return null;
  const { code } = error as { code?: unknown };
  return code === 'unsupported' || code === 'invalid_argument' ? code : null;
}

type IssueCodeResult =
  | { kind: 'code'; code: string }
  | { kind: 'link_exists' }
  | { kind: 'failed'; retryAfterMs: number | null; throttled: boolean };

async function issueLinkCode(
  request: DeviceLinkRequestFn,
  challenge: string,
  mode: 'rotate' | undefined,
  signal: AbortSignal,
): Promise<IssueCodeResult> {
  if (signal.aborted) return { kind: 'failed', retryAfterMs: null, throttled: false };
  const payload = mode === 'rotate' ? { challenge, mode: 'rotate' as const } : { challenge };
  try {
    return await withDeadline(LINK_HTTP_TIMEOUT_MS, signal, async (reqSignal) => {
      const response = await request('/api/devices/self/link', {
        method: 'POST',
        credentials: 'same-origin',
        cache: 'no-store',
        redirect: 'manual',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
        signal: reqSignal,
      });
      if (reqSignal.aborted) return { kind: 'failed', retryAfterMs: null, throttled: false };
      const retryAfterMs = parseRetryAfterHeaderMs(response.headers?.get?.('Retry-After') ?? null);
      if (isFreshSameOriginResponse(response, 200)) {
        const body = await response.json().catch(() => null);
        if (
          !reqSignal.aborted
          && isPlainObject(body)
          && Object.keys(body).length === 2
          && typeof body.code === 'string'
          && TOKEN_RE.test(body.code)
          && typeof body.expires_at === 'string'
          && body.expires_at.length > 0
          && body.expires_at.length <= MAX_EXPIRES_AT_LEN
        ) {
          return { kind: 'code', code: body.code };
        }
        return { kind: 'failed', retryAfterMs: null, throttled: false };
      }
      if (isFreshSameOriginResponse(response, 409)) {
        const body = await response.json().catch(() => null);
        if (!reqSignal.aborted && isPlainObject(body) && body.ok === false && body.code === 'link_exists') {
          return { kind: 'link_exists' };
        }
        return { kind: 'failed', retryAfterMs, throttled: false };
      }
      return {
        kind: 'failed',
        retryAfterMs,
        throttled: response.status === 429,
      };
    });
  } catch {
    return { kind: 'failed', retryAfterMs: null, throttled: false };
  }
}

type DocumentFence = {
  readonly signal: AbortSignal;
  isCurrent(): boolean;
};

type ValidHealthApprovalParams = {
  id: string;
  metrics: string[];
  display_id: string;
};

function parseHealthApprovalParams(params: unknown): ValidHealthApprovalParams | null {
  if (!isPlainObject(params)) return null;
  const keys = Object.keys(params);
  if (
    keys.length !== 3
    || !keys.includes('id')
    || !keys.includes('metrics')
    || !keys.includes('display_id')
  ) {
    return null;
  }
  const { id, metrics, display_id: displayId } = params;
  if (typeof id !== 'string' || id.length === 0) return null;
  if (typeof displayId !== 'string' || !DISPLAY_ID_RE.test(displayId)) return null;
  if (
    !Array.isArray(metrics)
    || metrics.length === 0
    || !metrics.every((metric): metric is string => typeof metric === 'string' && metric.length > 0)
  ) {
    return null;
  }
  // Forward metrics verbatim: same order, no dedupe, no normalisation.
  return { id, metrics: [...metrics], display_id: displayId };
}

function installHealthApprovalBridge(
  fence: DocumentFence,
  request: DeviceLinkRequestFn,
): () => void {
  const healthApproval = async (params: unknown): Promise<AvibeDeviceHealthApprovalResult> => {
    if (!fence.isCurrent() || !hasNativeDeviceHealthApprovalV1()) return null;
    const payload = parseHealthApprovalParams(params);
    if (!payload) return null;
    if (!fence.isCurrent()) return null;
    try {
      return await withDeadline(APPROVAL_HTTP_TIMEOUT_MS, fence.signal, async (reqSignal) => {
        if (!fence.isCurrent()) return null;
        const response = await request('/api/devices/self/health-approval', {
          method: 'POST',
          credentials: 'same-origin',
          cache: 'no-store',
          redirect: 'manual',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
          signal: reqSignal,
        });
        if (!fence.isCurrent() || reqSignal.aborted) return null;
        if (isFreshSameOriginResponse(response, 200)) {
          const body = await response.json().catch(() => null);
          if (!fence.isCurrent() || reqSignal.aborted || !isPlainObject(body)) return null;
          const keys = Object.keys(body);
          if (
            keys.length !== 2
            || !keys.includes('approval')
            || !keys.includes('expires_at')
          ) {
            return null;
          }
          const approval = body.approval;
          const expiresAt = body.expires_at;
          if (
            typeof approval !== 'string'
            || !APPROVAL_RE.test(approval)
            || typeof expiresAt !== 'string'
            || expiresAt.length === 0
            || expiresAt.length > MAX_EXPIRES_AT_LEN
          ) {
            return null;
          }
          return { approval, expires_at: expiresAt };
        }
        if (isFreshSameOriginResponse(response, 409)) {
          const body = await response.json().catch(() => null);
          if (
            !fence.isCurrent()
            || reqSignal.aborted
            || !isPlainObject(body)
            || Object.keys(body).length !== 2
            || body.ok !== false
            || body.code !== 'source_changed'
          ) {
            return null;
          }
          return { error: 'source_changed' };
        }
        return null;
      });
    } catch {
      return null;
    }
  };

  const api: AvibeDevicePageApi = Object.freeze({ healthApproval });
  Object.defineProperty(window, 'avibeDevice', {
    value: api,
    configurable: true,
    enumerable: false,
    writable: false,
  });
  return () => {
    if (typeof window !== 'undefined' && window.avibeDevice === api) {
      delete (window as { avibeDevice?: AvibeDevicePageApi }).avibeDevice;
    }
  };
}

export type DeviceLinkSessionOptions = {
  request: DeviceLinkRequestFn;
  principal: string | null;
};

/**
 * Starts the signed primary iPhone Workbench device-link session for the
 * current document. Callers must gate on `hasNativeDeviceLinkV1()` and a
 * settled signed-in remote session. Returns a teardown function.
 */
export function startDeviceLinkSession(options: DeviceLinkSessionOptions): () => void {
  if (!hasNativeDeviceLinkV1() || !isEligiblePrimaryWorkbenchPath()) {
    return () => undefined;
  }
  const native = window.avibeNative;
  if (!native) return () => undefined;

  const { request, principal } = options;
  const state = documentLinkStateFor(native);
  const probeStore = probeStoreFor(native);
  if (state.hasPrincipal && state.principal !== principal) {
    resetAttemptState(state, probeStore);
  }
  state.hasPrincipal = true;
  state.principal = principal;

  let unmounted = false;
  let endedByAuth = false;
  let suspendedForBfcache = false;
  let capturedOuterSignOutGen = readSignOutGeneration();
  let disposeActive: ((reason: 'unmount' | 'pagehide' | 'auth') => void) | null = null;

  const startInnerSession = (): ((reason: 'unmount' | 'pagehide' | 'auth') => void) => {
    let disposed = false;
    const controller = new AbortController();
    const capturedSignOutGen = readSignOutGeneration();
    capturedOuterSignOutGen = capturedSignOutGen;
    let retryTimer: ReturnType<typeof setTimeout> | null = null;
    let removeHealthApproval: (() => void) | null = null;
    let ownActiveAttempt: symbol | null = null;

    state.hasPrincipal = true;
    state.principal = principal;

    const fence: DocumentFence = {
      signal: controller.signal,
      isCurrent: () => (
        !disposed
        && !controller.signal.aborted
        && readSignOutGeneration() === capturedSignOutGen
        && hasNativeDeviceLinkV1()
        && isEligiblePrimaryWorkbenchPath()
      ),
    };

    const clearRetryTimer = () => {
      if (retryTimer !== null) {
        clearTimeout(retryTimer);
        retryTimer = null;
      }
    };

    const armRetryTimer = (delayMs: number) => {
      clearRetryTimer();
      state.autoRetryPending = true;
      retryTimer = setTimeout(() => {
        retryTimer = null;
        state.autoRetryPending = false;
        if (!fence.isCurrent()) return;
        if (typeof document !== 'undefined' && document.visibilityState !== 'visible') return;
        void drive(false);
      }, delayMs);
    };

    const ensureHealthApprovalInstalled = () => {
      if (
        probeStore.v1Pinned
        && !removeHealthApproval
        && fence.isCurrent()
        && hasNativeDeviceHealthApprovalV1()
      ) {
        removeHealthApproval = installHealthApprovalBridge(fence, request);
      }
    };

    // Pre-issue failures (version probe, idempotent self-report, shell challenge) stay on the
    // 30 s slow tail while visible so a slow sign-in settles without leaving the App; failures at
    // or after `issueLinkCode` stay bounded at the three quick back-offs because each issue is a
    // write on the instance and a check against the account service.
    const scheduleFailureBackoff = (
      retryAfterMs: number | null,
      throttled: boolean,
      allowAutoTimer: boolean,
      tail: boolean,
    ) => {
      if (!fence.isCurrent()) return;
      const inTail = state.autoRetryCount >= BACKOFF_DELAYS_MS.length;
      const baseDelay = inTail
        ? (tail ? TAIL_RETRY_DELAY_MS : BACKOFF_DELAYS_MS[BACKOFF_DELAYS_MS.length - 1])
        : BACKOFF_DELAYS_MS[state.autoRetryCount];
      const fallbackDelay = throttled ? Math.max(baseDelay, DEFAULT_THROTTLE_BACKOFF_MS) : baseDelay;
      const delayMs = retryAfterMs !== null && retryAfterMs > 0 ? retryAfterMs : fallbackDelay;
      state.retryNotBefore = Date.now() + delayMs;
      if (!probeStore.v1Pinned) {
        probeStore.retryNotBefore = Math.max(probeStore.retryNotBefore, state.retryNotBefore);
      }
      if (tail) {
        if (!inTail) state.autoRetryCount += 1;
        armRetryTimer(delayMs);
      } else if (allowAutoTimer && !inTail) {
        state.autoRetryCount += 1;
        armRetryTimer(delayMs);
      }
    };

    const runV1LinkFlow = async (allowAutoTimer: boolean): Promise<void> => {
      if (!fence.isCurrent()) return;
      if (!state.deviceReportedConfirmed) {
        const confirmed = await withDeadline(
          NATIVE_BRIDGE_TIMEOUT_MS,
          fence.signal,
          (reqSignal) => reportNativeDeviceV1(request, reqSignal),
        ).catch(() => false);
        if (!fence.isCurrent()) return;
        if (!confirmed) {
          state.consecutiveLinkChanged = 0;
          scheduleFailureBackoff(null, false, allowAutoTimer, true);
          return;
        }
        state.deviceReportedConfirmed = true;
      }

      while (fence.isCurrent()) {
        if (!hasNativeDeviceLinkV1()) return;
        let rawChallenge: unknown;
        try {
          rawChallenge = await withDeadline(
            NATIVE_BRIDGE_TIMEOUT_MS,
            fence.signal,
            () => nativeDeviceLinkChallenge(),
          );
        } catch (error) {
          if (!fence.isCurrent()) return;
          state.consecutiveLinkChanged = 0;
          const permanent = nonRetryableNativeErrorCode(error);
          if (permanent !== null) {
            state.terminal = permanent;
            return;
          }
          scheduleFailureBackoff(null, false, allowAutoTimer, true);
          return;
        }
        if (!fence.isCurrent()) return;
        const challengeAnswer = parseChallengeAnswer(rawChallenge);
        if (!challengeAnswer) {
          state.consecutiveLinkChanged = 0;
          scheduleFailureBackoff(null, false, allowAutoTimer, true);
          return;
        }
        if (challengeAnswer.state === 'linked') {
          state.consecutiveLinkChanged = 0;
          state.autoRetryCount = 0;
          state.retryNotBefore = 0;
          state.terminal = 'linked';
          setLinkedDeviceId(state, challengeAnswer.device_id);
          return;
        }
        if (challengeAnswer.state === 'unavailable') {
          state.consecutiveLinkChanged = 0;
          scheduleFailureBackoff(null, false, allowAutoTimer, true);
          return;
        }

        const issueResult = await issueLinkCode(
          request,
          challengeAnswer.challenge,
          challengeAnswer.mode,
          fence.signal,
        );
        if (!fence.isCurrent()) return;
        if (issueResult.kind === 'link_exists') {
          state.consecutiveLinkChanged = 0;
          state.terminal = 'link_exists';
          return;
        }
        if (issueResult.kind !== 'code') {
          state.consecutiveLinkChanged = 0;
          scheduleFailureBackoff(issueResult.retryAfterMs, issueResult.throttled, allowAutoTimer, false);
          return;
        }

        if (!fence.isCurrent() || !hasNativeDeviceLinkV1()) return;
        let rawRedeem: unknown;
        try {
          rawRedeem = await withDeadline(
            NATIVE_BRIDGE_TIMEOUT_MS,
            fence.signal,
            () => nativeDeviceLinkRedeem({
              attempt: challengeAnswer.attempt,
              code: issueResult.code,
            }),
          );
        } catch (error) {
          if (!fence.isCurrent()) return;
          state.consecutiveLinkChanged = 0;
          const permanent = nonRetryableNativeErrorCode(error);
          if (permanent !== null) {
            state.terminal = permanent;
            return;
          }
          scheduleFailureBackoff(null, false, allowAutoTimer, false);
          return;
        }
        if (!fence.isCurrent()) return;
        const redeemAnswer = parseRedeemAnswer(rawRedeem);
        if (!redeemAnswer) {
          state.consecutiveLinkChanged = 0;
          scheduleFailureBackoff(null, false, allowAutoTimer, false);
          return;
        }
        if (redeemAnswer.state === 'linked') {
          state.consecutiveLinkChanged = 0;
          state.autoRetryCount = 0;
          state.retryNotBefore = 0;
          state.terminal = 'linked';
          setLinkedDeviceId(state, redeemAnswer.device_id);
          return;
        }
        if (redeemAnswer.state === 'failed' && redeemAnswer.reason === 'link_exists') {
          state.consecutiveLinkChanged = 0;
          state.terminal = 'link_exists';
          return;
        }
        if (redeemAnswer.state === 'failed' && redeemAnswer.reason === 'link_changed') {
          state.consecutiveLinkChanged += 1;
          if (state.consecutiveLinkChanged === 1) {
            // Discard attempt and code, immediately start ONE fresh challenge.
            continue;
          }
          // Second (or subsequent) consecutive link_changed: no immediate retry;
          // end visibly as an ordinary failure under bounded backoff.
          scheduleFailureBackoff(redeemAnswer.retryAfterMs, false, allowAutoTimer, false);
          return;
        }
        state.consecutiveLinkChanged = 0;
        scheduleFailureBackoff(
          redeemAnswer.state === 'failed' ? redeemAnswer.retryAfterMs : null,
          redeemAnswer.state === 'failed' && redeemAnswer.reason === 'throttled',
          allowAutoTimer,
          false,
        );
        return;
      }
    };

    const drive = async (fromReactivation: boolean): Promise<void> => {
      if (!fence.isCurrent()) return;
      if (probeStore.status === 'legacy' && !probeStore.v1Pinned) {
        void reportNativeDevice(request);
        return;
      }
      if (probeStore.v1Pinned) {
        ensureHealthApprovalInstalled();
        if (state.terminal !== null) return;
      }
      if (state.activeAttempt !== null) {
        if (fromReactivation) state.pendingReactivation = true;
        return;
      }
      const remainingMs = state.retryNotBefore - Date.now();
      if (remainingMs > 0) {
        if (!fromReactivation && state.autoRetryPending && retryTimer === null) {
          armRetryTimer(remainingMs);
        }
        return;
      }

      const token = Symbol('device-link-attempt');
      ownActiveAttempt = token;
      state.activeAttempt = token;
      clearRetryTimer();
      state.autoRetryPending = false;
      const allowAutoTimer = !fromReactivation;

      try {
        if (!probeStore.v1Pinned) {
          const probe = await runSharedVersionProbe(probeStore, request, {
            allowRetryIndeterminate: true,
            honorRetryNotBefore: true,
            signal: fence.signal,
          });
          if (!fence.isCurrent()) return;
          if (probe.kind === 'legacy') {
            state.autoRetryCount = 0;
            state.retryNotBefore = 0;
            void reportNativeDevice(request);
            return;
          }
          if (probe.kind === 'indeterminate') {
            // Through all three back-offs, on an answer that carried the sentence: say it once, in the notice bar.
            const exhausted = state.autoRetryCount >= BACKOFF_DELAYS_MS.length;
            scheduleFailureBackoff(probe.retryAfterMs, false, allowAutoTimer, true);
            if (exhausted && probeStore.hintSeen) setRestartHint(probeStore, true);
            return;
          }
          state.autoRetryCount = 0;
          state.retryNotBefore = 0;
          ensureHealthApprovalInstalled();
        } else {
          ensureHealthApprovalInstalled();
        }
        await runV1LinkFlow(allowAutoTimer);
      } finally {
        if (ownActiveAttempt === token) ownActiveAttempt = null;
        if (state.activeAttempt === token) state.activeAttempt = null;
        if (state.pendingReactivation && fence.isCurrent()) {
          state.pendingReactivation = false;
          if (Date.now() >= state.retryNotBefore) {
            void drive(true);
          }
        }
      }
    };

    const onPageHide = () => disposeInner('pagehide');
    const onRemoteAuthRequired = () => disposeInner('auth');
    const onRemoteAuthState = (event: Event) => {
      const nextState = (event as CustomEvent<{ state?: string }>).detail?.state;
      if (nextState === 'login_required' || nextState === 'revoked') {
        disposeInner('auth');
      }
    };
    const onAddressRetired = () => disposeInner('auth');
    const onStorage = (event: StorageEvent) => {
      if (
        (event.key === SIGN_OUT_GENERATION_KEY || event.key === null)
        && readSignOutGeneration() !== capturedSignOutGen
      ) {
        disposeInner('auth');
      }
    };

    const stopSnapshotEpoch = subscribeLocalSnapshotEpoch(() => {
      if (readSignOutGeneration() !== capturedSignOutGen) {
        disposeInner('auth');
      }
    });
    const stopSnapshotPrincipal = subscribeLocalSnapshotPrincipal((next) => {
      if (principal !== null && next !== principal) {
        disposeInner('auth');
      }
    });
    const stopReactivation = onPageReactivated(() => {
      void drive(true);
    });
    const onV1Discovered = () => {
      if (!fence.isCurrent() || state.activeAttempt !== null || state.terminal !== null) return;
      state.autoRetryCount = 0;
      state.retryNotBefore = 0;
      void drive(false);
    };
    probeStore.v1Listeners.add(onV1Discovered);

    window.addEventListener('pagehide', onPageHide);
    window.addEventListener(REMOTE_AUTH_REQUIRED_EVENT, onRemoteAuthRequired);
    window.addEventListener(REMOTE_AUTH_STATE_EVENT, onRemoteAuthState);
    window.addEventListener(ADDRESS_RETIRED_EVENT, onAddressRetired);
    window.addEventListener('storage', onStorage);

    function disposeInner(reason: 'unmount' | 'pagehide' | 'auth'): void {
      if (disposed) return;
      disposed = true;
      clearRetryTimer();
      if (ownActiveAttempt !== null && state.activeAttempt === ownActiveAttempt) {
        state.activeAttempt = null;
      }
      ownActiveAttempt = null;
      controller.abort();
      if (removeHealthApproval) {
        removeHealthApproval();
        removeHealthApproval = null;
      }
      stopReactivation();
      probeStore.v1Listeners.delete(onV1Discovered);
      stopSnapshotEpoch();
      stopSnapshotPrincipal();
      window.removeEventListener('pagehide', onPageHide);
      window.removeEventListener(REMOTE_AUTH_REQUIRED_EVENT, onRemoteAuthRequired);
      window.removeEventListener(REMOTE_AUTH_STATE_EVENT, onRemoteAuthState);
      window.removeEventListener(ADDRESS_RETIRED_EVENT, onAddressRetired);
      window.removeEventListener('storage', onStorage);
      if (reason === 'pagehide') {
        suspendedForBfcache = true;
        resetAttemptState(state, probeStore);
      } else if (reason === 'auth') {
        endedByAuth = true;
        suspendedForBfcache = false;
        resetAttemptState(state, probeStore);
      }
    }

    // If v1 was already pinned earlier in this document (e.g., before an AppShell remount
    // or a back-forward cache restore), restore the Health approval bridge immediately.
    if (probeStore.v1Pinned) {
      ensureHealthApprovalInstalled();
    }
    void drive(false);

    return disposeInner;
  };

  const onPageShow = (event: PageTransitionEvent) => {
    if (!event.persisted || unmounted || endedByAuth || !suspendedForBfcache) return;
    if (readSignOutGeneration() !== capturedOuterSignOutGen) {
      endedByAuth = true;
      suspendedForBfcache = false;
      return;
    }
    if (!hasNativeDeviceLinkV1() || !isEligiblePrimaryWorkbenchPath()) return;
    suspendedForBfcache = false;
    disposeActive = startInnerSession();
  };

  window.addEventListener('pageshow', onPageShow);
  disposeActive = startInnerSession();

  return () => {
    unmounted = true;
    suspendedForBfcache = false;
    window.removeEventListener('pageshow', onPageShow);
    disposeActive?.('unmount');
    disposeActive = null;
  };
}
