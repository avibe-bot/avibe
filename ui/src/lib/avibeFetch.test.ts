import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('./apiFetch', () => ({
  apiFetch: vi.fn(),
}));

const loadModules = async () => {
  const { apiFetch } = await import('./apiFetch');
  const avibe = await import('./avibeFetch');
  return { ...avibe, apiFetch: vi.mocked(apiFetch) };
};

beforeEach(() => {
  vi.resetModules();
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe('avibeFetch', () => {
  // ui/design: composer/voice-consent/*
  it('drops the voice token once this account takes back its yes, and mints none after', async () => {
    const { apiFetch, avibeFetch, primeCloudToken, CloudUnavailableError } = await loadModules();
    const { noteVoiceStatus } = await import('./voiceConsent');
    noteVoiceStatus({ available: true, consent: 'granted' });
    apiFetch.mockReset();
    apiFetch.mockResolvedValue(Response.json({
      token: 'held',
      base_url: 'https://example.test',
      expires_at: Math.floor(Date.now() / 1000) + 3600,
    }));
    const send = vi.fn().mockResolvedValue(Response.json({ text: 'ok' }));
    vi.stubGlobal('fetch', send);
    await avibeFetch('/api/cloud/audio/transcriptions');
    expect(send).toHaveBeenCalledTimes(1);

    // Said no here, or on another device (the event stream re-reads the answer).
    noteVoiceStatus({ available: true, consent: 'declined' });
    primeCloudToken();
    await expect(avibeFetch('/api/cloud/audio/transcriptions')).rejects.toBeInstanceOf(CloudUnavailableError);
    expect(send).toHaveBeenCalledTimes(1);
    expect(apiFetch).toHaveBeenCalledTimes(1);
  });

  it('honors the caller deadline while a shared token request is pending', async () => {
    const { apiFetch, avibeFetch } = await loadModules();
    apiFetch.mockReset();
    apiFetch.mockImplementation(() => new Promise<Response>(() => undefined));
    const controller = new AbortController();
    const request = avibeFetch('/api/cloud/audio/transcriptions', {
      signal: controller.signal,
    });

    controller.abort(new DOMException('timed out', 'TimeoutError'));

    await expect(request).rejects.toMatchObject({ name: 'TimeoutError' });
    expect(apiFetch).toHaveBeenCalledWith('/api/cloud/token', {
      signal: expect.any(AbortSignal),
      unanswered: 'fail',
    });
  });

  it('evicts a stalled shared mint after its caller-independent deadline', async () => {
    vi.useFakeTimers();
    const {
      apiFetch,
      avibeFetch,
      CLOUD_TOKEN_MINT_TIMEOUT_MS,
      CloudUnavailableError,
    } = await loadModules();
    expect(CLOUD_TOKEN_MINT_TIMEOUT_MS).toBeLessThanOrEqual(10_000);
    apiFetch.mockReset();
    apiFetch
      // Intentionally ignore abort to prove the shared promise itself expires.
      .mockImplementationOnce(() => new Promise<Response>(() => undefined))
      .mockResolvedValueOnce(Response.json({
        token: 'recovered',
        base_url: 'https://example.test',
        expires_at: Math.floor(Date.now() / 1000) + 3600,
      }));
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(Response.json({ text: 'ok' })));

    const stalled = avibeFetch('/api/cloud/audio/transcriptions');
    const stalledResult = expect(stalled).rejects.toBeInstanceOf(CloudUnavailableError);
    await vi.advanceTimersByTimeAsync(CLOUD_TOKEN_MINT_TIMEOUT_MS);

    await stalledResult;
    await expect(avibeFetch('/api/cloud/audio/transcriptions')).resolves.toMatchObject({
      status: 200,
    });
    expect(apiFetch).toHaveBeenCalledTimes(2);
  });

  it('does not let one waiter abort the shared token request', async () => {
    const { apiFetch, avibeFetch } = await loadModules();
    let resolveToken!: (response: Response) => void;
    apiFetch.mockReset();
    apiFetch.mockImplementation(
      () => new Promise<Response>((resolve) => {
        resolveToken = resolve;
      }),
    );
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(Response.json({ text: 'ok' })));
    const firstController = new AbortController();
    const secondController = new AbortController();

    const first = avibeFetch('/api/cloud/audio/transcriptions', {
      signal: firstController.signal,
    });
    const second = avibeFetch('/api/cloud/audio/transcriptions', {
      signal: secondController.signal,
    });
    firstController.abort(new DOMException('first timed out', 'TimeoutError'));
    await expect(first).rejects.toMatchObject({ name: 'TimeoutError' });

    resolveToken(Response.json({
      token: 'shared',
      base_url: 'https://example.test',
      expires_at: Math.floor(Date.now() / 1000) + 3600,
    }));

    await expect(second).resolves.toMatchObject({ status: 200 });
    expect(apiFetch).toHaveBeenCalledTimes(1);
    expect(fetch).toHaveBeenCalledTimes(1);
  });

  it('marks token refresh failure as post-upload unavailability', async () => {
    const { apiFetch, avibeFetch, CloudUnavailableError } = await loadModules();
    apiFetch.mockReset();
    apiFetch
      .mockResolvedValueOnce(Response.json({
        token: 'initial',
        base_url: 'https://example.test',
        expires_at: Math.floor(Date.now() / 1000) + 3600,
      }))
      .mockResolvedValueOnce(new Response(null, { status: 503 }));
    vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce(
      new Response(null, { status: 401 }),
    ));

    const error = await avibeFetch('/api/cloud/audio/transcriptions').catch((cause) => cause);

    expect(error).toBeInstanceOf(CloudUnavailableError);
    expect(error).toMatchObject({ uploadStarted: true });
    expect(apiFetch).toHaveBeenCalledTimes(2);
    expect(fetch).toHaveBeenCalledTimes(1);
  });

  it('exposes both HTTP attempts around an internal 401 refresh', async () => {
    const { apiFetch, avibeFetch } = await loadModules();
    const onAttempt = vi.fn();
    apiFetch.mockReset();
    apiFetch
      .mockResolvedValueOnce(Response.json({
        token: 'initial',
        base_url: 'https://example.test',
        expires_at: Math.floor(Date.now() / 1000) + 3600,
      }))
      .mockResolvedValueOnce(Response.json({
        token: 'refreshed',
        base_url: 'https://example.test',
        expires_at: Math.floor(Date.now() / 1000) + 3600,
      }));
    vi.stubGlobal('fetch', vi.fn()
      .mockResolvedValueOnce(new Response(null, { status: 401 }))
      .mockResolvedValueOnce(Response.json({ text: 'ok' })));

    await expect(avibeFetch('/api/cloud/audio/transcriptions', {
      onAttempt,
    })).resolves.toMatchObject({ status: 200 });

    expect(onAttempt.mock.calls.map(([event]) => event)).toEqual([
      { phase: 'started', attempt: 1 },
      { phase: 'response', attempt: 1, status: 401, elapsedMs: expect.any(Number) },
      { phase: 'started', attempt: 2 },
      { phase: 'response', attempt: 2, status: 200, elapsedMs: expect.any(Number) },
    ]);
  });

  it('builds each attempt\'s body for the capabilities of the token it carries', async () => {
    const { apiFetch, avibeFetch } = await loadModules();
    apiFetch.mockReset();
    apiFetch
      .mockResolvedValueOnce(Response.json({
        token: 'initial',
        base_url: 'https://example.test',
        expires_at: Math.floor(Date.now() / 1000) + 3600,
      }))
      .mockResolvedValueOnce(Response.json({
        token: 'refreshed',
        base_url: 'https://example.test',
        expires_at: Math.floor(Date.now() / 1000) + 3600,
        capabilities: ['dictation_context'],
      }));
    const fetch = vi.fn()
      .mockResolvedValueOnce(new Response(null, { status: 401 }))
      .mockResolvedValueOnce(Response.json({ text: 'ok' }));
    vi.stubGlobal('fetch', fetch);

    await expect(avibeFetch('/api/cloud/voice/dictations', {
      method: 'POST',
      bodyFor: (capabilities) => capabilities.join(',') || 'none',
    })).resolves.toMatchObject({ status: 200 });

    expect(fetch.mock.calls.map(([, init]) => (init as RequestInit).body)).toEqual(['none', 'dictation_context']);
  });

  it.each([
    ['keeps only string capabilities', ['realtime_reply_context', 7, null], ['realtime_reply_context']],
    ['treats a missing field as no capabilities', undefined, []],
    ['treats a non-array field as no capabilities', 'realtime_reply_context', []],
  ])('%s of the token that opened a WebSocket', async (_case, capabilities, expected) => {
    const { apiFetch, openAvibeWebSocket } = await loadModules();
    apiFetch.mockReset();
    apiFetch.mockResolvedValueOnce(Response.json({
      token: 'tok',
      base_url: 'https://example.test',
      expires_at: Math.floor(Date.now() / 1000) + 3600,
      ...(capabilities === undefined ? {} : { capabilities }),
    }));
    const opened: Array<[string, string]> = [];
    vi.stubGlobal('WebSocket', class {
      constructor(url: string, protocol: string) {
        opened.push([url, protocol]);
      }
    });

    const connection = await openAvibeWebSocket('/api/cloud/voice/realtime', 'avibe-asr-v1');

    expect(opened).toEqual([['wss://example.test/api/cloud/voice/realtime', 'avibe-asr-v1.tok']]);
    expect(connection.capabilities).toEqual(expected);
  });

  it('drops the token a failed socket carried and mints a new one, once', async () => {
    const { apiFetch, openAvibeWebSocket } = await loadModules();
    const tokenResponse = (token: string) => Response.json({
      token,
      base_url: 'https://example.test',
      expires_at: Math.floor(Date.now() / 1000) + 3600,
    });
    apiFetch.mockReset();
    apiFetch
      .mockResolvedValueOnce(tokenResponse('refused'))
      .mockResolvedValueOnce(tokenResponse('fresh'));
    const opened: string[] = [];
    vi.stubGlobal('WebSocket', class {
      constructor(_url: string, protocol: string) {
        opened.push(protocol);
      }
    });

    const first = await openAvibeWebSocket('/api/cloud/voice/realtime', 'avibe-asr-v1');
    first.invalidate?.();
    // A second report about the same token mints nothing more.
    first.invalidate?.();
    await vi.waitFor(() => expect(apiFetch).toHaveBeenCalledTimes(2));
    await openAvibeWebSocket('/api/cloud/voice/realtime', 'avibe-asr-v1');

    expect(opened).toEqual(['avibe-asr-v1.refused', 'avibe-asr-v1.fresh']);
    expect(apiFetch).toHaveBeenCalledTimes(2);
  });

  it('injects a single preconnect link per cloud origin on mint and deduplicates across refreshes', async () => {
    type FakeLink = {
      rel: string;
      href: string;
      isConnected: boolean;
      parentNode: unknown;
      getAttribute: (name: string) => string | null;
    };
    const links: FakeLink[] = [];
    const head = {
      appendChild: vi.fn((node: FakeLink) => {
        node.isConnected = true;
        node.parentNode = head;
        links.push(node);
        return node;
      }),
      querySelectorAll: vi.fn((selector: string) => (
        selector === 'link[rel="preconnect"]'
          ? links.filter((link) => link.isConnected && link.rel === 'preconnect')
          : []
      )),
    };
    vi.stubGlobal('document', {
      head,
      createElement: vi.fn((tag: string): FakeLink => {
        expect(tag).toBe('link');
        const el: FakeLink = {
          rel: '',
          href: '',
          isConnected: false,
          parentNode: null,
          getAttribute: (name: string) => (name === 'href' ? el.href : name === 'rel' ? el.rel : null),
        };
        return el;
      }),
    });

    const { apiFetch, avibeFetch, forgetCloudToken } = await loadModules();
    apiFetch.mockReset();
    apiFetch
      .mockResolvedValueOnce(Response.json({
        token: 'tok-1',
        base_url: 'https://cloud.example.test/prefix',
        expires_at: Math.floor(Date.now() / 1000) + 3600,
      }))
      .mockResolvedValueOnce(Response.json({
        token: 'tok-2',
        base_url: 'https://cloud.example.test/other',
        expires_at: Math.floor(Date.now() / 1000) + 3600,
      }))
      .mockResolvedValueOnce(Response.json({
        token: 'tok-3',
        base_url: 'https://cloud.example.test',
        expires_at: Math.floor(Date.now() / 1000) + 3600,
      }));
    vi.stubGlobal('fetch', vi.fn()
      .mockResolvedValueOnce(new Response(null, { status: 401 }))
      .mockResolvedValueOnce(Response.json({ text: 'ok' }))
      .mockResolvedValueOnce(Response.json({ text: 'ok-2' })));

    await avibeFetch('/api/cloud/audio/transcriptions');
    expect(links).toHaveLength(1);
    expect(links[0]).toMatchObject({ rel: 'preconnect', href: 'https://cloud.example.test' });

    // If the link is removed from document.head, a subsequent mint cleanly re-adds it.
    links[0].isConnected = false;
    links[0].parentNode = null;
    forgetCloudToken();
    await avibeFetch('/api/cloud/audio/transcriptions');
    expect(links.filter((link) => link.isConnected)).toHaveLength(1);
    expect(head.appendChild).toHaveBeenCalledTimes(2);
  });

  it('tops up an expired token and refreshes a stale preconnect on visibilitychange even when document.hasFocus() is false (iOS WKWebView)', async () => {
    vi.useFakeTimers();
    const docListeners = new Map<string, Set<() => void>>();
    const winListeners = new Map<string, Set<() => void>>();
    type FakeLink = {
      rel: string;
      href: string;
      isConnected: boolean;
      parentNode: unknown;
      getAttribute: (name: string) => string | null;
      remove: () => void;
    };
    const links: FakeLink[] = [];
    const head = {
      appendChild: vi.fn((node: FakeLink) => {
        node.isConnected = true;
        node.parentNode = head;
        links.push(node);
        return node;
      }),
      querySelectorAll: vi.fn((selector: string) => (
        selector === 'link[rel="preconnect"]'
          ? links.filter((link) => link.isConnected && link.rel === 'preconnect')
          : []
      )),
    };
    let visibilityState: DocumentVisibilityState = 'hidden';
    vi.stubGlobal('window', {
      addEventListener: vi.fn((type: string, fn: () => void) => {
        let set = winListeners.get(type);
        if (!set) { set = new Set(); winListeners.set(type, set); }
        set.add(fn);
      }),
      removeEventListener: vi.fn((type: string, fn: () => void) => {
        winListeners.get(type)?.delete(fn);
      }),
      dispatchEvent: vi.fn(),
    });
    vi.stubGlobal('document', {
      head,
      get visibilityState() { return visibilityState; },
      hasFocus: () => false,
      addEventListener: vi.fn((type: string, fn: () => void) => {
        let set = docListeners.get(type);
        if (!set) { set = new Set(); docListeners.set(type, set); }
        set.add(fn);
      }),
      removeEventListener: vi.fn((type: string, fn: () => void) => {
        docListeners.get(type)?.delete(fn);
      }),
      createElement: vi.fn((): FakeLink => {
        const el: FakeLink = {
          rel: '',
          href: '',
          isConnected: false,
          parentNode: null,
          getAttribute: (name: string) => (name === 'href' ? el.href : name === 'rel' ? el.rel : null),
          remove: () => {
            el.isConnected = false;
            el.parentNode = null;
          },
        };
        return el;
      }),
    });

    const { apiFetch, primeCloudToken, CLOUD_PRECONNECT_REFRESH_IDLE_MS } = await loadModules();
    const { noteVoiceStatus } = await import('./voiceConsent');
    noteVoiceStatus({ available: true, consent: 'granted' });
    apiFetch.mockReset();
    apiFetch
      // First prewarm fails (e.g. local server busy on cold start); listeners must STILL be bound!
      .mockResolvedValueOnce(new Response(null, { status: 503 }))
      .mockResolvedValueOnce(Response.json({
        token: 'warm-1',
        base_url: 'https://cloud.example.test',
        expires_at: Math.floor(Date.now() / 1000) + 600,
      }))
      .mockResolvedValueOnce(Response.json({
        token: 'warm-2',
        base_url: 'https://cloud.example.test',
        expires_at: Math.floor(Date.now() / 1000) + 1800,
      }));

    primeCloudToken();
    await vi.advanceTimersByTimeAsync(0);
    expect(apiFetch).toHaveBeenCalledTimes(1);

    // App returns to foreground on iOS WKWebView (`visibilityState === 'visible'`, `hasFocus() === false`):
    // recovers from the failed initial prewarm immediately.
    visibilityState = 'visible';
    for (const listener of docListeners.get('visibilitychange') ?? []) listener();
    await vi.advanceTimersByTimeAsync(0);
    expect(apiFetch).toHaveBeenCalledTimes(2);
    expect(links.filter((l) => l.isConnected)).toHaveLength(1);
    expect(head.appendChild).toHaveBeenCalledTimes(1);

    // Calling primeCloudToken() on touch-down within 30 s does not churn the preconnect or mint again.
    primeCloudToken();
    await vi.advanceTimersByTimeAsync(0);
    expect(apiFetch).toHaveBeenCalledTimes(2);
    expect(head.appendChild).toHaveBeenCalledTimes(1);

    // After 30 s idle, returning to foreground or touching down refreshes the stale preconnect link
    // (still keeping 1 connected link, 0 extra token mints while token is fresh).
    vi.advanceTimersByTime(CLOUD_PRECONNECT_REFRESH_IDLE_MS);
    primeCloudToken();
    await vi.advanceTimersByTimeAsync(0);
    expect(apiFetch).toHaveBeenCalledTimes(2);
    expect(links.filter((l) => l.isConnected)).toHaveLength(1);
    expect(head.appendChild).toHaveBeenCalledTimes(2);

    // Once the token expires in background, visibilitychange re-mints it before first tap.
    vi.advanceTimersByTime(600_000);
    for (const listener of docListeners.get('visibilitychange') ?? []) listener();
    await vi.advanceTimersByTimeAsync(0);
    expect(apiFetch).toHaveBeenCalledTimes(3);
  });
});

