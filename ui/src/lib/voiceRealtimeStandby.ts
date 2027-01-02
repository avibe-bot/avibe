import { openAvibeWebSocket, type AvibeWebSocketConnection } from './avibeFetch';
import { desktopVoiceLock } from './desktopVoiceLock';
import { getLocalSnapshotPrincipal, subscribeLocalSnapshotPrincipal } from './localSnapshots';
import { subscribeVoiceConsent, voiceConsentForPress } from './voiceConsent';
import { VOICE_REALTIME_PATH, VOICE_REALTIME_PROTOCOL } from './voiceRealtimeProtocol';

export const VOICE_REALTIME_STANDBY_PATH = `${VOICE_REALTIME_PATH}?standby=1`;
// Close slightly ahead of avibe.bot's 90 s standby timeout so a press never races
// a closing socket; never auto-renews while idle.
export const VOICE_STANDBY_IDLE_MS = 85_000;
export const VOICE_STANDBY_RECENT_WINDOW_MS = 7 * 24 * 60 * 60 * 1_000;
export const VOICE_STANDBY_ERROR_COOLDOWN_MS = 10_000;
export const VOICE_STANDBY_NUDGE_COOLDOWN_MS = 15_000;

const RECENT_VOICE_STORAGE_PREFIX = 'avibe:voice-last-used:';
const STANDBY_NUDGE_STORAGE_PREFIX = 'avibe:voice-standby-nudge:';

export type VoiceRealtimeStandbyLease = {
  connection: AvibeWebSocketConnection;
  alreadyOpen: boolean;
  openedAt: number;
};

type StandbyState = {
  id: number;
  principal: string | null;
  abortController: AbortController;
  connection: AvibeWebSocketConnection | null;
  openedAt: number;
  idleTimer: ReturnType<typeof setTimeout> | null;
  cleanupSocketListeners: (() => void) | null;
  taken: boolean;
};

let nextStandbyId = 1;
let standby: StandbyState | null = null;
let chatSurfaceCount = 0;
let releaseCloseTimer: ReturnType<typeof setTimeout> | null = null;
let activeVoiceSessions = 0;
let lastFailureAt = 0;
let lastNudgeAt = 0;
let detachGlobalListeners: (() => void) | null = null;
const memoryLastUsedByPrincipal = new Map<string, number>();

const clearReleaseCloseTimer = (): void => {
  if (releaseCloseTimer !== null) {
    globalThis.clearTimeout(releaseCloseTimer);
    releaseCloseTimer = null;
  }
};

const storageKeyForPrincipal = (principal: string | null): string => (
  `${RECENT_VOICE_STORAGE_PREFIX}${principal ?? 'default'}`
);

const nudgeStorageKeyForPrincipal = (principal: string | null): string => (
  `${STANDBY_NUDGE_STORAGE_PREFIX}${principal ?? 'default'}`
);

const readLastNudgeAt = (): number => {
  let latest = lastNudgeAt;
  try {
    if (typeof window !== 'undefined' && window.localStorage) {
      const raw = window.localStorage.getItem(nudgeStorageKeyForPrincipal(getLocalSnapshotPrincipal()));
      if (raw) {
        const parsed = Number(raw);
        if (Number.isFinite(parsed) && parsed > latest) latest = parsed;
      }
    }
  } catch {
    // Private browsing or blocked storage falls back to in-memory cooldown.
  }
  return latest;
};

const noteNudgeAt = (now: number): void => {
  lastNudgeAt = now;
  try {
    if (typeof window !== 'undefined' && window.localStorage) {
      window.localStorage.setItem(nudgeStorageKeyForPrincipal(getLocalSnapshotPrincipal()), String(now));
    }
  } catch {
    // Best-effort cross-tab cooldown persistence only.
  }
};

const nudgeVoiceRealtimeStandby = (): void => {
  if (standby || activeVoiceSessions > 0 || chatSurfaceCount <= 0) return;
  const now = Date.now();
  if (now - readLastNudgeAt() < VOICE_STANDBY_NUDGE_COOLDOWN_MS) return;
  if (warmVoiceRealtimeStandby()) noteNudgeAt(now);
};

const readLastVoiceUsedAt = (): number | null => {
  const principal = getLocalSnapshotPrincipal();
  const key = storageKeyForPrincipal(principal);
  const inMemory = memoryLastUsedByPrincipal.get(key);
  try {
    if (typeof window !== 'undefined' && window.localStorage) {
      const raw = window.localStorage.getItem(key);
      if (raw) {
        const parsed = Number(raw);
        if (Number.isFinite(parsed) && parsed > 0) {
          return inMemory !== undefined ? Math.max(inMemory, parsed) : parsed;
        }
      }
    }
  } catch {
    // Private browsing or blocked storage falls back to in-memory recency.
  }
  return inMemory ?? null;
};

/** Records that this reader actually used voice input now (used to decide standby eligibility
 *  automatically for the next 7 days without adding any setting or switch). */
export function noteVoiceUsed(now = Date.now()): void {
  const key = storageKeyForPrincipal(getLocalSnapshotPrincipal());
  memoryLastUsedByPrincipal.set(key, now);
  try {
    if (typeof window !== 'undefined' && window.localStorage) {
      window.localStorage.setItem(key, String(now));
    }
  } catch {
    // Best-effort persistence only.
  }
}

export function hasRecentVoiceUse(now = Date.now()): boolean {
  const last = readLastVoiceUsedAt();
  return last !== null && now - last <= VOICE_STANDBY_RECENT_WINDOW_MS;
}

const isForegroundVisible = (): boolean => (
  typeof document === 'undefined' || document.visibilityState === 'visible'
);

const isOnline = (): boolean => (
  typeof navigator === 'undefined' || navigator.onLine !== false
);

const clearStandbyState = (entry: StandbyState, closeReason?: string): void => {
  if (entry.idleTimer != null) {
    globalThis.clearTimeout(entry.idleTimer);
    entry.idleTimer = null;
  }
  entry.cleanupSocketListeners?.();
  entry.cleanupSocketListeners = null;
  if (standby === entry) standby = null;
  if (!entry.taken) {
    entry.abortController.abort();
    const socket = entry.connection?.socket;
    if (socket && socket.readyState !== WebSocket.CLOSED && socket.readyState !== WebSocket.CLOSING) {
      try {
        socket.close(1000, closeReason ?? 'standby_closed');
      } catch {
        // Closing an already-closing socket is a no-op.
      }
    }
  }
};

export function closeVoiceRealtimeStandby(reason = 'standby_closed'): void {
  if (!standby) {
    if (chatSurfaceCount === 0) {
      clearReleaseCloseTimer();
      releaseGlobalListenersIfUnused();
    }
    return;
  }
  clearStandbyState(standby, reason);
  if (chatSurfaceCount === 0) {
    clearReleaseCloseTimer();
    releaseGlobalListenersIfUnused();
  }
}

const ensureGlobalListeners = (): void => {
  if (detachGlobalListeners) return;
  const onVisibility = () => {
    if (document.visibilityState === 'visible') {
      warmVoiceRealtimeStandby();
    } else {
      closeVoiceRealtimeStandby('standby_hidden');
    }
  };
  const onPageHide = () => closeVoiceRealtimeStandby('standby_hidden');
  const onPageShow = () => warmVoiceRealtimeStandby();
  const onOffline = () => closeVoiceRealtimeStandby('standby_offline');
  const onOnline = () => {
    lastFailureAt = 0;
    warmVoiceRealtimeStandby();
  };
  // Only hardware human gestures on a mounted chat page re-warm an expired standby socket;
  // deliberately omit DOM `scroll` so programmatic auto-scroll while an Agent streams never
  // keeps opening sockets in an unattended room.
  const onHumanActivity = () => nudgeVoiceRealtimeStandby();
  const passiveCapture: AddEventListenerOptions = { passive: true, capture: true };
  if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', onVisibility);
  }
  if (typeof window !== 'undefined') {
    window.addEventListener('pagehide', onPageHide);
    window.addEventListener('pageshow', onPageShow);
    window.addEventListener('offline', onOffline);
    window.addEventListener('online', onOnline);
    window.addEventListener('pointerdown', onHumanActivity, passiveCapture);
    window.addEventListener('keydown', onHumanActivity, passiveCapture);
    window.addEventListener('wheel', onHumanActivity, passiveCapture);
    window.addEventListener('touchmove', onHumanActivity, passiveCapture);
  }
  const offConsent = subscribeVoiceConsent(() => {
    if (voiceConsentForPress() !== 'granted') {
      closeVoiceRealtimeStandby('standby_consent');
    } else if (chatSurfaceCount > 0) {
      warmVoiceRealtimeStandby();
    }
  });
  const offPrincipal = subscribeLocalSnapshotPrincipal(() => {
    closeVoiceRealtimeStandby('standby_principal');
  });
  const offLock = desktopVoiceLock.onInvalidate(() => {
    closeVoiceRealtimeStandby('standby_locked');
  });
  detachGlobalListeners = () => {
    if (typeof document !== 'undefined') {
      document.removeEventListener('visibilitychange', onVisibility);
    }
    if (typeof window !== 'undefined') {
      window.removeEventListener('pagehide', onPageHide);
      window.removeEventListener('pageshow', onPageShow);
      window.removeEventListener('offline', onOffline);
      window.removeEventListener('online', onOnline);
      window.removeEventListener('pointerdown', onHumanActivity, passiveCapture);
      window.removeEventListener('keydown', onHumanActivity, passiveCapture);
      window.removeEventListener('wheel', onHumanActivity, passiveCapture);
      window.removeEventListener('touchmove', onHumanActivity, passiveCapture);
    }
    offConsent();
    offPrincipal();
    offLock();
    detachGlobalListeners = null;
  };
};

const releaseGlobalListenersIfUnused = (): void => {
  if (chatSurfaceCount > 0 || standby !== null) return;
  detachGlobalListeners?.();
};

export type WarmStandbyOptions = {
  /** Allow warming from a press gesture outside a mounted chat composer (e.g., Bot strip hold). */
  allowWithoutChatSurface?: boolean;
};

/**
 * Opens at most one idle standby WebSocket to `/api/cloud/voice/realtime?standby=1`
 * when eligible. Never opens a microphone, never records, never sends audio, and
 * never auto-renews when the 85 s idle timer closes it.
 */
export function warmVoiceRealtimeStandby(options?: WarmStandbyOptions): boolean {
  if (typeof openAvibeWebSocket !== 'function') return false;
  if (standby) return false;
  if (activeVoiceSessions > 0) return false;
  if (!options?.allowWithoutChatSurface && chatSurfaceCount <= 0) return false;
  if (!isForegroundVisible() || !isOnline()) return false;
  if (voiceConsentForPress() !== 'granted') return false;
  if (!desktopVoiceLock.allowed()) return false;
  if (!hasRecentVoiceUse()) return false;
  const now = Date.now();
  if (lastFailureAt > 0 && now - lastFailureAt < VOICE_STANDBY_ERROR_COOLDOWN_MS) return false;

  ensureGlobalListeners();
  const entry: StandbyState = {
    id: nextStandbyId++,
    principal: getLocalSnapshotPrincipal(),
    abortController: new AbortController(),
    connection: null,
    openedAt: now,
    idleTimer: null,
    cleanupSocketListeners: null,
    taken: false,
  };
  standby = entry;
  entry.idleTimer = globalThis.setTimeout(() => {
    clearStandbyState(entry, 'standby_idle');
    releaseGlobalListenersIfUnused();
  }, VOICE_STANDBY_IDLE_MS);

  let opening: Promise<AvibeWebSocketConnection>;
  try {
    opening = Promise.resolve(openAvibeWebSocket(
      VOICE_REALTIME_STANDBY_PATH,
      VOICE_REALTIME_PROTOCOL,
      entry.abortController.signal,
    ));
  } catch {
    lastFailureAt = Date.now();
    clearStandbyState(entry, 'standby_failed');
    releaseGlobalListenersIfUnused();
    return false;
  }
  void opening.then(
    (connection) => {
      if (standby !== entry || entry.taken || entry.abortController.signal.aborted) {
        if (!entry.taken) {
          try {
            connection.socket.close(1000, 'standby_stale');
          } catch {
            // Ignore already-closed sockets.
          }
        }
        return;
      }
      if (
        !isForegroundVisible()
        || voiceConsentForPress() !== 'granted'
        || !desktopVoiceLock.allowed()
        || entry.principal !== getLocalSnapshotPrincipal()
        || activeVoiceSessions > 0
      ) {
        entry.connection = connection;
        clearStandbyState(entry, 'standby_ineligible');
        releaseGlobalListenersIfUnused();
        return;
      }
      entry.connection = connection;
      const { socket } = connection;
      let wsOpened = socket.readyState === WebSocket.OPEN;
      const onClosedOrError = (event: Event) => {
        if (entry.taken) return;
        const closeEvent = event.type === 'close' ? (event as CloseEvent) : null;
        const isNormalClose = closeEvent !== null && closeEvent.code === 1000;
        if (closeEvent?.reason === 'standby_superseded') {
          noteNudgeAt(Date.now());
        }
        if (!isNormalClose && standby === entry) {
          lastFailureAt = Date.now();
          if (!wsOpened) connection.invalidate?.();
        }
        clearStandbyState(entry, 'standby_ended');
        releaseGlobalListenersIfUnused();
      };
      const onOpen = () => {
        wsOpened = true;
        if (standby === entry) entry.openedAt = Date.now();
      };
      socket.addEventListener('open', onOpen);
      socket.addEventListener('close', onClosedOrError);
      socket.addEventListener('error', onClosedOrError);
      entry.cleanupSocketListeners = () => {
        socket.removeEventListener('open', onOpen);
        socket.removeEventListener('close', onClosedOrError);
        socket.removeEventListener('error', onClosedOrError);
      };
      if (socket.readyState === WebSocket.CLOSED || socket.readyState === WebSocket.CLOSING) {
        onClosedOrError(new Event('close'));
      }
    },
    () => {
      if (standby !== entry || entry.taken) return;
      lastFailureAt = Date.now();
      clearStandbyState(entry, 'standby_failed');
      releaseGlobalListenersIfUnused();
    },
  );
  return true;
}

/**
 * Retains the chat-surface presence needed for automatic standby warming.
 * Defers leave-close by one tick so switching between two chats keeps the warm socket alive,
 * while background, lock, consent revocation, offline, and principal switches still close immediately.
 */
export function retainVoiceRealtimeStandbySurface(): { nudge: () => void; release: () => void } {
  clearReleaseCloseTimer();
  chatSurfaceCount += 1;
  ensureGlobalListeners();
  warmVoiceRealtimeStandby();
  let released = false;
  return {
    nudge: () => {
      if (released) return;
      nudgeVoiceRealtimeStandby();
    },
    release: () => {
      if (released) return;
      released = true;
      chatSurfaceCount = Math.max(0, chatSurfaceCount - 1);
      if (chatSurfaceCount === 0 && releaseCloseTimer === null) {
        releaseCloseTimer = globalThis.setTimeout(() => {
          releaseCloseTimer = null;
          if (chatSurfaceCount === 0) {
            closeVoiceRealtimeStandby('standby_leave');
            releaseGlobalListenersIfUnused();
          }
        }, 0);
      }
    },
  };
}

/** Marks a live voice dictation active so no parallel standby socket opens during speech. */
export function noteVoiceSessionActive(): void {
  activeVoiceSessions += 1;
  noteVoiceUsed();
}

/** Marks a live voice dictation ended; re-warms one fresh standby socket for consecutive takes
 *  unless `rewarm` is false (e.g., after a terminal quota/network error). */
export function noteVoiceSessionEnded(rewarm = true): void {
  activeVoiceSessions = Math.max(0, activeVoiceSessions - 1);
  if (rewarm && activeVoiceSessions === 0 && chatSurfaceCount > 0) {
    lastFailureAt = 0;
    warmVoiceRealtimeStandby();
  }
}

/**
 * Consumes the currently warm (OPEN or CONNECTING) standby socket, detaching its
 * idle timer and standby listeners so `VoiceRealtimeSession` takes full ownership.
 */
export function takeVoiceRealtimeStandbySocket(): VoiceRealtimeStandbyLease | null {
  const entry = standby;
  if (!entry || entry.taken) return null;
  if (
    !entry.connection
    || entry.principal !== getLocalSnapshotPrincipal()
    || voiceConsentForPress() !== 'granted'
    || !desktopVoiceLock.allowed()
  ) {
    return null;
  }
  const { socket } = entry.connection;
  if (socket.readyState !== WebSocket.OPEN && socket.readyState !== WebSocket.CONNECTING) {
    clearStandbyState(entry, 'standby_stale');
    releaseGlobalListenersIfUnused();
    return null;
  }
  entry.taken = true;
  if (entry.idleTimer != null) {
    globalThis.clearTimeout(entry.idleTimer);
    entry.idleTimer = null;
  }
  entry.cleanupSocketListeners?.();
  entry.cleanupSocketListeners = null;
  standby = null;
  return {
    connection: entry.connection,
    alreadyOpen: socket.readyState === WebSocket.OPEN,
    openedAt: entry.openedAt,
  };
}
