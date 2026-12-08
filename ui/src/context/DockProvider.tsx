import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { useApi } from './ApiContext';
import { DockContext, type DockValue } from './DockContext';
import {
  BUILTIN_DOCK_IDS,
  dockIdToSession,
  reconcileDock,
  seedDefaultDock,
  showDockId,
  type DockDoc,
} from './dockDoc';
import { useVisibleBuiltinAppIds } from '@/apps/useVisibleBuiltinApps';
import { useLatestRef } from '@/lib/useLatestRef';

// Fetches the Dock document once, keeps it reconciled against the apps this client
// knows (see dockDoc.ts for the shape and the reconcile rules), and exposes optimistic
// install (pin) / uninstall (unpin) / dock / undock / reorder actions that roll back if
// the server rejects the write.
// Default-docked built-ins so the Dock renders its resident tiles
// immediately (no flicker) before the server document loads. Matches the
// server's fresh-instance seed; reconcileDock takes over once the GET resolves.
const DEFAULT_DOC: DockDoc = seedDefaultDock();
const KNOWN_BUILTIN_SET = new Set(BUILTIN_DOCK_IDS);

function normalizeServerBuiltins(raw: unknown): string[] | null {
  if (!Array.isArray(raw)) return null;
  const result: string[] = [];
  const seen = new Set<string>();
  for (const item of raw) {
    if (typeof item === 'string' && !seen.has(item)) {
      seen.add(item);
      result.push(item);
    }
  }
  return result;
}

const NOOP_ASYNC = () => Promise.resolve();

const DisabledDockProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const visibleBuiltinIds = useVisibleBuiltinAppIds();
  const value = useMemo<DockValue>(
    () => ({
      order: visibleBuiltinIds,
      pins: [],
      builtinIds: visibleBuiltinIds,
      canEdit: false,
      isPinned: () => false,
      isDocked: (dockId) => visibleBuiltinIds.includes(dockId),
      pinFor: () => null,
      pin: NOOP_ASYNC,
      unpin: NOOP_ASYNC,
      dock: NOOP_ASYNC,
      undock: NOOP_ASYNC,
      setOrder: NOOP_ASYNC,
    }),
    [visibleBuiltinIds],
  );
  return <DockContext.Provider value={value}>{children}</DockContext.Provider>;
};

export const DockProvider: React.FC<{ children: React.ReactNode; enabled?: boolean }> = ({
  children,
  enabled = true,
}) => {
  if (!enabled) {
    return <DisabledDockProvider>{children}</DisabledDockProvider>;
  }
  return <EnabledDockProvider>{children}</EnabledDockProvider>;
};

const EnabledDockProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const api = useApi();
  const visibleBuiltinIds = useVisibleBuiltinAppIds();
  const visibleBuiltinIdsRef = useLatestRef(visibleBuiltinIds);
  // Authoritative built-in id list reported by /api/dock*. Using the server's
  // own baseline keeps optimistic-concurrency `known` aligned even when the
  // initial /api/config read fails transiently or capability flags change
  // between reloads. Falls back to `visibleBuiltinIds` when talking to an older
  // server that omits `builtins`.
  const [serverBuiltins, setServerBuiltins] = useState<string[] | null>(null);
  const serverBuiltinsRef = useLatestRef(serverBuiltins);
  const effectiveBuiltinIds = useMemo(
    () => (serverBuiltins ? serverBuiltins.filter((id) => KNOWN_BUILTIN_SET.has(id)) : visibleBuiltinIds),
    [serverBuiltins, visibleBuiltinIds],
  );
  const effectiveBuiltinSet = useMemo(() => new Set(effectiveBuiltinIds), [effectiveBuiltinIds]);
  const [doc, setDoc] = useState<DockDoc>(DEFAULT_DOC);
  // Latest committed doc for the async actions' rollback (avoids stale closures).
  const docRef = useLatestRef(doc);
  const visibleOrder = useMemo(
    () => doc.order.filter((id) => dockIdToSession(id) !== null || effectiveBuiltinSet.has(id)),
    [doc.order, effectiveBuiltinSet],
  );
  const visibleOrderRef = useLatestRef(visibleOrder);
  // Dock writes are serialized. Each mutation shows its optimistic doc at once
  // (responsiveness), then queues the server request so requests run in action
  // order — never overlapping. A monotonic counter marks the latest mutation and
  // only its response is applied; because the queue runs requests sequentially,
  // that latest response already reflects every earlier write, so the UI
  // converges to the server state instead of dropping a superseded-but-successful
  // pin (Codex). The same counter guards the one-time initial load, so a slow GET
  // can't clobber a just-pinned page.
  const mutationSeqRef = useRef(0);
  const queueRef = useRef<Promise<unknown>>(Promise.resolve());

  const apply = useCallback((next: DockDoc) => setDoc(reconcileDock(next)), []);
  const adoptServerBuiltins = useCallback(
    (raw: unknown) => {
      const parsed = normalizeServerBuiltins(raw);
      if (parsed) {
        serverBuiltinsRef.current = parsed;
        setServerBuiltins(parsed);
      }
    },
    [serverBuiltinsRef],
  );

  const runMutation = useCallback(
    (
      optimistic: DockDoc,
      request: () => Promise<{ ok?: boolean; dock?: DockDoc; builtins?: string[] } | undefined>,
    ): Promise<void> => {
      const seq = (mutationSeqRef.current += 1);
      apply(optimistic);
      const task = async () => {
        try {
          const res = await request();
          if (res?.builtins) adoptServerBuiltins(res.builtins);
          if (mutationSeqRef.current !== seq) return; // superseded → the newer mutation is authoritative
          if (res?.dock && res.ok !== false) {
            setDoc(reconcileDock(res.dock)); // success → adopt the server doc
            return;
          }
          // else: server rejected (ok:false, e.g. a stale order) → fall through to re-sync
        } catch {
          if (mutationSeqRef.current !== seq) return; // superseded
          // network error → fall through to re-sync
        }
        // The latest mutation failed. Re-sync the authoritative doc (and server
        // built-in baseline) from the server rather than rolling back to a
        // captured `prev`: an earlier superseded failure may have been baked
        // into this optimistic state, so a `prev` rollback could re-introduce a
        // phantom tile (Codex). Still seq-guarded so a newer mutation still wins.
        try {
          const fresh = await api.getDock();
          if (fresh?.builtins) adoptServerBuiltins(fresh.builtins);
          if (mutationSeqRef.current === seq && fresh?.dock) setDoc(reconcileDock(fresh.dock));
        } catch {
          // Offline: best-effort; the next successful load or mutation reconciles.
        }
      };
      // Chain regardless of the previous task's outcome so one failure can't stall the queue.
      const next = queueRef.current.then(task, task);
      queueRef.current = next;
      return next;
    },
    [adoptServerBuiltins, api, apply],
  );

  useEffect(() => {
    let cancelled = false;
    const loadSeq = mutationSeqRef.current;
    // Queue the initial GET ahead of mutations so a write fired during startup
    // reads the server's authoritative `builtins` before sending PUT /order.
    const initialLoad = api
      .getDock()
      .then((res) => {
        if (cancelled) return;
        if (res?.builtins) adoptServerBuiltins(res.builtins);
        // Drop the initial snapshot if a mutation started before it resolved, so a
        // slow GET can't clobber a just-pinned page (Codex).
        if (mutationSeqRef.current !== loadSeq) return;
        if (res?.dock) setDoc(reconcileDock(res.dock));
      })
      // A failed load (offline / auth) leaves the builtins-only default in place.
      .catch(() => undefined);
    queueRef.current = queueRef.current.then(
      () => initialLoad,
      () => initialLoad,
    );
    return () => {
      cancelled = true;
    };
  }, [adoptServerBuiltins, api]);

  const pin = useCallback(
    (sessionId: string): Promise<void> => {
      const prev = docRef.current;
      if (prev.pins.some((p) => p.session_id === sessionId)) return Promise.resolve(); // already pinned
      return runMutation(
        {
          order: [...prev.order, showDockId(sessionId)],
          pins: [...prev.pins, { session_id: sessionId, title_snapshot: '', pinned_at: '' }],
        },
        () => api.pinDockShowPage(sessionId),
      );
    },
    [api, docRef, runMutation],
  );

  const unpin = useCallback(
    (sessionId: string): Promise<void> =>
      runMutation(
        {
          order: docRef.current.order.filter((id) => id !== showDockId(sessionId)),
          pins: docRef.current.pins.filter((p) => p.session_id !== sessionId),
        },
        () => api.unpinDockShowPage(sessionId),
      ),
    [api, docRef, runMutation],
  );

  const setOrder = useCallback(
    (order: string[]): Promise<void> => {
      // Capture the pin snapshot at enqueue time so a later queued pin/unpin
      // cannot mutate this reorder's baseline before it executes, while reading
      // `serverBuiltinsRef` at execution time so any preceding initial load or
      // re-sync supplies the authoritative built-in baseline.
      const queuedPins = docRef.current.pins;
      const queuedPinIds = queuedPins.map((p) => showDockId(p.session_id));
      return runMutation({ order, pins: queuedPins }, () => {
        const baselineBuiltins = serverBuiltinsRef.current ?? visibleBuiltinIdsRef.current;
        return api.setDockOrder(order, [...baselineBuiltins, ...queuedPinIds]);
      });
    },
    [api, docRef, runMutation, serverBuiltinsRef, visibleBuiltinIdsRef],
  );

  // Dock / undock a KNOWN tile (built-in or installed page) by editing the order
  // subset — install membership (pins) is untouched, so undocking keeps the page
  // installed. Both go through setOrder (PUT order), reusing its optimistic +
  // rollback path; idempotent so a redundant toggle makes no request.
  const dock = useCallback(
    (dockId: string): Promise<void> => {
      const cur = visibleOrderRef.current;
      if (cur.includes(dockId)) return Promise.resolve();
      return setOrder([...cur, dockId]);
    },
    [setOrder, visibleOrderRef],
  );

  const undock = useCallback(
    (dockId: string): Promise<void> => {
      const cur = visibleOrderRef.current;
      if (!cur.includes(dockId)) return Promise.resolve();
      return setOrder(cur.filter((id) => id !== dockId));
    },
    [setOrder, visibleOrderRef],
  );

  const pinnedSessions = useMemo(() => new Set(doc.pins.map((p) => p.session_id)), [doc.pins]);
  const dockedSet = useMemo(() => new Set(visibleOrder), [visibleOrder]);

  const value = useMemo<DockValue>(
    () => ({
      order: visibleOrder,
      pins: doc.pins,
      builtinIds: effectiveBuiltinIds,
      canEdit: true,
      isPinned: (sessionId: string) => pinnedSessions.has(sessionId),
      isDocked: (dockId: string) => dockedSet.has(dockId),
      pinFor: (sessionId: string) => doc.pins.find((p) => p.session_id === sessionId) ?? null,
      pin,
      unpin,
      dock,
      undock,
      setOrder,
    }),
    [visibleOrder, doc.pins, effectiveBuiltinIds, pinnedSessions, dockedSet, pin, unpin, dock, undock, setOrder],
  );

  return <DockContext.Provider value={value}>{children}</DockContext.Provider>;
};
