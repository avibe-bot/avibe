import { useEffect, useMemo, useSyncExternalStore } from 'react';

import {
  canConfigureDesktopPet,
  desktopPetSettingsActions,
  listenDesktopPetSettings,
  type DesktopPetSettingsActions,
  type DesktopPetSettings,
} from './desktopShell';

type Snapshot = {
  supported: boolean;
  state: DesktopPetSettings | null;
  loading: boolean;
  error: string | null;
};

const UNSUPPORTED_SNAPSHOT: Snapshot = {
  supported: false,
  state: null,
  loading: false,
  error: null,
};

let snapshot: Snapshot = UNSUPPORTED_SNAPSHOT;
let snapshotInvoke: unknown = null;
let revision = 0;
let applyRevision = 0;
const listeners = new Set<() => void>();

const currentInvoke = (): unknown => {
  if (!canConfigureDesktopPet()) return null;
  const internals = (window as unknown as { __TAURI_INTERNALS__?: { invoke?: unknown } }).__TAURI_INTERNALS__;
  return typeof internals?.invoke === 'function' ? internals.invoke : null;
};

const getSnapshot = (): Snapshot => {
  const invoke = currentInvoke();
  if (!invoke || invoke !== snapshotInvoke) return UNSUPPORTED_SNAPSHOT;
  return snapshot;
};

const notify = () => listeners.forEach((listener) => listener());
const setSnapshot = (next: Snapshot, invoke: unknown) => {
  snapshot = next;
  snapshotInvoke = invoke;
  notify();
};
const subscribe = (listener: () => void) => {
  listeners.add(listener);
  return () => listeners.delete(listener);
};

export function useDesktopPetSettings(): Snapshot & {
  actions: DesktopPetSettingsActions | null;
  refresh: () => Promise<void>;
  apply: (request: () => Promise<DesktopPetSettings>) => Promise<void>;
} {
  const invokeToken = currentInvoke();
  const rawActions = useMemo(() => desktopPetSettingsActions(), [invokeToken]);
  const currentSnapshot = useSyncExternalStore(subscribe, getSnapshot, getSnapshot);

  useEffect(() => {
    if (!invokeToken || !rawActions) {
      revision += 1;
      setSnapshot(UNSUPPORTED_SNAPSHOT, null);
      return undefined;
    }
    let alive = true;
    const hasCachedState = snapshotInvoke === invokeToken && snapshot.supported && snapshot.state !== null;
    let probeSucceeded = hasCachedState;
    const readId = ++revision;
    const applyState = (state: DesktopPetSettings) => {
      if (currentInvoke() !== invokeToken) return;
      probeSucceeded = true;
      setSnapshot({ supported: true, state, loading: false, error: null }, invokeToken);
    };
    const stop = listenDesktopPetSettings((state) => {
      if (alive && probeSucceeded) {
        revision += 1;
        applyState(state);
      }
    });
    setSnapshot(
      hasCachedState
        ? { supported: true, state: snapshot.state, loading: true, error: null }
        : { supported: false, state: null, loading: true, error: null },
      invokeToken,
    );
    void rawActions.getState().then((state) => {
      if (readId !== revision) return;
      applyState(state);
    }).catch(() => {
      if (readId !== revision || currentInvoke() !== invokeToken) return;
      probeSucceeded = false;
      stop();
      // A refused read (e.g. a remote instance window) means this window cannot
      // configure Desktop Mini; report unsupported rather than a save error.
      setSnapshot(UNSUPPORTED_SNAPSHOT, invokeToken);
    });
    return () => {
      alive = false;
      stop();
    };
  }, [invokeToken, rawActions]);

  const refresh = async () => {
    const token = currentInvoke();
    const current = desktopPetSettingsActions();
    if (!token || !current) return;
    const readId = ++revision;
    try {
      const state = await current.getState();
      if (readId !== revision || currentInvoke() !== token) return;
      setSnapshot({ supported: true, state, loading: false, error: null }, token);
    } catch {
      if (readId !== revision || currentInvoke() !== token) return;
      setSnapshot(UNSUPPORTED_SNAPSHOT, token);
    }
  };

  const apply = async (request: () => Promise<DesktopPetSettings>) => {
    if (!invokeToken || snapshotInvoke !== invokeToken || !snapshot.supported) return;
    revision += 1;
    const applyId = ++applyRevision;
    try {
      setSnapshot({ ...snapshot, supported: true, loading: true, error: null }, invokeToken);
      const state = await request();
      if (applyId !== applyRevision || currentInvoke() !== invokeToken) return;
      revision += 1;
      setSnapshot({ supported: true, state, loading: false, error: null }, invokeToken);
    } catch (error: unknown) {
      if (applyId !== applyRevision || currentInvoke() !== invokeToken || !snapshot.supported) return;
      setSnapshot({
        ...snapshot,
        supported: true,
        loading: false,
        error: error instanceof Error ? error.message : String(error),
      }, invokeToken);
    }
  };

  return {
    ...currentSnapshot,
    actions: currentSnapshot.supported ? rawActions : null,
    refresh,
    apply,
  };
}
