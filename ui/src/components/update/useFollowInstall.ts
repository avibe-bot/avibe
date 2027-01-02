// Keeping the version of the Avibe this page belongs to current: the page reads its own `/api/version`, as a
// browser does, again when its window comes back to the front, and follows an install to its end, whoever
// started it.
import { useCallback, useEffect, useRef, useState } from 'react';
import { useApi, type VersionInfo } from '../../context/ApiContext';
import { reportNativePageReloadReason } from '../../lib/native';
import { useServiceReadiness } from '../../lib/useServiceReadiness';
import { installRunning, normalizeVersion, RECONNECT_LIMIT_MS } from './versions';

export { RECONNECT_LIMIT_MS };

// A standalone Runtime looks its latest release up on every version read, so these stay unhurried.
const FOLLOW_POLL_MS = 3000;
export const WATCH_POLL_MS = 5000;
// Both end by themselves: an install the Runtime never finishes reporting, or a panel that never opened.
export const FOLLOW_LIMIT_MS = 2 * 60 * 60_000;
export const SILENCE_LIMIT_MS = 30 * 60_000;
export const WATCH_LIMIT_MS = 2 * 60_000;
/** Modest foreground idle poll for desktop-managed hosts (reads local status file, never POST check). */
export const MANAGED_IDLE_POLL_MS = 15_000;
/** A read on return or popover open is skipped when the last one is this fresh. */
export const REFRESH_MIN_INTERVAL_MS = 5000;

const RELOADED_FOR = 'avibe:reloaded-for-version';
/** The version this tab's page was reloaded for, read once per page. The Avibe that answers may be yet another one
 *  by the time the new page reads it, and then these are the pages of the one before. */
const reloadedFor = ((): string | null => {
  try {
    const version = sessionStorage.getItem(RELOADED_FOR);
    sessionStorage.removeItem(RELOADED_FOR);
    return version;
  } catch {
    return null;
  }
})();

type InFlightRead = { promise: Promise<VersionInfo>; listeners: number };
const inFlightReads = new WeakMap<object, InFlightRead>();

/** Coalesces concurrent background `/api/version` reads per API client without leaking across unmounts. */
export function useCoalescedVersionRead(): () => Promise<VersionInfo> {
  const api = useApi();
  const active = useRef(new Map<InFlightRead, number>());
  useEffect(() => {
    const entries = active.current;
    return () => {
      for (const [entry, count] of entries) {
        entry.listeners -= count;
        if (entry.listeners <= 0 && inFlightReads.get(api) === entry) {
          inFlightReads.delete(api);
        }
      }
      entries.clear();
    };
  }, [api]);
  return useCallback(() => {
    let entry = inFlightReads.get(api);
    if (!entry) {
      const created: InFlightRead = {
        promise: api.getVersion({ cache: false, background: true }),
        listeners: 0,
      };
      inFlightReads.set(api, created);
      const cleanup = () => {
        if (inFlightReads.get(api) === created) inFlightReads.delete(api);
      };
      void created.promise.then(cleanup, cleanup);
      entry = created;
    }
    entry.listeners += 1;
    active.current.set(entry, (active.current.get(entry) ?? 0) + 1);
    const release = () => {
      const count = active.current.get(entry!) ?? 0;
      if (count <= 0) return;
      if (count === 1) active.current.delete(entry!);
      else active.current.set(entry!, count - 1);
      entry!.listeners -= 1;
      if (entry!.listeners <= 0 && inFlightReads.get(api) === entry) {
        inFlightReads.delete(api);
      }
    };
    return entry.promise.then(
      (fresh) => { release(); return fresh; },
      (error) => { release(); throw error; },
    );
  }, [api]);
}

/** Follows an install on this Avibe from `info` to its end: rereads the version until nothing is running, and
 *  loads the page again once the Runtime answers with a version other than the one it had, since its
 *  interface changed with it.
 *  Every read of the version while an install is followed goes through `receive`, whichever path made it, so
 *  none can show the new version on the old page. */
export function useFollowInstall(info: VersionInfo | null, onRead: (info: VersionInfo) => void, enabled = true): {
  running: boolean;
  timedOut: boolean;
  disconnected: boolean;
  receive: (fresh: VersionInfo) => void;
  resetOutage: () => void;
} {
  const readVersion = useCoalescedVersionRead();
  const { migrating } = useServiceReadiness();
  const migratingRef = useRef(migrating);
  const reconnectControllerRef = useRef<{ pause: () => void; resume: () => void; clear: () => void } | null>(null);
  const managed = info?.managed_by === 'desktop';
  // The install being reported, by what tells it from the next one.
  const reported = enabled && installRunning(info)
    ? info?.install?.started_at
      ?? info?.remote_request?.request_id
      ?? (info?.program_layer?.change === 'changing' ? 'program-layer' : 'install')
    : null;
  // Following one install stops after its limit (or after a bounded outage without an answer);
  // another install is followed afresh.
  const [gaveUp, setGaveUp] = useState<{ id: string; reason: 'limit' | 'outage' } | null>(null);
  const [disconnectedId, setDisconnectedId] = useState<string | null>(null);
  const timedOut = reported !== null && gaveUp?.id === reported;
  const running = reported !== null && !timedOut;
  const disconnected = running && disconnectedId === reported;
  useEffect(() => {
    if (reported === null) return;
    const timer = window.setTimeout(() => setGaveUp({ id: reported, reason: 'limit' }), FOLLOW_LIMIT_MS);
    return () => window.clearTimeout(timer);
  }, [reported]);
  // What the callbacks below read, without being rebuilt on every read.
  const latest = useRef({ info, onRead });
  // The version this page was loaded with, unless `reloadedFor` knows: the first one it read, kept fixed until reload.
  const loaded = useRef<string | null>(null);
  useEffect(() => {
    latest.current = { info, onRead };
    if (loaded.current === null && info) loaded.current = info.current;
  });
  // The version the followed install started from, kept until a read shows it ended.
  const started = useRef<string | null>(null);
  const lastAnswerAtRef = useRef(0);
  const reloadReported = useRef(false);
  useEffect(() => {
    if (running && started.current === null) started.current = latest.current.info?.current ?? null;
  }, [running]);
  const resetOutage = useCallback(() => {
    reconnectControllerRef.current?.clear();
    setDisconnectedId(null);
    setGaveUp((previous) => (previous?.reason === 'outage' ? null : previous));
  }, []);
  const receive = useCallback((fresh: VersionInfo) => {
    // Also when no install was seen on the way: it may have started and ended between two reads.
    const from = reloadedFor ?? started.current ?? loaded.current;
    if (from && normalizeVersion(fresh.current) !== normalizeVersion(from)) {
      if (!reloadReported.current) {
        reloadReported.current = true;
        reportNativePageReloadReason('upgrade_reload');
      }
      try {
        sessionStorage.setItem(RELOADED_FOR, fresh.current);
      } catch {
        // Without it the new page takes the first version it reads as its own.
      }
      window.location.reload();
      return;
    }
    // Ended on the version it started from: nothing changed on this page.
    if (!installRunning(fresh)) started.current = null;
    lastAnswerAtRef.current = Date.now();
    resetOutage();
    latest.current.onRead(fresh);
  }, [resetOutage]);
  useEffect(() => {
    // Yet another version answered the first read: these pages are already the old ones.
    if (reloadedFor !== null && info && normalizeVersion(info.current) !== normalizeVersion(reloadedFor)) receive(info);
  }, [info, receive]);
  useEffect(() => {
    migratingRef.current = migrating;
    if (migrating) reconnectControllerRef.current?.pause();
    else reconnectControllerRef.current?.resume();
  }, [migrating]);
  useEffect(() => {
    if (!running || reported === null) return;
    let stopped = false;
    lastAnswerAtRef.current = Date.now();
    let timer: number | undefined;
    let reconnectTimer: number | undefined;
    let reconnectDeadline: number | undefined;
    // Remaining outage reconnect budget when paused for database migration,
    // or active reconnect window while running.
    let reconnectRemainingMs: number | undefined;
    const clearReconnectTimer = () => {
      if (reconnectTimer !== undefined) {
        window.clearTimeout(reconnectTimer);
        reconnectTimer = undefined;
      }
      reconnectDeadline = undefined;
    };
    const clearReconnect = () => {
      clearReconnectTimer();
      reconnectRemainingMs = undefined;
    };
    const armReconnectTimer = (delayMs: number) => {
      if (stopped || reconnectTimer !== undefined) return;
      reconnectDeadline = Date.now() + delayMs;
      reconnectTimer = window.setTimeout(() => {
        if (stopped) return;
        stopped = true;
        window.clearTimeout(timer);
        clearReconnect();
        setDisconnectedId(null);
        setGaveUp({ id: reported, reason: 'outage' });
      }, delayMs);
    };
    const startReconnect = () => {
      if (reconnectTimer !== undefined) return;
      const limit = managed ? RECONNECT_LIMIT_MS : Math.max(0, SILENCE_LIMIT_MS - (Date.now() - lastAnswerAtRef.current));
      if (migratingRef.current) {
        // Outage started during database migration: hold the full budget until migration ends.
        if (reconnectRemainingMs === undefined) reconnectRemainingMs = limit;
        return;
      }
      const budget = reconnectRemainingMs ?? limit;
      reconnectRemainingMs = budget;
      armReconnectTimer(budget);
    };
    reconnectControllerRef.current = {
      clear: clearReconnect,
      pause: () => {
        if (reconnectTimer !== undefined && reconnectDeadline !== undefined) {
          reconnectRemainingMs = Math.max(0, reconnectDeadline - Date.now());
          clearReconnectTimer();
        }
      },
      resume: () => {
        if (!stopped && reconnectRemainingMs !== undefined && reconnectTimer === undefined) {
          armReconnectTimer(reconnectRemainingMs);
        }
      },
    };
    const poll = async () => {
      try {
        const fresh = await readVersion();
        if (stopped) return;
        clearReconnect();
        setDisconnectedId(null);
        receive(fresh);
      } catch {
        // The Runtime does not answer while it restarts; keep the running indication for the bounded window.
        if (stopped) return;
        setDisconnectedId(reported);
        startReconnect();
      }
      if (!stopped) timer = window.setTimeout(() => void poll(), FOLLOW_POLL_MS);
    };
    timer = window.setTimeout(() => void poll(), FOLLOW_POLL_MS);
    return () => {
      stopped = true;
      reconnectControllerRef.current = null;
      window.clearTimeout(timer);
      clearReconnect();
    };
  }, [readVersion, running, reported, managed, receive]);
  return { running, timedOut, disconnected, receive, resetOutage };
}

/** Calls `read` when this page's window comes back to the front or becomes visible again, at most once every
 *  few seconds: what was read before may have changed while the page was not being looked at. */
export function useReadOnReturn(enabled: boolean, read: () => void): void {
  useEffect(() => {
    if (!enabled) return;
    let last = 0;
    const back = () => {
      if (document.visibilityState !== 'visible' || Date.now() - last < REFRESH_MIN_INTERVAL_MS) return;
      last = Date.now();
      read();
    };
    window.addEventListener('focus', back);
    document.addEventListener('visibilitychange', back);
    return () => {
      window.removeEventListener('focus', back);
      document.removeEventListener('visibilitychange', back);
    };
  }, [enabled, read]);
}

/** Modest foreground idle poll for a desktop-managed host whose `/api/version` only reads its local status file,
 *  so an already-mounted badge or chip notices a host-started install without a click. Pauses while hidden. */
export function useManagedIdlePoll(enabled: boolean, read: () => Promise<void> | void): void {
  useEffect(() => {
    if (!enabled) return;
    let stopped = false;
    let timer: number | undefined;
    const clear = () => {
      if (timer !== undefined) {
        window.clearTimeout(timer);
        timer = undefined;
      }
    };
    const schedule = () => {
      clear();
      if (stopped || document.visibilityState !== 'visible') return;
      timer = window.setTimeout(async () => {
        timer = undefined;
        if (stopped || document.visibilityState !== 'visible') return;
        try {
          await read();
        } catch {
          // Next foreground tick retries.
        }
        if (!stopped) schedule();
      }, MANAGED_IDLE_POLL_MS);
    };
    const onVisibility = () => {
      if (document.visibilityState === 'visible') schedule();
      else clear();
    };
    schedule();
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      stopped = true;
      clear();
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [enabled, read]);
}
