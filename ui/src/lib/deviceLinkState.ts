import { apiFetch, withApiDeadline } from './apiFetch';
import { hasNativeDeviceLinkV1 } from './native';

export const BACKOFF_DELAYS_MS = [2_000, 5_000, 15_000] as const;
const BROWSER_VERSION_DEADLINE_MS = 10_000;

export type DeviceLinkRequestFn = (input: string, init?: RequestInit) => Promise<Response>;

export type DeviceChannelVersionStatus = 'pending' | 'v1' | 'legacy' | 'indeterminate';

export type DeviceChannelRestartHint = { readonly en: string; readonly zh: string; readonly key?: string };

export type VersionProbeResult =
  | { kind: 'v1' }
  | { kind: 'legacy' }
  | { kind: 'indeterminate'; retryAfterMs: number | null; switched?: boolean; restartHint?: DeviceChannelRestartHint };

export type VersionProbeStore = {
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
  /** The instance's restart sentence from the last answered `device_channel: 0` probe, if any. */
  hintSeen: DeviceChannelRestartHint | null;
  /** Shown to the person: the link failed through all three back-offs on an answer that carried the sentence. */
  restartHint: DeviceChannelRestartHint | null;
  /** Subscribers of `restartHint` alone (they never arm the probe's retry timer). */
  hintListeners: Set<() => void>;
  /** Subscribers notified when `status` changes. */
  listeners: Set<() => void>;
  /** Active link-session owners notified when `v1Pinned` transitions from false to true. */
  v1Listeners: Set<() => void>;
  /** Monotonic sequence for browser-tab `/api/version` reads so stale slow answers cannot overwrite newer ones. */
  browserVersionSeq: number;
  /** Highest browser-tab `/api/version` sequence applied so far. */
  browserVersionAppliedSeq: number;
  /** Bounded automatic re-reads consumed after a hint-less `device_channel: 0` answer in a browser tab. */
  browserRetryCount: number;
  /** Scheduled re-read timer for the browser-tab `device_channel: 0` (no hint) backoff sequence. */
  browserRetryTimer: ReturnType<typeof setTimeout> | null;
  /** Whether a browser-tab backoff re-read is paused until the document becomes visible. */
  browserRetryPendingWhenVisible: boolean;
  /** Active `visibilitychange` listener pausing/resuming browser-tab backoff re-reads. */
  browserRetryVisibilityCleanup: (() => void) | null;
  /** Abort controller for an active browser-tab backoff re-read. */
  browserRetryController: AbortController | null;
  /** Payload object identities already applied to the browser-tab observer (ignores cached re-deliveries). */
  appliedBrowserVersionPayloads: WeakSet<object>;
  /** Drops the API client's `/api/version` read cache after an uncached network read is applied. */
  browserVersionCacheDropper: (() => void) | null;
};

export type DocumentLinkState = {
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

export function probeStoreFor(key: object): VersionProbeStore {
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
      hintSeen: null,
      restartHint: null,
      hintListeners: new Set(),
      listeners: new Set(),
      v1Listeners: new Set(),
      browserVersionSeq: 0,
      browserVersionAppliedSeq: 0,
      browserRetryCount: 0,
      browserRetryTimer: null,
      browserRetryPendingWhenVisible: false,
      browserRetryVisibilityCleanup: null,
      browserRetryController: null,
      appliedBrowserVersionPayloads: new WeakSet(),
      browserVersionCacheDropper: null,
    };
    probeStores.set(key, store);
  }
  return store;
}

export function clearStoreRetryTimer(store: VersionProbeStore): void {
  if (store.retryTimer !== null) {
    clearTimeout(store.retryTimer);
    store.retryTimer = null;
  }
}

export function currentProbeStore(): VersionProbeStore {
  const key = typeof window !== 'undefined' && window.avibeNative
    ? window.avibeNative
    : browserProbeKey;
  return probeStoreFor(key);
}

function sameRestartHint(
  a: DeviceChannelRestartHint | null,
  b: DeviceChannelRestartHint | null,
): boolean {
  if (a === b) return true;
  return a !== null && b !== null && a.en === b.en && a.zh === b.zh && a.key === b.key;
}

export function setRestartHint(store: VersionProbeStore, next: DeviceChannelRestartHint | null): void {
  if (sameRestartHint(store.restartHint, next)) return;
  store.restartHint = next;
  for (const listener of [...store.hintListeners]) listener();
}

/**
 * Only the instance's own restart sentence is a reason to say anything: a bare `device_channel: 0`,
 * which a starting/migrating home or a non-restart wait also answers, is not.
 */
export function extractRestartSentence(body: unknown): DeviceChannelRestartHint | null {
  if (typeof body !== 'object' || body === null || Array.isArray(body)) return null;
  const hint = (body as Record<string, unknown>).hint;
  if (
    typeof hint === 'object' && hint !== null && !Array.isArray(hint)
    && typeof (hint as Record<string, unknown>).en === 'string'
    && typeof (hint as Record<string, unknown>).zh === 'string'
  ) {
    const en = ((hint as Record<string, unknown>).en as string).trim();
    const zh = ((hint as Record<string, unknown>).zh as string).trim();
    if (en.length > 0 && zh.length > 0) {
      const rawKey = (hint as Record<string, unknown>).key;
      const key = typeof rawKey === 'string' && rawKey.trim().length > 0 ? rawKey.trim() : undefined;
      return key ? { en, zh, key } : { en, zh };
    }
  }
  return null;
}

function isBrowserDocumentVisible(): boolean {
  return typeof document === 'undefined' || document.visibilityState === 'visible';
}

function clearBrowserRetryTimerOnly(store: VersionProbeStore): void {
  if (store.browserRetryTimer !== null) {
    clearTimeout(store.browserRetryTimer);
    store.browserRetryTimer = null;
  }
}

export function clearBrowserHintRetry(store: VersionProbeStore): void {
  clearBrowserRetryTimerOnly(store);
  store.browserRetryPendingWhenVisible = false;
  if (store.browserRetryVisibilityCleanup) {
    store.browserRetryVisibilityCleanup();
    store.browserRetryVisibilityCleanup = null;
  }
  store.browserRetryController?.abort();
  store.browserRetryController = null;
  store.browserRetryCount = 0;
}

function ensureBrowserRetryVisibilityListener(store: VersionProbeStore): void {
  if (typeof document === 'undefined' || store.browserRetryVisibilityCleanup) return;
  const onVisibility = () => {
    if (hasNativeDeviceLinkV1()) {
      clearBrowserHintRetry(store);
      return;
    }
    if (document.visibilityState !== 'visible') {
      if (store.browserRetryTimer !== null) {
        clearBrowserRetryTimerOnly(store);
        store.browserRetryPendingWhenVisible = true;
      }
      return;
    }
    if (store.browserRetryPendingWhenVisible && store.browserRetryTimer === null) {
      store.browserRetryPendingWhenVisible = false;
      scheduleNextBrowserHintRetry(store);
    }
  };
  document.addEventListener('visibilitychange', onVisibility);
  store.browserRetryVisibilityCleanup = () => {
    document.removeEventListener('visibilitychange', onVisibility);
  };
}

function scheduleNextBrowserHintRetry(store: VersionProbeStore): void {
  if (hasNativeDeviceLinkV1()) return;
  if (store.browserRetryCount >= BACKOFF_DELAYS_MS.length) {
    clearBrowserRetryTimerOnly(store);
    store.browserRetryPendingWhenVisible = false;
    if (store.browserRetryVisibilityCleanup) {
      store.browserRetryVisibilityCleanup();
      store.browserRetryVisibilityCleanup = null;
    }
    return;
  }
  if (store.browserRetryTimer !== null) return;
  ensureBrowserRetryVisibilityListener(store);
  if (!isBrowserDocumentVisible()) {
    store.browserRetryPendingWhenVisible = true;
    return;
  }
  const delayMs = BACKOFF_DELAYS_MS[store.browserRetryCount];
  store.browserRetryTimer = setTimeout(() => {
    store.browserRetryTimer = null;
    if (hasNativeDeviceLinkV1()) {
      clearBrowserHintRetry(store);
      return;
    }
    if (!isBrowserDocumentVisible()) {
      store.browserRetryPendingWhenVisible = true;
      return;
    }
    store.browserRetryCount += 1;
    const seq = ++store.browserVersionSeq;
    const controller = new AbortController();
    store.browserRetryController?.abort();
    store.browserRetryController = controller;
    void fetchBrowserVersionPayload(controller.signal)
      .then((payload) => {
        if (controller.signal.aborted) return;
        if (payload) {
          observeBrowserVersionRestartHint(payload, seq, { dropCache: true });
        } else if (seq >= store.browserVersionAppliedSeq && store.browserRetryCount < BACKOFF_DELAYS_MS.length) {
          scheduleNextBrowserHintRetry(store);
        }
      })
      .catch(() => {
        if (controller.signal.aborted) return;
        if (seq >= store.browserVersionAppliedSeq && store.browserRetryCount < BACKOFF_DELAYS_MS.length) {
          scheduleNextBrowserHintRetry(store);
        }
      })
      .finally(() => {
        if (store.browserRetryController === controller) {
          store.browserRetryController = null;
        }
      });
  }, delayMs);
}

async function fetchBrowserVersionPayload(signal?: AbortSignal): Promise<Record<string, unknown> | null> {
  return withApiDeadline(BROWSER_VERSION_DEADLINE_MS, signal, async (reqSignal) => {
    const res = await apiFetch('/api/version', { cache: 'no-store', signal: reqSignal, unanswered: 'fail' });
    if (!res.ok) return null;
    const payload: unknown = await res.json();
    if (typeof payload !== 'object' || payload === null || Array.isArray(payload)) return null;
    if (typeof (payload as { current?: unknown }).current !== 'string') return null;
    return payload as Record<string, unknown>;
  });
}

/** Registers the API client's `/api/version` cache invalidator for applied uncached reads. */
export function registerBrowserVersionCacheDropper(dropper: () => void): void {
  currentProbeStore().browserVersionCacheDropper = dropper;
}

/**
 * Issues a monotonic sequence number for a browser-tab `/api/version` read so out-of-order
 * responses cannot overwrite newer ones. Does NOT cancel an active backoff schedule or reset
 * its retry count: only a known answer (`device_channel === 1`, absent, or a valid hint) does.
 */
export function beginBrowserVersionRead(): number {
  if (hasNativeDeviceLinkV1()) return 0;
  const store = currentProbeStore();
  return ++store.browserVersionSeq;
}

/**
 * Updates the shared restart notice from a browser tab's or Desktop app's `/api/version` read.
 * Inert when the iPhone App's native device-link bridge is present, so the device-link probe
 * (with its three back-offs) remains the sole writer there.
 *
 * Three answers, three meanings:
 * - `device_channel === 0` with a valid hint: light or replace with that sentence, cancel retries.
 * - `device_channel === 0` without a valid hint: not known yet (service may still be starting) —
 *   keep whatever is shown and re-read on `BACKOFF_DELAYS_MS` (2 s, 5 s, 15 s; paused while hidden;
 *   at most 3 re-reads per not-known episode).
 * - `device_channel === 1` (or absent on an older instance): well — clear notice and cancel retries.
 *
 * Cached re-deliveries of an already-applied payload object are ignored by identity, and any
 * uncached network read drops the `/api/version` read cache once applied.
 */
export function observeBrowserVersionRestartHint(
  body: unknown,
  seq?: number,
  options?: { dropCache?: boolean; onApplied?: () => void },
): void {
  if (hasNativeDeviceLinkV1()) return;
  const store = currentProbeStore();
  const isObj = typeof body === 'object' && body !== null;
  if (isObj && store.appliedBrowserVersionPayloads.has(body)) return;
  if (isObj) store.appliedBrowserVersionPayloads.add(body);
  if (seq !== undefined) {
    if (seq < store.browserVersionAppliedSeq) return;
    store.browserVersionAppliedSeq = seq;
  }
  if (options?.dropCache) store.browserVersionCacheDropper?.();
  options?.onApplied?.();

  const hint = extractRestartSentence(body);
  if (hint !== null) {
    clearBrowserHintRetry(store);
    setRestartHint(store, hint);
    return;
  }
  const channel = isObj && !Array.isArray(body)
    ? (body as Record<string, unknown>).device_channel
    : undefined;
  if (channel === 0) {
    scheduleNextBrowserHintRetry(store);
    return;
  }
  clearBrowserHintRetry(store);
  setRestartHint(store, null);
}

/**
 * Performs one bounded (10 s deadline) cache-bypassing `/api/version` read on controller-leg
 * reconnect in non-iOS-bridge tabs, unconditionally lighting or clearing the restart notice (and
 * arming the bounded backoff schedule if the service is still in its `device_channel: 0` window).
 */
export async function refreshBrowserRestartHintFromVersion(
  signal?: AbortSignal,
  onApplied?: () => void,
): Promise<void> {
  if (hasNativeDeviceLinkV1()) return;
  clearBrowserHintRetry(currentProbeStore());
  const seq = beginBrowserVersionRead();
  const payload = await fetchBrowserVersionPayload(signal);
  if (signal?.aborted) return;
  if (payload) {
    observeBrowserVersionRestartHint(payload, seq, { dropCache: true, onApplied });
  }
}

/** The one writer outside the link session and `/api/version` reads: a design frame primes the notice with it. */
export function setDeviceChannelRestartHint(next: DeviceChannelRestartHint | null): void {
  setRestartHint(currentProbeStore(), next);
}

export function getDeviceChannelRestartHint(): DeviceChannelRestartHint | null {
  return currentProbeStore().restartHint;
}

export function subscribeDeviceChannelRestartHint(listener: () => void): () => void {
  const store = currentProbeStore();
  store.hintListeners.add(listener);
  return () => {
    store.hintListeners.delete(listener);
  };
}

export function notifyProbeStore(store: VersionProbeStore): void {
  for (const listener of store.listeners) {
    listener();
  }
}

export function resetProbeStore(store: VersionProbeStore): void {
  clearStoreRetryTimer(store);
  clearBrowserHintRetry(store);
  store.browserVersionSeq += 1;
  store.browserVersionAppliedSeq = store.browserVersionSeq;
  store.appliedBrowserVersionPayloads = new WeakSet();
  store.inFlightController?.abort();
  store.inFlightController = null;
  store.inFlight = null;
  store.retryNotBefore = 0;
  store.autoRetryCount = 0;
  store.hintSeen = null;
  setRestartHint(store, null);
  if (!store.v1Pinned && store.status !== 'pending') {
    store.status = 'pending';
    notifyProbeStore(store);
  }
}

export function setLinkedDeviceId(state: DocumentLinkState, next: string | null): void {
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

export function documentLinkStateFor(native: object): DocumentLinkState {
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

export function resetAttemptState(state: DocumentLinkState, probeStore: VersionProbeStore): void {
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

/** True when a stream reconnect should re-probe an already-probed unpinned document. */
export function shouldReprobeDeviceChannelOnStreamReconnect(): boolean {
  const store = currentProbeStore();
  return !store.v1Pinned && store.status !== 'pending';
}
