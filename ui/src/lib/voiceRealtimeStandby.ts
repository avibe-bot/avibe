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

export type VoiceRealtimeStandbyLease = {
  connection: AvibeWebSocketConnection;
  alreadyOpen: boolean;
  openedAt: number;
};

type StandbyOpener = (
  path: string,
  protocol: string,
  signal?: AbortSignal,
) => Promise<AvibeWebSocketConnection>;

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
let activeVoiceSessions = 0;
let lastFailureAt = 0;
let lastNudgeAt = 0;
let opener: StandbyOpener = openAvibeWebSocket;
let detachGlobalListeners: (() => void) | null = null;
const memoryLastUsedByPrincipal = new Map<string, number>();

const storageKeyForPrincipal = (principal: string | null): string => (
  `${RECENT_VOICE_STORAGE_PREFIX}${principal ?? 'default'}`
);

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
  if (!standby) return;
  clearStandbyState(standby, reason);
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
  if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', onVisibility);
  }
  if (typeof window !== 'undefined') {
    window.addEventListener('pagehide', onPageHide);
    window.addEventListener('pageshow', onPageShow);
    window.addEventListener('offline', onOffline);
    window.addEventListener('online', onOnline);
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
  /** Allow warming on an explicit voice press even before first recorded voice take. */
  ignoreRecent?: boolean;
};

/**
 * Opens at most one idle standby WebSocket to `/api/cloud/voice/realtime?standby=1`
 * when eligible. Never opens a microphone, never records, never sends audio, and
 * never auto-renews when the 85 s idle timer closes it.
 */
export function warmVoiceRealtimeStandby(options?: WarmStandbyOptions): boolean {
  if (typeof opener !== 'function') return false;
  if (standby) return false;
  if (activeVoiceSessions > 0) return false;
  if (!options?.allowWithoutChatSurface && chatSurfaceCount <= 0) return false;
  if (!isForegroundVisible() || !isOnline()) return false;
  if (voiceConsentForPress() !== 'granted') return false;
  if (!desktopVoiceLock.allowed()) return false;
  if (!options?.ignoreRecent && !hasRecentVoiceUse()) return false;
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
    opening = Promise.resolve(opener(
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
      const onClosedOrError = (event: Event) => {
        if (entry.taken) return;
        const isNormalClose = event.type === 'close' && (event as CloseEvent).code === 1000;
        if (!isNormalClose && standby === entry) {
          lastFailureAt = Date.now();
        }
        clearStandbyState(entry, 'standby_ended');
        releaseGlobalListenersIfUnused();
      };
      const onOpen = () => {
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
 * Closes the standby socket immediately once the last chat surface unmounts.
 */
export function retainVoiceRealtimeStandbySurface(): { nudge: () => void; release: () => void } {
  chatSurfaceCount += 1;
  ensureGlobalListeners();
  warmVoiceRealtimeStandby();
  let released = false;
  return {
    nudge: () => {
      if (released || standby) return;
      const now = Date.now();
      if (now - lastNudgeAt < VOICE_STANDBY_NUDGE_COOLDOWN_MS) return;
      lastNudgeAt = now;
      warmVoiceRealtimeStandby();
    },
    release: () => {
      if (released) return;
      released = true;
      chatSurfaceCount = Math.max(0, chatSurfaceCount - 1);
      if (chatSurfaceCount === 0) {
        closeVoiceRealtimeStandby('standby_leave');
        releaseGlobalListenersIfUnused();
      }
    },
  };
}

/** Marks a live voice dictation active so no parallel standby socket opens during speech. */
export function noteVoiceSessionActive(): void {
  activeVoiceSessions += 1;
  noteVoiceUsed();
}

/** Marks a live voice dictation ended and warms one fresh standby socket for consecutive takes. */
export function noteVoiceSessionEnded(): void {
  activeVoiceSessions = Math.max(0, activeVoiceSessions - 1);
  if (activeVoiceSessions === 0 && chatSurfaceCount > 0) {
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

export function setVoiceRealtimeStandbyOpenerForTests(next: StandbyOpener | null): void {
  opener = next ?? openAvibeWebSocket;
}

export function resetVoiceRealtimeStandbyForTests(): void {
  closeVoiceRealtimeStandby('test_reset');
  chatSurfaceCount = 0;
  activeVoiceSessions = 0;
  lastFailureAt = 0;
  lastNudgeAt = 0;
  opener = openAvibeWebSocket;
  memoryLastUsedByPrincipal.clear();
  detachGlobalListeners?.();
}

export function readVoiceRealtimeStandbyDebugForTests(): {
  hasStandby: boolean;
  readyState: number | null;
  chatSurfaceCount: number;
  activeVoiceSessions: number;
} {
  return {
    hasStandby: standby !== null,
    readyState: standby?.connection?.socket.readyState ?? null,
    chatSurfaceCount,
    activeVoiceSessions,
  };
}
