/** @vitest-environment jsdom */

import { afterEach, describe, expect, it, vi } from 'vitest';

const originalFetch = window.fetch;

type LoadedModules = {
  native: typeof import('./native');
  connections: typeof import('./pageConnections');
  rawFetch: ReturnType<typeof vi.fn>;
};

const settle = async () => {
  for (let i = 0; i < 12; i += 1) await Promise.resolve();
};

type StatusCall = {
  params: unknown;
  hasParams: boolean;
  resolve: (value: unknown) => void;
  reject: (error: unknown) => void;
};

type DirectShell = {
  call: ReturnType<typeof vi.fn>;
  calls: StatusCall[];
  answer: (index: number, value: unknown) => Promise<void>;
  fail: (index: number) => Promise<void>;
  emit: (payload: unknown) => void;
};

const installShell = (
  capabilities: Record<string, number> = { direct: 4 },
  platform: 'ios' | 'android' | 'desktop' = 'ios',
): DirectShell => {
  const calls: StatusCall[] = [];
  const call = vi.fn(
    (method: string, ...rest: unknown[]) =>
      new Promise((resolve, reject) => {
        if (method === 'direct.status') {
          calls.push({
            params: rest[0],
            hasParams: rest.length > 0,
            resolve,
            reject,
          });
        } else {
          resolve(null);
        }
      }),
  );
  let deliver: (payload: unknown) => void = () => {};
  const on = vi.fn((event: string, handler: (payload: unknown) => void) => {
    if (event === 'direct.transportChanged') deliver = handler;
    return () => undefined;
  });
  Object.defineProperty(window, 'avibeNative', {
    configurable: true,
    value: { contract: 1, platform, shellVersion: '1.0 (1)', capabilities, call, on },
  });
  return {
    call,
    calls,
    answer: async (index, value) => {
      calls[index].resolve(value);
      await settle();
    },
    fail: async (index) => {
      calls[index].reject({ code: 'unavailable', message: 'no' });
      await settle();
    },
    emit: (payload) => deliver(payload),
  };
};

// The page ships without its word (`directWriteHold.ships` is false); what
// the word stands on is tested here with the switch on.
const load = async (installWrapper = true, ships = true): Promise<LoadedModules> => {
  vi.resetModules();
  const rawFetch = vi.fn(async () => new Response(null, { status: 204 }));
  window.fetch = rawFetch as typeof window.fetch;
  const connections = await import('./pageConnections');
  if (installWrapper) connections.installPageFetchCounting();
  const native = await import('./native');
  if (ships) native.directWriteHold.ships = true;
  return { native, connections, rawFetch };
};

let visibility: DocumentVisibilityState = 'visible';
Object.defineProperty(document, 'visibilityState', {
  configurable: true,
  get: () => visibility,
});

const hideAndShow = () => {
  visibility = 'hidden';
  document.dispatchEvent(new Event('visibilitychange'));
  visibility = 'visible';
  document.dispatchEvent(new Event('visibilitychange'));
};

const status = (
  sequence: number,
  preferred: 'tunnel' | 'direct' = 'direct',
  extra: Record<string, unknown> = {},
) => ({
  preferred,
  sequence,
  closure: 0,
  ...extra,
});

afterEach(() => {
  Reflect.deleteProperty(window, 'avibeNative');
  window.fetch = originalFetch;
  visibility = 'visible';
  document.body.innerHTML = '';
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe('direct version 4 write-hold window', () => {
  it('sends nothing new and holds nothing below version 4 or on desktop', async () => {
    const v3Shell = installShell({ direct: 3 }, 'ios');
    const v3 = await load();
    expect(v3.native.nativeDirectBaselineState()).toBe('pending');
    expect(v3Shell.calls[0].hasParams).toBe(false);
    await v3Shell.answer(0, status(1, 'tunnel'));

    hideAndShow();
    expect(v3Shell.calls[1].hasParams).toBe(false);
    const postV3 = window.fetch('/api/messages', { method: 'POST' });
    await v3Shell.answer(1, status(2, 'direct', { yes: 'owed' }));
    await postV3;
    expect(v3.rawFetch).toHaveBeenCalledTimes(1);
    expect(v3.connections.pageWritesHeld()).toBe(false);

    const desktopShell = installShell({ direct: 4 }, 'desktop');
    const desktop = await load();
    expect(desktop.native.nativeDirectBaselineState()).toBe('pending');
    expect(desktopShell.calls[0].hasParams).toBe(false);
    await desktopShell.answer(0, status(1, 'direct', { yes: 'owed' }));
    expect(desktop.connections.pageWritesHeld()).toBe(false);
    const postDesktop = window.fetch('/api/messages', { method: 'POST' });
    await postDesktop;
    expect(desktop.rawFetch).toHaveBeenCalledTimes(1);
  });

  it('as shipped gives no word: version 4 on a phone gets plain direct.status calls and no write is held', async () => {
    const shell = installShell({ direct: 4 });
    const { native, rawFetch } = await load(true, false);
    expect(native.directWriteHold.ships).toBe(false);

    expect(native.nativeDirectBaselineState()).toBe('pending');
    expect(shell.calls[0].hasParams).toBe(false);
    await shell.answer(0, status(1, 'tunnel'));

    // A return, and a read for the display: neither carries the word.
    hideAndShow();
    expect(shell.calls[1].hasParams).toBe(false);
    // An App that says the yes is owed all the same opens no hold here.
    await shell.answer(1, { ...status(2, 'direct'), yes: 'owed' });
    const displayRead = native.readNativeDirectPath();
    expect(shell.calls[2].hasParams).toBe(false);
    await shell.answer(2, { ...status(2, 'direct'), yes: 'owed' });
    await displayRead;

    await window.fetch('/api/anything', { method: 'POST' });
    expect(rawFetch).toHaveBeenCalledTimes(1);
  });

  it('sends writes: held on every direct.status call with version 4 only when nothing bypasses the wrapper', async () => {
    const shell = installShell({ direct: 4 });
    const { native, connections } = await load(false);

    // Wrapper not installed yet: no params.
    expect(native.nativeDirectBaselineState()).toBe('pending');
    expect(shell.calls[0].hasParams).toBe(false);
    await shell.answer(0, status(1, 'tunnel'));

    // Install wrapper with nothing open: return and display reads both send { writes: 'held' }.
    connections.installPageFetchCounting();
    hideAndShow();
    expect(shell.calls[1].hasParams).toBe(true);
    expect(shell.calls[1].params).toEqual({ writes: 'held' });
    await shell.answer(1, status(2, 'direct'));

    const displayRead = native.readNativeDirectPath();
    expect(shell.calls[2].hasParams).toBe(true);
    expect(shell.calls[2].params).toEqual({ writes: 'held' });
    await shell.answer(2, status(2, 'direct'));
    await displayRead;

    // Tracked terminal socket open: omits params.
    let closeSocket: () => void = () => {};
    const socket = {
      readyState: 1,
      addEventListener: (_type: string, listener: () => void) => { closeSocket = listener; },
    } as unknown as WebSocket;
    connections.trackPageSocket(socket);
    hideAndShow();
    expect(shell.calls[3].hasParams).toBe(false);
    await shell.answer(3, status(3, 'direct'));
    (socket as { readyState: number }).readyState = 3;
    closeSocket();

    // Same-origin iframe mounted: omits params.
    const frame = document.createElement('iframe');
    frame.setAttribute('src', '/show/s1/');
    document.body.appendChild(frame);
    hideAndShow();
    expect(shell.calls[4].hasParams).toBe(false);
    await shell.answer(4, status(4, 'direct'));
    frame.remove();

    // Active service worker controller: omits params.
    const originalSw = Object.getOwnPropertyDescriptor(navigator, 'serviceWorker');
    Object.defineProperty(navigator, 'serviceWorker', {
      configurable: true,
      value: { controller: {} },
    });
    try {
      hideAndShow();
      expect(shell.calls[5].hasParams).toBe(false);
      await shell.answer(5, status(5, 'direct'));
    } finally {
      if (originalSw) Object.defineProperty(navigator, 'serviceWorker', originalSw);
      else Reflect.deleteProperty(navigator, 'serviceWorker');
    }

    // Clear again: sends { writes: 'held' }.
    hideAndShow();
    expect(shell.calls[6].hasParams).toBe(true);
    expect(shell.calls[6].params).toEqual({ writes: 'held' });
    await shell.answer(6, status(6, 'direct'));
  });

  it('holds writes before releasing the return hold, lets GET go, and sends POST once on newer direct or tunnel status', async () => {
    const shell = installShell({ direct: 4 });
    const { native, connections, rawFetch } = await load();
    expect(native.nativeDirectBaselineState()).toBe('pending');
    await shell.answer(0, status(1, 'tunnel'));

    // Return 1: resolved with preferred: 'direct'.
    hideAndShow();
    const get1 = window.fetch('/api/inbox');
    const post1 = window.fetch('/api/messages', { method: 'POST' });
    await settle();
    expect(rawFetch).toHaveBeenCalledTimes(0);

    await shell.answer(1, status(2, 'direct', { yes: 'owed' }));
    expect(connections.pageWritesHeld()).toBe(true);
    // GET went as soon as the return hold released; POST is still waiting.
    await get1;
    expect(rawFetch).toHaveBeenCalledTimes(1);
    expect(rawFetch).toHaveBeenLastCalledWith('/api/inbox', undefined);

    // Older and equal sequences end nothing.
    shell.emit(status(1, 'direct'));
    shell.emit(status(2, 'direct'));
    await settle();
    expect(connections.pageWritesHeld()).toBe(true);
    expect(rawFetch).toHaveBeenCalledTimes(1);

    // Newer sequence with preferred: 'direct' ends the hold; POST goes once.
    shell.emit(status(3, 'direct'));
    await post1;
    expect(connections.pageWritesHeld()).toBe(false);
    expect(rawFetch).toHaveBeenCalledTimes(2);
    expect(rawFetch).toHaveBeenLastCalledWith('/api/messages', { method: 'POST' });

    // Return 2: resolved with preferred: 'tunnel'.
    hideAndShow();
    const get2 = window.fetch('/api/inbox');
    const post2 = window.fetch('/api/draft', { method: 'PUT' });
    await shell.answer(2, status(4, 'direct', { yes: 'owed' }));
    await get2;
    expect(rawFetch).toHaveBeenCalledTimes(3);
    expect(connections.pageWritesHeld()).toBe(true);

    shell.emit(status(5, 'tunnel'));
    await post2;
    expect(connections.pageWritesHeld()).toBe(false);
    expect(rawFetch).toHaveBeenCalledTimes(4);
    expect(rawFetch).toHaveBeenLastCalledWith('/api/draft', { method: 'PUT' });
  });

  it('sends POST once when yes: owed and a newer non-owed status arrive in the same turn', async () => {
    const shell = installShell({ direct: 4 });
    const { native, connections, rawFetch } = await load();
    expect(native.nativeDirectBaselineState()).toBe('pending');
    await shell.answer(0, status(1, 'tunnel'));

    // Order A: yes: owed answer and newer non-owed event in the same turn.
    hideAndShow();
    const postA = window.fetch('/api/a', { method: 'POST' });
    shell.calls[1].resolve(status(2, 'direct', { yes: 'owed' }));
    shell.emit(status(3, 'direct'));
    await settle();
    await postA;
    expect(connections.pageWritesHeld()).toBe(false);
    expect(rawFetch).toHaveBeenCalledTimes(1);

    // Order B: newer non-owed event arrives first, then yes: owed answer resolves in the same turn.
    hideAndShow();
    const postB = window.fetch('/api/b', { method: 'POST' });
    shell.emit(status(5, 'direct'));
    shell.calls[2].resolve(status(4, 'direct', { yes: 'owed' }));
    await settle();
    await postB;
    expect(connections.pageWritesHeld()).toBe(false);
    expect(rawFetch).toHaveBeenCalledTimes(2);
  });

  it('polls at 4 s and again after 2 s before releasing when no newer status arrives', async () => {
    vi.useFakeTimers();
    const shell = installShell({ direct: 4 });
    const { native, connections, rawFetch } = await load();
    expect(native.nativeDirectBaselineState()).toBe('pending');
    await shell.answer(0, status(1, 'tunnel'));

    // Case 1: 4 s poll resolves with a newer non-owed status -> releases immediately, no 2nd poll.
    hideAndShow();
    const post1 = window.fetch('/api/one', { method: 'POST' });
    await shell.answer(1, status(2, 'direct', { yes: 'owed' }));
    expect(rawFetch).toHaveBeenCalledTimes(0);

    await vi.advanceTimersByTimeAsync(3_999);
    expect(shell.calls).toHaveLength(2);
    expect(connections.pageWritesHeld()).toBe(true);

    await vi.advanceTimersByTimeAsync(1);
    expect(shell.calls).toHaveLength(3);
    expect(shell.calls[2].params).toEqual({ writes: 'held' });
    await shell.answer(2, status(3, 'direct'));
    await post1;
    expect(rawFetch).toHaveBeenCalledTimes(1);
    expect(connections.pageWritesHeld()).toBe(false);

    await vi.advanceTimersByTimeAsync(5_000);
    expect(shell.calls).toHaveLength(3);

    // Case 2: 4 s poll fails, +2 s poll still says owed -> releases unconditionally after 2nd poll.
    hideAndShow();
    const post2 = window.fetch('/api/two', { method: 'POST' });
    await shell.answer(3, status(4, 'direct', { yes: 'owed' }));
    expect(rawFetch).toHaveBeenCalledTimes(1);

    // Duplicate yes: owed at the same sequence does not reset the 4 s timer.
    await vi.advanceTimersByTimeAsync(2_500);
    shell.emit(status(4, 'direct', { yes: 'owed' }));
    await vi.advanceTimersByTimeAsync(1_500);
    expect(shell.calls).toHaveLength(5);
    await shell.fail(4);
    expect(connections.pageWritesHeld()).toBe(true);
    expect(rawFetch).toHaveBeenCalledTimes(1);

    await vi.advanceTimersByTimeAsync(1_999);
    expect(shell.calls).toHaveLength(5);
    expect(connections.pageWritesHeld()).toBe(true);

    await vi.advanceTimersByTimeAsync(1);
    expect(shell.calls).toHaveLength(6);
    await shell.answer(5, status(4, 'direct', { yes: 'owed' }));
    await post2;
    expect(connections.pageWritesHeld()).toBe(false);
    expect(rawFetch).toHaveBeenCalledTimes(2);

    // Case 3: unanswered fallback polls still release via the 2 s per-poll cap,
    // and a late answer to a timed-out fallback poll is still observed.
    const onClosure = vi.fn();
    native.onNativeDirectClosure(onClosure);
    hideAndShow();
    const post3 = window.fetch('/api/three', { method: 'POST' });
    await shell.answer(6, status(5, 'direct', { yes: 'owed' }));
    await vi.advanceTimersByTimeAsync(4_000);
    expect(shell.calls).toHaveLength(8);
    // 1st fallback (index 7) never settles before its 2 s cap -> waits 2 s retry -> 2nd fallback (index 8) times out at +2 s.
    await vi.advanceTimersByTimeAsync(5_999);
    expect(connections.pageWritesHeld()).toBe(true);
    expect(rawFetch).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(1);
    await post3;
    expect(connections.pageWritesHeld()).toBe(false);
    expect(rawFetch).toHaveBeenCalledTimes(3);

    // Late answer to the timed-out 1st fallback arrives after the cap: its higher closure is still observed.
    await shell.answer(7, { preferred: 'tunnel', sequence: 6, closure: 1 });
    expect(onClosure).toHaveBeenCalledTimes(1);
  });

  it('restarts the fallback timer for a newer window and keeps POST held if an old timer fires during a return hold', async () => {
    vi.useFakeTimers();
    const shell = installShell({ direct: 4 });
    const { native, connections, rawFetch } = await load();
    expect(native.nativeDirectBaselineState()).toBe('pending');
    await shell.answer(0, status(1, 'tunnel'));

    // Window 1 opens at seq 2.
    hideAndShow();
    const post = window.fetch('/api/pending', { method: 'POST' });
    await shell.answer(1, status(2, 'direct', { yes: 'owed' }));
    expect(rawFetch).toHaveBeenCalledTimes(0);

    // At 4 s, 1st fallback fails -> 2 s retry armed for t = 6000 ms.
    await vi.advanceTimersByTimeAsync(4_000);
    expect(shell.calls).toHaveLength(3);
    await shell.fail(2);
    expect(connections.pageWritesHeld()).toBe(true);

    // At 5.5 s, the page was suspended and returns: return hold is now open and
    // return direct.status (index 3) is unanswered.
    await vi.advanceTimersByTimeAsync(1_500);
    hideAndShow();
    expect(shell.calls).toHaveLength(4);
    const returnGet = window.fetch('/api/session');

    // At 6.0 s, the old 2nd fallback (index 4) fires and fails before the
    // return read answers: old write hold releases, yet NO POST leaves because
    // the return hold is still open.
    await vi.advanceTimersByTimeAsync(500);
    expect(shell.calls).toHaveLength(5);
    await shell.fail(4);
    expect(connections.pageWritesHeld()).toBe(true); // By the word of the return's own call.
    expect(rawFetch).toHaveBeenCalledTimes(0);

    // At 6.1 s, the return read answers seq 3 with yes: 'owed': new write hold
    // opens before the return hold releases, so GET goes and POST still waits!
    await vi.advanceTimersByTimeAsync(100);
    await shell.answer(3, status(3, 'direct', { yes: 'owed' }));
    await returnGet;
    expect(connections.pageWritesHeld()).toBe(true);
    expect(rawFetch).toHaveBeenCalledTimes(1);
    expect(rawFetch).toHaveBeenLastCalledWith('/api/session', undefined);

    // A newer window arriving while still held (seq 4 at +3 s) restarts the 4 s timer.
    await vi.advanceTimersByTimeAsync(3_000);
    shell.emit(status(4, 'direct', { yes: 'owed' }));
    await vi.advanceTimersByTimeAsync(2_000);
    // 5 s after seq 3, only 2 s after seq 4: still held and no fallback poll fired yet.
    expect(connections.pageWritesHeld()).toBe(true);
    expect(shell.calls).toHaveLength(5);
    expect(rawFetch).toHaveBeenCalledTimes(1);

    // Confirmed at seq 5: POST leaves once.
    shell.emit(status(5, 'direct'));
    await post;
    expect(connections.pageWritesHeld()).toBe(false);
    expect(rawFetch).toHaveBeenCalledTimes(2);
    expect(rawFetch).toHaveBeenLastCalledWith('/api/pending', { method: 'POST' });
  });

  it('composes an overlapping hand-over hold with a write hold', async () => {
    const shell = installShell({ direct: 4 });
    const { native, connections, rawFetch } = await load();
    expect(native.nativeDirectBaselineState()).toBe('pending');
    await shell.answer(0, status(1, 'tunnel'));

    hideAndShow();
    await shell.answer(1, status(2, 'direct', { yes: 'owed' }));
    expect(connections.pageWritesHeld()).toBe(true);

    // Hand-over opens an all-request hold while writes are held.
    const endHandover = connections.holdPageRequests();
    const read = window.fetch('/api/read');
    const write = window.fetch('/api/write', { method: 'POST' });
    await settle();
    expect(rawFetch).toHaveBeenCalledTimes(0);

    // Hand-over ends first: read goes, write stays held until confirmation arrives.
    endHandover();
    await read;
    expect(rawFetch).toHaveBeenCalledTimes(1);
    expect(rawFetch).toHaveBeenLastCalledWith('/api/read', undefined);

    shell.emit(status(3, 'direct'));
    await write;
    expect(rawFetch).toHaveBeenCalledTimes(2);
    expect(rawFetch).toHaveBeenLastCalledWith('/api/write', { method: 'POST' });
  });

  it('withdraws writes: held with one plain direct.status when a same-origin frame mounts during a write hold', async () => {
    const shell = installShell({ direct: 4 });
    const { native, connections, rawFetch } = await load();
    const disconnectSpy = vi.spyOn(MutationObserver.prototype, 'disconnect');
    expect(native.nativeDirectBaselineState()).toBe('pending');
    await shell.answer(0, status(1, 'tunnel'));

    // Same-origin frame added with no write hold open makes no status call.
    const earlyFrame = document.createElement('iframe');
    earlyFrame.setAttribute('src', '/show/early/');
    document.body.appendChild(earlyFrame);
    await settle();
    expect(shell.calls).toHaveLength(1);
    earlyFrame.remove();

    // Enter a write hold.
    hideAndShow();
    const post = window.fetch('/api/write-during-frame', { method: 'POST' });
    await shell.answer(1, status(2, 'direct', { yes: 'owed' }));
    expect(connections.pageWritesHeld()).toBe(true);
    expect(shell.calls).toHaveLength(2);

    // A cross-origin frame added while held makes no withdrawal call.
    const foreignFrame = document.createElement('iframe');
    foreignFrame.setAttribute('src', 'https://sandbox.avibe.bot/frame');
    document.body.appendChild(foreignFrame);
    await settle();
    expect(shell.calls).toHaveLength(2);
    foreignFrame.remove();

    // A same-origin frame added while held makes exactly one plain direct.status
    // call (no params) and disconnects the observer; a second frame makes no extra call.
    const showFrame1 = document.createElement('iframe');
    showFrame1.setAttribute('src', '/show/s1/');
    document.body.appendChild(showFrame1);
    await settle();
    expect(shell.calls).toHaveLength(3);
    expect(shell.calls[2].hasParams).toBe(false);
    expect(disconnectSpy).toHaveBeenCalledTimes(1);

    const showFrame2 = document.createElement('iframe');
    showFrame2.setAttribute('src', '/show/s2/');
    document.body.appendChild(showFrame2);
    await settle();
    expect(shell.calls).toHaveLength(3);

    // Observing the withdrawal answer (higher sequence, tunnel, no yes: owed) ends the write hold.
    await shell.answer(2, status(3, 'tunnel'));
    await post;
    expect(connections.pageWritesHeld()).toBe(false);
    expect(rawFetch).toHaveBeenCalledTimes(1);
    showFrame1.remove();
    showFrame2.remove();

    // Enter another write hold, then release normally: the observer is disconnected
    // on release, and adding a same-origin frame afterward makes no status call.
    hideAndShow();
    await shell.answer(3, status(4, 'direct', { yes: 'owed' }));
    expect(connections.pageWritesHeld()).toBe(true);
    const disconnectsBeforeRelease = disconnectSpy.mock.calls.length;

    shell.emit(status(5, 'direct'));
    expect(connections.pageWritesHeld()).toBe(false);
    expect(disconnectSpy.mock.calls.length).toBe(disconnectsBeforeRelease + 1);

    const lateFrame = document.createElement('iframe');
    lateFrame.setAttribute('src', '/show/after-release/');
    document.body.appendChild(lateFrame);
    await settle();
    expect(shell.calls).toHaveLength(4);
    lateFrame.remove();
  });

  it('withdraws immediately if a same-origin frame mounted while the return status was still pending', async () => {
    const shell = installShell({ direct: 4 });
    const { native, connections } = await load();
    expect(native.nativeDirectBaselineState()).toBe('pending');
    await shell.answer(0, status(1, 'tunnel'));

    // Return read goes out with writes: held (no frame mounted yet).
    hideAndShow();
    expect(shell.calls[1].params).toEqual({ writes: 'held' });

    // Frame mounts while direct.status is still in flight.
    const frame = document.createElement('iframe');
    frame.setAttribute('src', '/show/mid-return/');
    document.body.appendChild(frame);

    // Return answers yes: owed -> immediately sends one plain direct.status withdrawal.
    await shell.answer(1, status(2, 'direct', { yes: 'owed' }));
    expect(shell.calls).toHaveLength(3);
    expect(shell.calls[2].hasParams).toBe(false);
    await shell.answer(2, status(3, 'tunnel'));
    expect(connections.pageWritesHeld()).toBe(false);
    frame.remove();
  });
});
