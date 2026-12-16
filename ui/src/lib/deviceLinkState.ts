import { hasNativeDeviceLinkV1 } from './native';

export type DeviceLinkRequestFn = (input: string, init?: RequestInit) => Promise<Response>;

export type DeviceChannelVersionStatus = 'pending' | 'v1' | 'legacy' | 'indeterminate';

export type DeviceChannelRestartHint = { readonly en: string; readonly zh: string };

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
  return a !== null && b !== null && a.en === b.en && a.zh === b.zh;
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
      return { en, zh };
    }
  }
  return null;
}

/**
 * Updates the shared restart notice from a browser tab's or Desktop app's `/api/version` read.
 * Inert when the iPhone App's native device-link bridge is present, so the device-link probe
 * (with its three back-offs) remains the sole writer there.
 */
export function observeBrowserVersionRestartHint(body: unknown): void {
  if (hasNativeDeviceLinkV1()) return;
  setRestartHint(currentProbeStore(), extractRestartSentence(body));
}

/** True when a non-iOS-bridge tab has a restart notice lit and a stream reconnect should re-read `/api/version` once to clear it. */
export function shouldRefreshBrowserRestartHintOnStreamReconnect(): boolean {
  return !hasNativeDeviceLinkV1() && currentProbeStore().restartHint !== null;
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
