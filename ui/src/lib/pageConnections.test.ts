/** @vitest-environment jsdom */

import { afterEach, describe, expect, it, vi } from 'vitest';

const originalFetch = window.fetch;

afterEach(() => {
  window.fetch = originalFetch;
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  vi.resetModules();
});

describe('Android request route observation', () => {
  it.each(['standard', 'late compatibility'])('observes the first response on %s without holding or wrapping it', async (mode) => {
    const bridge = { contract: 1, platform: 'android', capabilities: {}, call: vi.fn(), on: vi.fn() };
    if (mode === 'standard') vi.stubGlobal('avibeNative', bridge);
    else vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue('AvibeAndroidCompat/1');
    const direct = new Response('body', { headers: { 'X-Avibe-Via': 'direct' } });
    const other = new Response(null, { headers: { 'X-Avibe-Via': 'other' } });
    const fetch = vi.fn().mockResolvedValueOnce(direct).mockResolvedValue(other);
    window.fetch = fetch;
    await import('./apiClient/directHandover');
    const connections = await import('./pageConnections');
    const { latestRequestVia, pageVia, setLiveStreamVia } = await import('./liveStreamVia');
    const release = connections.holdPageRequests();
    try {
      const pending = window.fetch('/api/session');
      expect(fetch).toHaveBeenCalledTimes(1);
      expect(connections.pageCanHoldWrites()).toBe(false);
      expect(connections.pageConnectionsQuiet()).toBe(true);
      expect(await pending).toBe(direct);
      expect(latestRequestVia()).toBe('direct');
      if (mode === 'late compatibility') {
        vi.stubGlobal('avibeAndroidVoice', bridge);
        const { ANDROID_COMPAT_BRIDGE_READY } = await import('./native');
        window.dispatchEvent(new Event(ANDROID_COMPAT_BRIDGE_READY));
      }
      setLiveStreamVia('direct');
      expect(pageVia()).toBe('direct');
      await window.fetch('https://other.example/');
      expect(pageVia()).toBe('direct');
      await window.fetch('/api/session');
      expect(pageVia()).toBe('other');
    } finally {
      release();
    }
  });
});

describe('page connections', () => {
  it('keeps no socket where no hand-over can happen', async () => {
    const connections = await import('./pageConnections');
    const socket = { readyState: 1, addEventListener: vi.fn() } as unknown as WebSocket;
    connections.trackPageSocket(socket);
    expect(connections.pageConnectionsQuiet()).toBe(true);
    expect(socket.addEventListener).not.toHaveBeenCalled();
  });

  it('says what keeps the page busy, the longest-lived first', async () => {
    let finish: (response: Response) => void = () => {};
    window.fetch = vi.fn(() => new Promise<Response>((resolve) => { finish = resolve; })) as typeof window.fetch;
    const connections = await import('./pageConnections');
    connections.installPageFetchCounting();
    expect(connections.pageConnectionsHeldBy()).toBeNull();

    const pending = window.fetch('/api/inbox');
    await Promise.resolve();
    expect(connections.pageConnectionsHeldBy()).toBe('request');
    const socket = { readyState: 1, addEventListener: vi.fn() } as unknown as WebSocket;
    connections.trackPageSocket(socket);
    expect(connections.pageConnectionsHeldBy()).toBe('socket');
    const frame = document.createElement('iframe');
    frame.setAttribute('src', '/show/s1/');
    document.body.appendChild(frame);
    expect(connections.pageConnectionsHeldBy()).toBe('frame');

    frame.remove();
    expect(connections.pageConnectionsHeldBy()).toBe('socket');
    (socket as { readyState: number }).readyState = 3;
    expect(connections.pageConnectionsHeldBy()).toBe('request');
    finish(new Response(null, { status: 204 }));
    await pending;
    expect(connections.pageConnectionsHeldBy()).toBeNull();
    expect(connections.pageConnectionsQuiet()).toBe(true);
  });

  it('holds new requests until every overlapping hold has ended, whichever ends first', async () => {
    const original = vi.fn(async () => new Response(null, { status: 204 }));
    window.fetch = original as typeof window.fetch;
    const connections = await import('./pageConnections');
    connections.installPageFetchCounting();
    const sent = async () => {
      for (let n = 0; n < 5; n += 1) await Promise.resolve();
      return original.mock.calls.length;
    };

    // A hand-over's hold, then a return's inside it, which ends first.
    const endHandover = connections.holdPageRequests();
    const endReturn = connections.holdPageRequests();
    const first = window.fetch('/api/one');
    expect(await sent()).toBe(0);
    endReturn();
    const second = window.fetch('/api/two');
    expect(await sent()).toBe(0);
    endHandover();
    expect(await sent()).toBe(2);
    await Promise.all([first, second]);

    // The other order, and a hold that opens while a request waits.
    const endA = connections.holdPageRequests();
    const third = window.fetch('/api/three');
    const endB = connections.holdPageRequests();
    endA();
    expect(await sent()).toBe(2);
    endB();
    expect(await sent()).toBe(3);
    await third;
    // Ending one twice ends nothing else.
    const endC = connections.holdPageRequests();
    endB();
    const fourth = window.fetch('/api/four');
    expect(await sent()).toBe(3);
    endC();
    expect(await sent()).toBe(4);
    await fourth;
  });

  it('lets a session read that waited out a hold say how long the hold was', async () => {
    const original = vi.fn(async () => new Response(null, { status: 204 }));
    window.fetch = original as typeof window.fetch;
    const connections = await import('./pageConnections');
    const report = await import('./pageReport');
    const { apiFetch } = await import('./apiFetch');
    connections.installPageFetchCounting();
    const stop = report.setPageWhyReader(() => 'no_path');
    const sentHeader = () => {
      const [, init] = original.mock.calls.at(-1) as unknown as [unknown, RequestInit];
      return { word: new Headers(init.headers).get('X-Avibe-Page'), mode: init.mode };
    };

    // A return: the hold opens, the stream's session read is made at once,
    // and the hold ends when the shell answers.
    const end = connections.holdPageRequests();
    const read = apiFetch('/api/session', { cache: 'no-store' });
    for (let n = 0; n < 5; n += 1) await Promise.resolve();
    expect(original).not.toHaveBeenCalled();
    report.notePageHold(250);
    end();
    await read;
    expect(original).toHaveBeenCalledTimes(1);
    expect(sentHeader()).toEqual({ word: 'no_path;hold=250', mode: 'same-origin' });
    // Said once.
    await apiFetch('/api/session');
    expect(sentHeader()).toEqual({ word: null, mode: undefined });
    stop();
  });

  it('notes the first answer the instance makes to a request sent after a return\'s hold', async () => {
    vi.useFakeTimers();
    try {
      vi.setSystemTime(10_000);
      const pending: Array<(word: string | null) => void> = [];
      window.fetch = vi.fn(() => new Promise<Response>((resolve) => {
        pending.push((word) => resolve(
          new Response(null, { status: 204, headers: word ? { 'X-Avibe-Via': word } : {} }),
        ));
      })) as typeof window.fetch;
      const connections = await import('./pageConnections');
      const report = await import('./pageReport');
      connections.installPageFetchCounting();
      const stop = report.setPageWhyReader(() => 'no_path');
      expect(report.takePageReport()).toBe('no_path');

      // Sent before the return: its answer is not the return's first.
      const before = window.fetch('/api/inbox');
      await vi.advanceTimersByTimeAsync(0);
      // The return began at 10 000 and held its requests for 300 ms.
      vi.setSystemTime(10_300);
      connections.expectReturnAnswer(10_000, 300);
      const unsaid = window.fetch('/assets/app.js');
      const first = window.fetch('/api/session');
      const second = window.fetch('/api/topic-list');
      await vi.advanceTimersByTimeAsync(0);
      expect(pending).toHaveLength(4);

      vi.setSystemTime(10_500);
      pending[0]('other');
      await before;
      // An answer the instance did not make for this session says nothing.
      pending[1](null);
      await unsaid;
      expect(report.takePageReport()).toBeNull();

      vi.setSystemTime(10_742);
      pending[2]('direct');
      await first;
      vi.setSystemTime(10_900);
      pending[3]('other');
      await second;
      expect(report.takePageReport()).toBe('no_path;first=742;via=direct;held=300');
      expect(report.takePageReport()).toBeNull();
      stop();
    } finally {
      vi.useRealTimers();
    }
  });

  it('forgets a socket when it closes', async () => {
    window.fetch = vi.fn(async () => new Response(null, { status: 204 })) as typeof window.fetch;
    const connections = await import('./pageConnections');
    connections.installPageFetchCounting();
    let onClose: () => void = () => {};
    const socket = {
      readyState: 1,
      addEventListener: (_type: string, listener: () => void) => { onClose = listener; },
    } as unknown as WebSocket;
    connections.trackPageSocket(socket);
    expect(connections.pageConnectionsQuiet()).toBe(false);
    onClose();
    expect(connections.pageConnectionsQuiet()).toBe(true);
  });

  it('hears on each answer how that request arrived', async () => {
    const answers = ['other', 'direct', null];
    window.fetch = vi.fn(async () => {
      const word = answers.shift();
      return new Response(null, { status: 204, headers: word ? { 'X-Avibe-Via': word } : {} });
    }) as typeof window.fetch;
    const connections = await import('./pageConnections');
    const page = await import('./liveStreamVia');
    connections.installPageFetchCounting();
    expect(page.latestRequestVia()).toBeNull();
    await window.fetch('/api/session');
    expect(page.latestRequestVia()).toBe('other');
    await window.fetch('/api/inbox');
    expect(page.latestRequestVia()).toBe('direct');
    // An answer that does not say leaves the last word standing.
    await window.fetch('/assets/app.js');
    expect(page.latestRequestVia()).toBe('direct');
  });

  it('does not take another origin\'s answer for the instance\'s word', async () => {
    window.fetch = vi.fn(async () => new Response(null, { status: 204, headers: { 'X-Avibe-Via': 'direct' } })) as typeof window.fetch;
    const connections = await import('./pageConnections');
    const page = await import('./liveStreamVia');
    connections.installPageFetchCounting();
    await window.fetch('https://elsewhere.example/api/session');
    expect(page.latestRequestVia()).toBeNull();
  });

  it('holds only same-origin non-reads during a write hold, including Request objects', async () => {
    const original = vi.fn(async () => new Response(null, { status: 204 }));
    window.fetch = original as typeof window.fetch;
    const connections = await import('./pageConnections');
    connections.installPageFetchCounting();
    const flush = async () => {
      for (let n = 0; n < 6; n += 1) await Promise.resolve();
    };

    const endWrites = connections.holdPageWrites();
    expect(connections.pageWritesHeld()).toBe(true);

    const getReq = window.fetch('/api/inbox');
    const headReq = window.fetch('/api/inbox', { method: 'head' });
    const crossOriginPost = window.fetch('https://elsewhere.example/api/items', { method: 'POST' });
    const postReq = window.fetch('/api/items', { method: 'POST' });
    const putReq = window.fetch('/api/items/1', { method: 'put' });
    const deleteReq = window.fetch('/api/items/1', { method: 'DELETE' });
    const patchReq = window.fetch('/api/items/1', { method: 'PATCH' });
    const requestPost = window.fetch(new Request(new URL('/api/items', window.location.href), { method: 'POST' }));
    const requestOverridePost = window.fetch(
      new Request(new URL('/api/items', window.location.href), { method: 'GET' }),
      { method: 'POST' },
    );

    await flush();
    expect(original).toHaveBeenCalledTimes(3);
    await Promise.all([getReq, headReq, crossOriginPost]);

    endWrites();
    expect(connections.pageWritesHeld()).toBe(false);
    await Promise.all([postReq, putReq, deleteReq, patchReq, requestPost, requestOverridePost]);
    expect(original).toHaveBeenCalledTimes(9);
  });

  it('composes overlapping request holds and write holds in either release order', async () => {
    const original = vi.fn(async () => new Response(null, { status: 204 }));
    window.fetch = original as typeof window.fetch;
    const connections = await import('./pageConnections');
    connections.installPageFetchCounting();
    const sent = async () => {
      for (let n = 0; n < 6; n += 1) await Promise.resolve();
      return original.mock.calls.length;
    };

    // Hand-over / return hold ends while write hold is still open: GET goes, POST waits.
    const endRequests = connections.holdPageRequests();
    const endWrites = connections.holdPageWrites();
    const read = window.fetch('/api/read');
    const write = window.fetch('/api/write', { method: 'POST' });
    expect(await sent()).toBe(0);
    endRequests();
    expect(await sent()).toBe(1);
    await read;
    endWrites();
    expect(await sent()).toBe(2);
    await write;

    // Write hold ends while hand-over hold is still open: both wait for hand-over hold.
    const endHandover = connections.holdPageRequests();
    const endWrites2 = connections.holdPageWrites();
    const read2 = window.fetch('/api/read-2');
    const write2 = window.fetch('/api/write-2', { method: 'POST' });
    expect(await sent()).toBe(2);
    endWrites2();
    expect(await sent()).toBe(2);
    endHandover();
    expect(await sent()).toBe(4);
    await Promise.all([read2, write2]);

    // A new all-request hold opens while a POST waits on a write hold: ending
    // the write hold must not let the POST pass before the all-request hold ends.
    const endWrites3 = connections.holdPageWrites();
    const write3 = window.fetch('/api/write-3', { method: 'POST' });
    expect(await sent()).toBe(4);
    const endReturn = connections.holdPageRequests();
    endWrites3();
    expect(await sent()).toBe(4);
    endReturn();
    expect(await sent()).toBe(5);
    await write3;
  });

  it('reports pageCanHoldWrites accurately for wrapper, socket, frame, and service worker', async () => {
    window.fetch = vi.fn(async () => new Response(null, { status: 204 })) as typeof window.fetch;
    const connections = await import('./pageConnections');
    expect(connections.pageCanHoldWrites()).toBe(false);

    connections.installPageFetchCounting();
    expect(connections.pageCanHoldWrites()).toBe(true);

    // Tracked open socket prevents claiming writes held; closing restores it.
    let onClose: () => void = () => {};
    const socket = {
      readyState: 1,
      addEventListener: (_type: string, listener: () => void) => { onClose = listener; },
    } as unknown as WebSocket;
    connections.trackPageSocket(socket);
    expect(connections.pageCanHoldWrites()).toBe(false);
    (socket as { readyState: number }).readyState = 3;
    onClose();
    expect(connections.pageCanHoldWrites()).toBe(true);

    // Cross-origin frame does not block; same-origin frame does.
    const foreignFrame = document.createElement('iframe');
    foreignFrame.setAttribute('src', 'https://sandbox.avibe.bot/frame');
    document.body.appendChild(foreignFrame);
    expect(connections.pageCanHoldWrites()).toBe(true);
    foreignFrame.remove();

    const sameOriginFrame = document.createElement('iframe');
    sameOriginFrame.setAttribute('src', '/show/s1/');
    document.body.appendChild(sameOriginFrame);
    expect(connections.pageCanHoldWrites()).toBe(false);
    sameOriginFrame.remove();
    expect(connections.pageCanHoldWrites()).toBe(true);

    // Active service worker controller prevents claiming writes held.
    const originalSw = Object.getOwnPropertyDescriptor(navigator, 'serviceWorker');
    Object.defineProperty(navigator, 'serviceWorker', {
      configurable: true,
      value: { controller: {} },
    });
    try {
      expect(connections.pageCanHoldWrites()).toBe(false);
      Object.defineProperty(navigator, 'serviceWorker', {
        configurable: true,
        value: { controller: null },
      });
      expect(connections.pageCanHoldWrites()).toBe(true);
    } finally {
      if (originalSw) Object.defineProperty(navigator, 'serviceWorker', originalSw);
      else Reflect.deleteProperty(navigator, 'serviceWorker');
    }
  });
});
