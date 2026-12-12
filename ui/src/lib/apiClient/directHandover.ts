import { latestRequestVia, liveStreamVia, pageVia, setLiveStreamVia, subscribePageVia } from '../liveStreamVia';
import {
  nativeDirectBaselineState,
  nativeDirectHandover,
  nativeDirectHandoverAvailable,
  nativeDirectPathKind,
  nativeDirectPathReported,
  nativeDirectPreference,
  onNativeDirectPreference,
  type NativeDirectPathKind,
  type NativeStreamReconnectReason,
} from '../native';
import {
  holdPageRequests,
  installPageFetchCounting,
  pageConnectionsHeldBy,
  pageConnectionsQuiet,
} from '../pageConnections';
import { setPageWhyReader, type PageWhy } from '../pageReport';

// Every same-origin request is counted where a hand-over can happen, so it
// never closes a connection one of them is waiting on. Installed when this
// module loads, before anything renders: a request a descendant starts on
// its first mount is counted too. The shell defines its bridge at document
// start, so the capability is known here.
if (typeof window !== 'undefined' && nativeDirectHandoverAvailable()) installPageFetchCounting();

/**
 * The page came in through the direct ingress, as far as the hand-over needs
 * to know: its stream and its latest request both said so. With an instance
 * that does not say how requests arrive (one from before `X-Avibe-Via`), the
 * stream's word alone, as it was.
 */
export function pageOnDirectPath(): boolean {
  return pageVia() === 'direct' || (latestRequestVia() === null && liveStreamVia() === 'direct');
}

/** The shell's connection runs straight to an address, not through the relay. */
export function isDirectAddressPath(path: NativeDirectPathKind | null): boolean {
  return path === 'ipv4' || path === 'ipv6';
}

/**
 * No two direct hand-overs closer than this. The short one is for the first
 * hand-over after the shell arrives at a direct path, so a page follows a
 * path that comes up within seconds, and for the one after a hand-over that
 * was half met (it moved part of the page, or was the first to be refused
 * because another document of the instance was open); the long one is for
 * every other repeat on the path it is already on.
 */
const DIRECT_HANDOVER_ARRIVAL_SPACING_MS = 5_000;
const DIRECT_HANDOVER_SPACING_MS = 30_000;
/**
 * The bounds on hand-overs: at most DIRECT_HANDOVER_MAX of them, whatever
 * the shell's path does, until DIRECT_HANDOVER_BOUNDS_RESET_MS have passed
 * without one; and no more after DIRECT_HANDOVER_MAX_FRUITLESS in a row whose
 * stream still came in another way, until the shell's kind of path changes
 * or the same time has passed.
 */
const DIRECT_HANDOVER_MAX = 6;
const DIRECT_HANDOVER_MAX_FRUITLESS = 3;
const DIRECT_HANDOVER_BOUNDS_RESET_MS = 10 * 60_000;
/** How often a hand-over that waits for a quiet page looks again. */
const DIRECT_HANDOVER_QUIET_POLL_MS = 250;
const DIRECT_HANDOVER_QUIET_SLOW_POLL_MS = 1_000;
const DIRECT_HANDOVER_QUIET_SLOW_AFTER_MS = 10_000;

/**
 * Resolves true once nothing of this page uses the network, for as long as
 * `wanted` says the hand-over is still wanted; false once it is not. It
 * looks every DIRECT_HANDOVER_QUIET_POLL_MS at first and more slowly later,
 * so the hand-over follows the end of the page's last request closely and a
 * page that stays busy (an open terminal) costs little.
 */
async function waitForQuietPage(wanted: () => boolean): Promise<boolean> {
  const started = Date.now();
  for (;;) {
    if (!wanted()) return false;
    if (pageConnectionsQuiet()) return true;
    const slow = Date.now() - started >= DIRECT_HANDOVER_QUIET_SLOW_AFTER_MS;
    await new Promise((resolve) => window.setTimeout(
      resolve,
      slow ? DIRECT_HANDOVER_QUIET_SLOW_POLL_MS : DIRECT_HANDOVER_QUIET_POLL_MS,
    ));
  }
}

export type DirectHandoverDeps = {
  hasEventSubscribers: () => boolean;
  closeActiveStream: () => void;
  setReconnecting: () => void;
  noteReconnectReason: (reason: NativeStreamReconnectReason) => void;
  rebuildAfterClosure: (reason: NativeStreamReconnectReason) => void;
};

export type DirectHandoverController = {
  onBrowserStreamConnected: (via: unknown) => void;
  askForDirectHandover: () => void;
  directHandoverWhy: () => PageWhy | null;
  mount: () => () => void;
};

export function createDirectHandoverController(deps: DirectHandoverDeps): DirectHandoverController {
  // One hand-over per usable stretch of the direct path: re-armed when the
  // preference goes back to the public path.
  const state = {
    armed: true,
    running: false,
    // The provider is gone: a hand-over still waiting for a quiet page ends.
    disposed: false,
    lastAt: -Infinity,
    // The shell is on a path a page is handed over to, as last heard: a
    // direct address, or, with a shell that names no path, direct at all.
    onDirectPath: false,
    // The shell arrived there since the last hand-over: the next one is
    // held to the short spacing only.
    arrived: false,
    // The last hand-over was half met: the next one is held to the short
    // spacing only. And how many in a row the shell refused because another
    // document of the instance was open: only the first of them is.
    halfMet: false,
    refusedForDocument: 0,
    // The bounds (DIRECT_HANDOVER_MAX, DIRECT_HANDOVER_MAX_FRUITLESS):
    // hand-overs made since the bounds last started again, and how many of
    // the latest in a row, on the shell's current kind of path, were
    // followed by a stream that still came in another way.
    boundsPath: null as NativeDirectPathKind | null,
    count: 0,
    fruitless: 0,
    // A hand-over was made and its stream has not said yet how it came in.
    awaitingVerdict: false,
    // The page has asked the shell and waits for its answer.
    asking: false,
    // The last hand-over closed nothing and kept nothing: the shell had no
    // connection of this page's to close.
    closedNothing: false,
    // The one pending retry, and when it is due: for when the spacing ends,
    // or sooner if something asks to look again before that.
    retryTimer: null as number | null,
    retryAt: 0,
  };

  const scheduleDirectHandoverRetry = (delayMs: number) => {
    const delay = Math.max(0, delayMs);
    const due = Date.now() + delay;
    if (state.retryTimer !== null) {
      // One retry at a time, at the earlier of the two moments.
      if (state.retryAt <= due) return;
      window.clearTimeout(state.retryTimer);
    }
    state.retryAt = due;
    state.retryTimer = window.setTimeout(() => {
      state.retryTimer = null;
      // Only on the instance's own word, the stream's or the latest
      // request's. A page that has not been told how it came in (its stream
      // is still opening, or the instance does not report it) is left
      // alone: unknown is not "not direct".
      if (pageVia() === 'other') void attemptDirectHandover();
    }, delay);
  };

  /**
   * The App's direct path became usable while this page's live stream still
   * runs on the public connection it loaded on. WebKit keeps reusing a pooled
   * connection, so a rebuilt stream alone would stay on it
   * (docs/plans/remote-direct-ios.md section 2). So the page moves itself:
   * as soon as nothing of it is using the network (no request waiting for
   * its answer, no WebSocket open, no same-origin frame), the stream is
   * closed, the shell closes the public connections for this host that have
   * gone quiet (`direct.handover`), and the stream is opened again, now over
   * a new connection that takes the direct path. Nothing is replayed, and
   * nothing that is in flight is touched: a busy page is waited for, for as
   * long as the hand-over is still wanted, and handed over when its last
   * request ends. Without `direct` version 2 nothing happens.
   */
  const attemptDirectHandover = async () => {
    const wanted = () => (
      state.armed
      && !state.disposed
      && nativeDirectPreference() === 'direct'
      && (!nativeDirectPathReported() || isDirectAddressPath(nativeDirectPathKind()))
      && !pageOnDirectPath()
    );
    if (state.running || !nativeDirectHandoverAvailable() || !wanted()) return;
    if (state.awaitingVerdict && !state.arrived) return;
    const sinceLast = Date.now() - state.lastAt;
    if (sinceLast >= DIRECT_HANDOVER_BOUNDS_RESET_MS) {
      state.count = 0;
      state.fruitless = 0;
    }
    if (
      state.count >= DIRECT_HANDOVER_MAX
      || state.fruitless >= DIRECT_HANDOVER_MAX_FRUITLESS
    ) return;
    const spacing = state.arrived || state.halfMet
      ? DIRECT_HANDOVER_ARRIVAL_SPACING_MS
      : DIRECT_HANDOVER_SPACING_MS;
    if (sinceLast < spacing) {
      scheduleDirectHandoverRetry(spacing - sinceLast);
      return;
    }
    if (nativeDirectBaselineState() !== 'ready' || !deps.hasEventSubscribers()) return;
    state.running = true;
    try {
      if (!(await waitForQuietPage(wanted))) return;
      state.armed = false;
      state.arrived = false;
      state.halfMet = false;
      state.lastAt = Date.now();
      state.count += 1;
      state.awaitingVerdict = true;
      state.closedNothing = false;
      state.asking = true;
      deps.noteReconnectReason('other');
      deps.closeActiveStream();
      deps.setReconnecting();
      const releaseRequests = holdPageRequests();
      let result: Awaited<ReturnType<typeof nativeDirectHandover>>;
      try {
        result = await nativeDirectHandover();
      } finally {
        state.asking = false;
        releaseRequests();
      }
      state.closedNothing = result !== null && result.skipped === undefined && result.closed === 0 && result.kept === 0;
      deps.rebuildAfterClosure('other');
      if (!result || result.skipped !== undefined || result.kept > 0) state.armed = true;
      const refused = result?.skipped === 'other_documents';
      state.refusedForDocument = refused ? state.refusedForDocument + 1 : 0;
      const movedPart = result !== null && result.skipped === undefined && result.closed > 0 && result.kept > 0;
      if (movedPart || (refused && state.refusedForDocument === 1)) state.halfMet = true;
    } finally {
      state.running = false;
    }
  };

  const directHandoverWhy = (): PageWhy | null => {
    if (!nativeDirectHandoverAvailable() || state.disposed) return null;
    if (nativeDirectBaselineState() !== 'ready') return 'not_ready';
    if (
      nativeDirectPreference() !== 'direct'
      || (nativeDirectPathReported() && !isDirectAddressPath(nativeDirectPathKind()))
    ) return 'no_path';
    if (pageOnDirectPath()) return 'on_path';
    if (state.asking) return 'asked';
    if (state.running) return `quiet_${pageConnectionsHeldBy() ?? 'request'}`;
    if (state.awaitingVerdict && !state.arrived) return 'verdict';
    if (pageVia() === null) return 'verdict';
    if (!state.armed) return 'cap';
    if (state.closedNothing && pageVia() === 'other') return 'not_ours';
    const sinceLast = Date.now() - state.lastAt;
    if (
      sinceLast < DIRECT_HANDOVER_BOUNDS_RESET_MS
      && (state.count >= DIRECT_HANDOVER_MAX || state.fruitless >= DIRECT_HANDOVER_MAX_FRUITLESS)
    ) return 'cap';
    if (sinceLast < (state.arrived || state.halfMet ? DIRECT_HANDOVER_ARRIVAL_SPACING_MS : DIRECT_HANDOVER_SPACING_MS)) {
      return 'spacing';
    }
    return 'idle';
  };

  const askForDirectHandover = () => {
    if (pageVia() !== 'other' || nativeDirectPreference() !== 'direct') return;
    if (nativeDirectPathReported() && isDirectAddressPath(nativeDirectPathKind())) {
      state.armed = true;
    }
    void attemptDirectHandover();
  };

  const onBrowserStreamConnected = (via: unknown) => {
    // How this very stream reached the instance (ui/design: mobile-app/direct-tag).
    setLiveStreamVia(via === 'direct' || via === 'other' ? via : null);
    const judged = state.awaitingVerdict;
    state.awaitingVerdict = false;
    if (pageOnDirectPath()) {
      state.fruitless = 0;
      state.halfMet = false;
    } else if (pageVia() === 'other') {
      if (judged) state.fruitless += 1;
      askForDirectHandover();
    }
  };

  const mount = () => {
    state.disposed = false;
    const stopPageWhy = setPageWhyReader(() => directHandoverWhy());
    // A request that says it did not come in directly, between two streams:
    // its connection fell back, or was never moved. Only on a change of the
    // request's own word; the stream's is heard in its handshake.
    let requestVia = latestRequestVia();
    const stopRequestVia = subscribePageVia(() => {
      const next = latestRequestVia();
      if (next === requestVia) return;
      requestVia = next;
      if (next === 'other') askForDirectHandover();
    });
    const stopDirectPreference = onNativeDirectPreference((preferred, path) => {
      if (preferred === 'tunnel') {
        state.armed = true;
        state.onDirectPath = false;
        return;
      }
      if (path !== state.boundsPath) {
        state.boundsPath = path;
        state.fruitless = 0;
      }
      const onDirectPath = !nativeDirectPathReported() || isDirectAddressPath(path);
      if (onDirectPath && !state.onDirectPath) {
        state.armed = true;
        state.arrived = true;
      }
      state.onDirectPath = onDirectPath;
      void attemptDirectHandover();
    });
    return () => {
      stopRequestVia();
      stopDirectPreference();
      stopPageWhy();
      if (state.retryTimer !== null) window.clearTimeout(state.retryTimer);
      state.retryTimer = null;
      state.disposed = true;
    };
  };

  return {
    onBrowserStreamConnected,
    askForDirectHandover,
    directHandoverWhy,
    mount,
  };
}
