import i18n from 'i18next';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const remoteAuth = vi.hoisted(() => ({
  deferRemoteAuthRedirect: vi.fn(),
  reportRemoteAuthorizationState: vi.fn(),
  remoteLoginPath: vi.fn((target: string) => `/auth/login?next=${encodeURIComponent(target)}`),
}));

vi.mock('./remoteAuth', () => remoteAuth);

import { devicesApi } from '../components/devices/api';
import { replaceAuthorizedUsers } from '../features/permissions/api';
import { setPageWhyReader } from './pageReport';
import {
  apiFetch,
  isApiFetchDeadlineAbort,
  recoverRemoteAuthFromSessionProbe,
  withApiDeadline,
} from './apiFetch';
import { inFlightGetSince } from './inFlightGets';

describe('apiFetch and the page report', () => {
  let stopReport: () => void = () => {};
  const sent = () => {
    const [, init] = vi.mocked(fetch).mock.calls.at(-1) as [unknown, RequestInit];
    return { word: new Headers(init.headers).get('X-Avibe-Page'), mode: init.mode };
  };

  beforeEach(() => {
    vi.stubGlobal('window', {
      location: { href: 'https://instance.example/chat', origin: 'https://instance.example', pathname: '/chat', search: '' },
    });
    vi.stubGlobal('document', { cookie: 'vibe_csrf_token=token' });
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({ ok: true })));
  });

  afterEach(() => {
    stopReport();
    vi.unstubAllGlobals();
    vi.clearAllMocks();
  });

  it('sends the word on the page\'s own session read, which it makes same-origin', async () => {
    stopReport = setPageWhyReader(() => 'quiet_request');
    await apiFetch('/api/session');
    expect(sent()).toEqual({ word: 'quiet_request', mode: 'same-origin' });
    // Not due again: the read goes as it always did.
    await apiFetch(new URL('https://instance.example/api/session'), { cache: 'no-store' });
    expect(sent()).toEqual({ word: null, mode: undefined });
  });

  it('sends it on no other request', async () => {
    stopReport = setPageWhyReader(() => 'idle');
    // Another read, a write beside the CSRF header, another origin's session
    // read, a Request object, and a session read whose mode the caller chose.
    await apiFetch('/api/inbox');
    expect(sent()).toEqual({ word: null, mode: undefined });
    await apiFetch('/api/sessions/s1/mark-read', { method: 'POST' });
    expect(sent()).toEqual({ word: null, mode: undefined });
    await apiFetch('/api/session', { method: 'POST' });
    expect(sent()).toEqual({ word: null, mode: undefined });
    await apiFetch('https://elsewhere.example/api/session');
    expect(sent()).toEqual({ word: null, mode: undefined });
    await apiFetch('/api/session', { mode: 'cors' });
    expect(sent()).toEqual({ word: null, mode: 'cors' });
    // The word was not spent on any of them.
    await apiFetch('/api/session?fresh=1');
    expect(sent()).toEqual({ word: 'idle', mode: 'same-origin' });
  });

  it('changes nothing on a page that has no word', async () => {
    await apiFetch('/api/session');
    expect(sent()).toEqual({ word: null, mode: undefined });
  });
});

describe('apiFetch remote auth recovery', () => {
  beforeEach(() => {
    remoteAuth.deferRemoteAuthRedirect.mockReturnValue(true);
    vi.stubGlobal('window', {
      location: { pathname: '/inbox', search: '?filter=open', assign: vi.fn() },
    });
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    vi.clearAllMocks();
  });

  it.each([
    'remote_access_login_required',
    'remote_access_authorization_refresh_required',
  ])(
    'hands remote auth recovery error %s to the PWA auth gate',
    async (error) => {
      vi.stubGlobal(
        'fetch',
        vi.fn(async () => Response.json({ error }, { status: 401 })),
      );

      const response = await apiFetch(error === 'remote_access_login_required'
        ? '/api/sessions/example/browser-handovers' : '/api/inbox');

      expect(response.status).toBe(401);
      await vi.waitFor(() => expect(remoteAuth.reportRemoteAuthorizationState).toHaveBeenCalledWith(
        'login_required',
      ));
      expect(window.location.assign).not.toHaveBeenCalled();
    },
  );

  it('does not start remote auth for an unrelated 401', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => Response.json({ error: 'not_allowed' }, { status: 401 })),
    );

    await apiFetch('/api/inbox');

    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(remoteAuth.reportRemoteAuthorizationState).not.toHaveBeenCalled();
  });

  it.each([
    '/api/sessions/ses-1/attachments',
    '/api/sessions/ses-1/browser-handovers/hold/take-back',
  ])('replays %s with the cookie that replaced its rejected CSRF header', async (path) => {
    let cookie = 'vibe_csrf_token=stale-token';
    vi.stubGlobal('document', {
      get cookie() {
        return cookie;
      },
      set cookie(value: string) {
        cookie = value.includes('Max-Age=0') ? '' : value.split(';', 1)[0];
      },
    });
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const token = new Headers(init?.headers).get('X-Vibe-CSRF-Token');
      if (token === 'stale-token') {
        document.cookie = 'vibe_csrf_token=fresh-token; path=/';
        return Response.json({ ok: false, message: 'Forbidden: invalid csrf token' }, { status: 403 });
      }
      return Response.json({ ok: true }, { status: 201 });
    });
    vi.stubGlobal('fetch', fetchMock);

    const response = await apiFetch(path, {
      method: 'POST',
      ...(path.endsWith('/attachments') ? { body: new FormData() } : {}),
    });

    expect(response.status).toBe(201);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(new Headers(fetchMock.mock.calls[1][1]?.headers).get('X-Vibe-CSRF-Token')).toBe('fresh-token');
  });

  it('shares a CSRF refresh with mutations that start while the cookie is cleared', async () => {
    let cookie = 'vibe_csrf_token=stale-token';
    let resolveToken!: (response: Response) => void;
    vi.stubGlobal('document', {
      get cookie() {
        return cookie;
      },
      set cookie(value: string) {
        cookie = value.includes('Max-Age=0') ? '' : value.split(';', 1)[0];
      },
    });
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (input === '/api/csrf-token') {
        return new Promise<Response>((resolve) => {
          resolveToken = resolve;
        });
      }
      const token = new Headers(init?.headers).get('X-Vibe-CSRF-Token');
      if (token === 'stale-token') {
        cookie = '';
        return Response.json({ ok: false, message: 'Forbidden: invalid csrf token' }, { status: 403 });
      }
      return Response.json({ ok: true }, { status: 201 });
    });
    vi.stubGlobal('fetch', fetchMock);

    const retrying = apiFetch('/api/attachments', { method: 'POST', body: new FormData() });
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    const concurrent = apiFetch('/api/settings', { method: 'POST' });
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(fetchMock.mock.calls.filter(([input]) => input === '/api/csrf-token')).toHaveLength(1);

    document.cookie = 'vibe_csrf_token=fresh-token; path=/';
    resolveToken(Response.json({ csrf_token: 'fresh-token' }));

    await expect(Promise.all([retrying, concurrent])).resolves.toEqual([
      expect.objectContaining({ status: 201 }),
      expect.objectContaining({ status: 201 }),
    ]);
    expect(fetchMock.mock.calls.filter(([input]) => input === '/api/csrf-token')).toHaveLength(1);
  });

  it('rechecks a token cookie overwritten by another tab before replaying', async () => {
    let cookie = 'vibe_csrf_token=stale-token';
    let resolveToken!: (response: Response) => void;
    let mutationCalls = 0;
    const currentToken = () => cookie.startsWith('vibe_csrf_token=')
      ? cookie.slice('vibe_csrf_token='.length)
      : '';
    vi.stubGlobal('document', {
      get cookie() {
        return cookie;
      },
      set cookie(value: string) {
        cookie = value.includes('Max-Age=0') ? '' : value.split(';', 1)[0];
      },
    });
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (input === '/api/csrf-token') {
        return new Promise<Response>((resolve) => {
          resolveToken = resolve;
        });
      }
      mutationCalls += 1;
      const token = new Headers(init?.headers).get('X-Vibe-CSRF-Token');
      if (mutationCalls === 1) {
        cookie = '';
        return Response.json({ ok: false, message: 'Forbidden: invalid csrf token' }, { status: 403 });
      }
      return Response.json({ ok: token === currentToken() }, {
        status: token === currentToken() ? 201 : 403,
      });
    });
    vi.stubGlobal('fetch', fetchMock);

    const request = apiFetch('/api/attachments', { method: 'POST', body: new FormData() });
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    document.cookie = 'vibe_csrf_token=tab-a-token; path=/';
    resolveToken(Response.json({ csrf_token: 'tab-a-token' }));
    document.cookie = 'vibe_csrf_token=tab-b-token; path=/';

    await expect(request).resolves.toEqual(expect.objectContaining({ status: 201 }));
    expect(new Headers(fetchMock.mock.calls.at(-1)?.[1]?.headers).get('X-Vibe-CSRF-Token'))
      .toBe('tab-b-token');
  });

  it('does not retry an unrelated forbidden mutation', async () => {
    vi.stubGlobal('document', { cookie: 'vibe_csrf_token=token' });
    const fetchMock = vi.fn(async () =>
      Response.json({ ok: false, message: 'Forbidden' }, { status: 403 }),
    );
    vi.stubGlobal('fetch', fetchMock);

    const response = await apiFetch('/api/settings', { method: 'POST' });

    expect(response.status).toBe(403);
    expect(fetchMock).toHaveBeenCalledOnce();
  });

  it('honors the request signal while a shared CSRF request is pending', async () => {
    let resolveCsrf!: (response: Response) => void;
    const fetchMock = vi.fn(
      async (input: RequestInfo | URL) =>
        new Promise<Response>((resolve) => {
          expect(input).toBe('/api/csrf-token');
          resolveCsrf = resolve;
        }),
    );
    vi.stubGlobal('fetch', fetchMock);
    const controller = new AbortController();
    const request = apiFetch('/api/asr/transcribe', {
      method: 'POST',
      signal: controller.signal,
    });

    controller.abort(new DOMException('transcription timed out', 'TimeoutError'));

    await expect(request).rejects.toMatchObject({ name: 'TimeoutError' });
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // Let the shared mint settle so it cannot leak into later tests.
    resolveCsrf(Response.json({ csrf_token: 'token' }));
    await new Promise((resolve) => setTimeout(resolve, 0));
  });

  it('does not impose the voice deadline on callers without a signal', async () => {
    vi.useFakeTimers();
    let resolveCsrf!: (response: Response) => void;
    const fetchMock = vi.fn()
      .mockImplementationOnce(
        () => new Promise<Response>((resolve) => {
          resolveCsrf = resolve;
        }),
      )
      .mockResolvedValueOnce(Response.json({ ok: true }));
    vi.stubGlobal('fetch', fetchMock);

    const request = apiFetch('/api/settings', { method: 'POST' });
    await vi.advanceTimersByTimeAsync(4_001);
    expect(fetchMock).toHaveBeenCalledTimes(1);

    resolveCsrf(Response.json({ csrf_token: 'token' }));
    await expect(request).resolves.toMatchObject({ status: 200 });
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it('aborts a deadline-bound request without a caller signal', async () => {
    vi.useFakeTimers();
    let issuedSignal: AbortSignal | undefined;
    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL, init?: RequestInit) =>
        new Promise<Response>((_, reject) => {
          expect(input).toBe('/api/models/sources');
          issuedSignal = init?.signal ?? undefined;
          issuedSignal?.addEventListener('abort', () => reject(issuedSignal?.reason), { once: true });
        })),
    );

    const request = withApiDeadline(
      1_000,
      undefined,
      (signal) => apiFetch('/api/models/sources', { signal }),
    );
    const failure = request.catch((error: unknown) => error);
    await vi.advanceTimersByTimeAsync(999);
    expect(issuedSignal?.aborted).toBe(false);

    await vi.advanceTimersByTimeAsync(1);
    const error = await failure;
    expect(error).toMatchObject({ name: 'TimeoutError' });
    expect(isApiFetchDeadlineAbort(error)).toBe(true);
  });

  it('lets a caller abort before the deadline', async () => {
    vi.useFakeTimers();
    let issuedSignal: AbortSignal | undefined;
    vi.stubGlobal(
      'fetch',
      vi.fn((_input: RequestInfo | URL, init?: RequestInit) =>
        new Promise<Response>((_, reject) => {
          issuedSignal = init?.signal ?? undefined;
          issuedSignal?.addEventListener('abort', () => reject(issuedSignal?.reason), { once: true });
        })),
    );
    const controller = new AbortController();
    const callerReason = new DOMException('caller stopped waiting', 'TimeoutError');

    const request = withApiDeadline(
      1_000,
      controller.signal,
      (signal) => apiFetch('/api/models/sources', { signal }),
    );
    const rejected = expect(request).rejects.toBe(callerReason);
    controller.abort(callerReason);

    await rejected;
    expect(issuedSignal).not.toBe(controller.signal);
    expect(issuedSignal?.reason).toBe(callerReason);
    expect(isApiFetchDeadlineAbort(callerReason)).toBe(false);
  });

  it('rejects immediately with an AbortError when callerSignal is already aborted without a reason (WebKit < 15.4)', async () => {
    vi.useFakeTimers();
    const run = vi.fn();
    const signal = { aborted: true, reason: undefined } as unknown as AbortSignal;

    const error = await withApiDeadline(1_000, signal, run).catch((caught: unknown) => caught);

    expect(run).not.toHaveBeenCalled();
    expect(error).toBeInstanceOf(DOMException);
    expect((error as DOMException).name).toBe('AbortError');
    expect(isApiFetchDeadlineAbort(error)).toBe(false);
    expect(vi.getTimerCount()).toBe(0);
  });

  it.each([false, true])('recognizes WebKit abort copies with caller signal=%s', async (withCaller) => {
    vi.useFakeTimers();
    const failure = new DOMException('Fetch is aborted', 'AbortError');
    const operation = withApiDeadline(100, withCaller ? new AbortController().signal : undefined,
      (signal) => new Promise((_, reject) => signal.addEventListener('abort', () => reject(failure))));
    const caught = operation.catch((error: unknown) => error);
    await vi.advanceTimersByTimeAsync(100);
    expect(await caught).toBe(failure);
    expect(isApiFetchDeadlineAbort(failure)).toBe(true);
  });

  it('does not misclassify caller cancellation or an unrelated failure after the deadline', async () => {
    vi.useFakeTimers();
    const caller = new AbortController();
    const cancelled = new DOMException('Fetch is aborted', 'AbortError');
    const pending = withApiDeadline(100, caller.signal,
      (signal) => new Promise((_, reject) => signal.addEventListener('abort', () => reject(cancelled))));
    const caught = pending.catch((error: unknown) => error);
    caller.abort(new DOMException('caller timed out', 'TimeoutError'));
    await vi.advanceTimersByTimeAsync(200);
    expect(await caught).toBe(cancelled);
    expect(isApiFetchDeadlineAbort(cancelled)).toBe(false);
    const unrelated = new Error('parse failed');
    const late = withApiDeadline(100, undefined,
      () => new Promise((_, reject) => setTimeout(() => reject(unrelated), 200)));
    const lateCaught = late.catch((error: unknown) => error);
    await vi.advanceTimersByTimeAsync(200);
    expect(await lateCaught).toBe(unrelated);
    expect(isApiFetchDeadlineAbort(unrelated)).toBe(false);
  });

  it('fires the deadline while a shared CSRF fetch is in flight', async () => {
    vi.useFakeTimers();
    const fetchMock = vi.fn()
      .mockImplementationOnce(() => new Promise<Response>(() => undefined))
      .mockResolvedValueOnce(Response.json({ csrf_token: 'fresh-token' }))
      .mockResolvedValueOnce(Response.json({ ok: true }));
    vi.stubGlobal('fetch', fetchMock);

    const stalled = withApiDeadline(
      1_000,
      undefined,
      (signal) => apiFetch('/api/models/sources', { method: 'POST', signal }),
    );
    const rejected = expect(stalled).rejects.toMatchObject({ name: 'TimeoutError' });
    await vi.advanceTimersByTimeAsync(1_000);

    await rejected;
    await expect(apiFetch('/api/models/sources', { method: 'POST' })).resolves.toMatchObject({
      status: 200,
    });
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it.each([
    ['success', false, false],
    ['throw', false, true],
    ['success with a caller signal', true, false],
    ['throw with a caller signal', true, true],
  ])('disposes deadline resources after request %s', async (_label, withCaller, shouldThrow) => {
    vi.useFakeTimers();
    let issuedSignal: AbortSignal | undefined;
    const fetchError = new Error('request failed');
    vi.stubGlobal(
      'fetch',
      vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
        issuedSignal = init?.signal ?? undefined;
        if (shouldThrow) throw fetchError;
        return Response.json({ ok: true });
      }),
    );
    const controller = withCaller ? new AbortController() : null;
    const removeEventListener = controller
      ? vi.spyOn(controller.signal, 'removeEventListener')
      : null;

    const request = withApiDeadline(
      1_000,
      controller?.signal,
      (signal) => apiFetch('/api/models/sources', { signal }),
    );
    if (shouldThrow) {
      await expect(request).rejects.toBe(fetchError);
    } else {
      await expect(request).resolves.toMatchObject({ status: 200 });
    }

    expect(vi.getTimerCount()).toBe(0);
    expect(issuedSignal?.aborted).toBe(false);
    if (controller) {
      expect(issuedSignal).not.toBe(controller.signal);
      expect(removeEventListener).toHaveBeenCalledWith('abort', expect.any(Function));
      controller.abort(new DOMException('settled request', 'AbortError'));
      expect(issuedSignal?.aborted).toBe(false);
    }
  });

  it('evicts a stalled shared CSRF fetch after a deadline-bound caller aborts', async () => {
    const fetchMock = vi.fn()
      .mockImplementationOnce(() => new Promise<Response>(() => undefined))
      .mockResolvedValueOnce(Response.json({ csrf_token: 'fresh-token' }))
      .mockResolvedValueOnce(Response.json({ text: 'ok' }));
    vi.stubGlobal('fetch', fetchMock);
    const controller = new AbortController();

    const stalled = apiFetch('/api/asr/transcribe', {
      method: 'POST',
      signal: controller.signal,
    });
    const stalledResult = expect(stalled).rejects.toMatchObject({ name: 'TimeoutError' });
    controller.abort(new DOMException('transcription timed out', 'TimeoutError'));

    await stalledResult;
    await expect(apiFetch('/api/asr/transcribe', { method: 'POST' })).resolves.toMatchObject({
      status: 200,
    });
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it('sends a session probe answering an ended session to sign-in', async () => {
    // What vibe/ui_server.py api_session answers for a missing or expired session.
    await recoverRemoteAuthFromSessionProbe(Response.json({
      remote: true,
      authenticated: false,
    }));

    expect(remoteAuth.reportRemoteAuthorizationState).toHaveBeenCalledWith('login_required');
    expect(window.location.assign).not.toHaveBeenCalled();
  });

  it('reports login-required responses to the shared recovery owner', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        Response.json({ error: 'remote_access_login_required' }, { status: 401 }),
      ),
    );

    await apiFetch('/api/inbox');

    await vi.waitFor(() => expect(remoteAuth.reportRemoteAuthorizationState).toHaveBeenCalledWith(
      'login_required',
    ));
  });

  it('evicts a stalled shared CSRF refresh after a rejected mutation aborts', async () => {
    let cookie = 'vibe_csrf_token=stale-token';
    let tokenFetches = 0;
    let mutationCalls = 0;
    vi.stubGlobal('document', {
      get cookie() {
        return cookie;
      },
      set cookie(value: string) {
        cookie = value.includes('Max-Age=0') ? '' : value.split(';', 1)[0];
      },
    });
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (input === '/api/csrf-token') {
        tokenFetches += 1;
        if (tokenFetches === 1) {
          return new Promise<Response>(() => undefined);
        }
        document.cookie = 'vibe_csrf_token=fresh-token; path=/';
        return Response.json({ csrf_token: 'fresh-token' });
      }

      mutationCalls += 1;
      if (mutationCalls === 1) {
        cookie = '';
        return Response.json({ ok: false, message: 'Forbidden: invalid csrf token' }, { status: 403 });
      }
      const token = new Headers(init?.headers).get('X-Vibe-CSRF-Token');
      return Response.json({ ok: token === 'fresh-token' }, {
        status: token === 'fresh-token' ? 200 : 403,
      });
    });
    vi.stubGlobal('fetch', fetchMock);
    const controller = new AbortController();

    const stalled = apiFetch('/api/attachments', {
      method: 'POST',
      body: new FormData(),
      signal: controller.signal,
    });
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    const stalledResult = expect(stalled).rejects.toMatchObject({ name: 'TimeoutError' });
    controller.abort(new DOMException('upload timed out', 'TimeoutError'));

    await stalledResult;
    await expect(apiFetch('/api/settings', { method: 'POST' })).resolves.toMatchObject({
      status: 200,
    });
    expect(tokenFetches).toBe(2);
    expect(fetchMock).toHaveBeenCalledTimes(4);
  });
});

describe('message terminal hint at the HTTP boundary', () => {
  afterEach(() => vi.unstubAllGlobals());

  it.each([
    ['browser', {}],
    ['mac_app', { __AVIBE_DESKTOP_SHELL__: true }],
    ['iphone_app', { avibeNative: { contract: 1, platform: 'ios', capabilities: {}, call() {}, on() {} } }],
  ])('sends %s with an unchanged message body', async (terminal, bridge) => {
    vi.stubGlobal('window', { ...bridge, location: { pathname: '/inbox' } });
    vi.stubGlobal('document', { cookie: 'vibe_csrf_token=test' });
    const fetch = vi.fn(async () => Response.json({ ok: true }));
    vi.stubGlobal('fetch', fetch);
    const body = JSON.stringify({ text: '看看发布', metadata: { input: 'voice' } });
    await apiFetch('/api/sessions/ses_a/messages', { method: 'POST', body });
    const init = (fetch.mock.calls[0] as unknown as [string, RequestInit])[1];
    expect(new Headers(init.headers).get('X-Avibe-Input-Source')).toBe(terminal);
    expect(init.body).toBe(body);
    await apiFetch('/api/settings', { method: 'POST', body: '{}' });
    expect(new Headers((fetch.mock.calls[1] as unknown as [string, RequestInit])[1].headers).has('X-Avibe-Input-Source')).toBe(false);
  });

  it.each([
    ['zh-CN', 'zh'],
    ['en-US', 'en'],
  ])('forwards active app language %s as Accept-Language %s on session send routes', async (stored, expected) => {
    vi.stubGlobal('window', {
      location: { pathname: '/chat/ses_a' },
      localStorage: { getItem: (key: string) => (key === 'i18nextLng' ? stored : null) },
    });
    vi.stubGlobal('document', { cookie: 'vibe_csrf_token=test' });
    const fetch = vi.fn(async () => Response.json({ ok: true }));
    vi.stubGlobal('fetch', fetch);

    await apiFetch('/api/sessions/ses_a/messages', { method: 'POST', body: '{}' });
    await apiFetch('/api/sessions/ses_a/queue/msg_1/send-now', { method: 'POST' });
    await apiFetch('/api/sessions', { method: 'POST', body: '{}' });
    await apiFetch('/api/sessions/ses_a/messages', {
      method: 'POST',
      headers: { 'Accept-Language': 'en' },
      body: '{}',
    });
    await apiFetch('/api/settings', { method: 'POST', body: '{}' });

    const headerAt = (index: number) =>
      new Headers((fetch.mock.calls[index] as unknown as [string, RequestInit])[1].headers).get('Accept-Language');
    expect(headerAt(0)).toBe(expected);
    expect(headerAt(1)).toBe(expected);
    expect(headerAt(2)).toBe(expected);
    expect(headerAt(3)).toBe('en');
    expect(headerAt(4)).toBeNull();
  });
});

describe('Accept-Language on mail-triggering Web requests', () => {
  const originalLanguage = Object.getOwnPropertyDescriptor(i18n, 'language');
  const originalResolvedLanguage = Object.getOwnPropertyDescriptor(i18n, 'resolvedLanguage');

  const restoreI18nLanguage = () => {
    if (originalLanguage) {
      Object.defineProperty(i18n, 'language', originalLanguage);
    } else {
      delete (i18n as unknown as Record<string, unknown>).language;
    }
    if (originalResolvedLanguage) {
      Object.defineProperty(i18n, 'resolvedLanguage', originalResolvedLanguage);
    } else {
      delete (i18n as unknown as Record<string, unknown>).resolvedLanguage;
    }
  };

  const setActiveUiLanguage = (language: string | undefined, resolvedLanguage?: string) => {
    Object.defineProperty(i18n, 'language', { value: language, configurable: true, writable: true });
    Object.defineProperty(i18n, 'resolvedLanguage', {
      value: resolvedLanguage,
      configurable: true,
      writable: true,
    });
  };

  afterEach(() => {
    restoreI18nLanguage();
    vi.unstubAllGlobals();
    vi.clearAllMocks();
  });

  it.each([
    { label: 'Chinese UI (zh-CN) with English browser', uiLanguage: 'zh-CN', browserLanguage: 'en-US', expected: 'zh' },
    { label: 'Chinese UI (zh) with English browser', uiLanguage: 'zh', browserLanguage: 'en-US', expected: 'zh' },
    { label: 'English UI (en-US) with Chinese browser', uiLanguage: 'en-US', browserLanguage: 'zh-CN', expected: 'en' },
    { label: 'English UI (en) with Chinese browser', uiLanguage: 'en', browserLanguage: 'zh-CN', expected: 'en' },
    { label: 'unsupported UI locale normalizes strictly to en', uiLanguage: 'fr-FR', browserLanguage: 'zh-CN', expected: 'en' },
  ])('sends normalized Accept-Language on address change and authorized-users PUT ($label)', async ({
    uiLanguage,
    browserLanguage,
    expected,
  }) => {
    setActiveUiLanguage(uiLanguage, uiLanguage);
    vi.stubGlobal('navigator', { language: browserLanguage, languages: [browserLanguage] });
    vi.stubGlobal('window', {
      location: { pathname: '/settings/remote-access/connection' },
      localStorage: { getItem: () => null },
    });
    vi.stubGlobal('document', { cookie: 'vibe_csrf_token=csrf-test' });
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input) === '/api/instance-address/change') {
        return Response.json({ state: 'pending' });
      }
      return Response.json({ ok: true, authorization_revision: 2, entries: [], instance_id: 'inst-1' });
    });
    vi.stubGlobal('fetch', fetchMock);

    await devicesApi.changeAddress('confirm-1');
    await replaceAuthorizedUsers([], 1, 'inst-1');

    expect(fetchMock).toHaveBeenCalledTimes(2);
    const [addressUrl, addressInit] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    const [permissionsUrl, permissionsInit] = fetchMock.mock.calls[1] as unknown as [string, RequestInit];

    expect(addressUrl).toBe('/api/instance-address/change');
    expect(addressInit.method).toBe('POST');
    expect(addressInit.cache).toBe('no-store');
    expect(addressInit.redirect).toBeUndefined();
    const addressHeaders = new Headers(addressInit.headers);
    expect(addressHeaders.get('Accept-Language')).toBe(expected);
    expect(addressHeaders.get('Accept-Language')).not.toBe(browserLanguage);
    expect(addressHeaders.get('X-Vibe-CSRF-Token')).toBe('csrf-test');
    expect(addressHeaders.get('Content-Type')).toBe('application/json');
    expect(addressHeaders.get('Accept')).toBe('application/json');

    expect(permissionsUrl).toBe('/api/permissions/authorized-users');
    expect(permissionsInit.method).toBe('PUT');
    expect(permissionsInit.credentials).toBe('same-origin');
    expect(permissionsInit.redirect).toBeUndefined();
    const permissionsHeaders = new Headers(permissionsInit.headers);
    expect(permissionsHeaders.get('Accept-Language')).toBe(expected);
    expect(permissionsHeaders.get('Accept-Language')).not.toBe(browserLanguage);
    expect(permissionsHeaders.get('X-Vibe-CSRF-Token')).toBe('csrf-test');
    expect(permissionsHeaders.get('Content-Type')).toBe('application/json');
    expect(permissionsHeaders.get('Accept')).toBe('application/json');
  });

  it.each([
    { uiLanguage: 'zh', browserAcceptLanguage: 'en-US,en;q=0.9', expected: 'zh' },
    { uiLanguage: 'en', browserAcceptLanguage: 'zh-CN,zh;q=0.9', expected: 'en' },
  ])('overrides the browser default Accept-Language ($browserAcceptLanguage) with Avibe UI language ($uiLanguage)', async ({
    uiLanguage,
    browserAcceptLanguage,
    expected,
  }) => {
    setActiveUiLanguage(uiLanguage, uiLanguage);
    vi.stubGlobal('window', {
      location: { pathname: '/permissions' },
      localStorage: { getItem: () => null },
    });
    vi.stubGlobal('document', { cookie: 'vibe_csrf_token=csrf-test' });
    const wireAcceptLanguages: Array<{ url: string; method: string; acceptLanguage: string }> = [];
    // Simulate the browser supplying its own Accept-Language whenever the caller omits it.
    // Removing the override from apiFetch leaves the browser header on the wire and fails this test.
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
      const headers = new Headers(init.headers);
      wireAcceptLanguages.push({
        url: String(input),
        method: (init.method || 'GET').toUpperCase(),
        acceptLanguage: headers.get('Accept-Language') ?? browserAcceptLanguage,
      });
      if (String(input) === '/api/instance-address/change') {
        return Response.json({ state: 'pending' });
      }
      return Response.json({ ok: true, authorization_revision: 2, entries: [], instance_id: 'inst-1' });
    });
    vi.stubGlobal('fetch', fetchMock);

    await devicesApi.changeAddress('confirm-2');
    await replaceAuthorizedUsers([], 1, 'inst-1');

    expect(wireAcceptLanguages).toEqual([
      { url: '/api/instance-address/change', method: 'POST', acceptLanguage: expected },
      { url: '/api/permissions/authorized-users', method: 'PUT', acceptLanguage: expected },
    ]);
  });

  it('reuses the localStorage fallback when i18n has no live language and leaves non-matching routes/methods untouched', async () => {
    setActiveUiLanguage(undefined, undefined);
    vi.stubGlobal('window', {
      location: { pathname: '/permissions' },
      localStorage: { getItem: (key: string) => (key === 'i18nextLng' ? 'zh-TW' : null) },
    });
    vi.stubGlobal('document', { cookie: 'vibe_csrf_token=csrf-test' });
    const fetchMock = vi.fn(async () => Response.json({ ok: true }));
    vi.stubGlobal('fetch', fetchMock);

    await apiFetch('/api/instance-address/change', { method: 'POST', body: '{}' });
    await apiFetch('/api/permissions/authorized-users', { method: 'PUT', body: '{}' });
    await apiFetch('/api/instance-address/preview', { method: 'POST', body: '{}' });
    await apiFetch('/api/instance-address/change', { method: 'GET' });
    await apiFetch('/api/instance-address/change', { method: 'PUT', body: '{}' });
    await apiFetch('/api/permissions/authorized-users', { method: 'GET' });
    await apiFetch('/api/permissions/authorized-users', { method: 'POST', body: '{}' });
    await apiFetch('/api/permissions/projects/p1/access', { method: 'PUT', body: '{}' });

    const headerAt = (index: number) =>
      new Headers((fetchMock.mock.calls[index] as unknown as [string, RequestInit])[1].headers).get('Accept-Language');
    expect(headerAt(0)).toBe('zh');
    expect(headerAt(1)).toBe('zh');
    expect(headerAt(2)).toBeNull();
    expect(headerAt(3)).toBeNull();
    expect(headerAt(4)).toBeNull();
    expect(headerAt(5)).toBeNull();
    expect(headerAt(6)).toBeNull();
    expect(headerAt(7)).toBeNull();
  });
});

describe('apiFetch single-flight in-flight GET de-duplication', () => {
  beforeEach(() => {
    vi.stubGlobal('window', {
      location: {
        href: 'https://instance.example/chat/ses_1',
        origin: 'https://instance.example',
        pathname: '/chat/ses_1',
        search: '',
      },
    });
    vi.stubGlobal('document', { cookie: 'vibe_csrf_token=token' });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.clearAllMocks();
  });

  it('collapses N simultaneous identical GETs into one fetch and resolves every caller with an independent readable body', async () => {
    let resolveFetch!: (response: Response) => void;
    const fetchMock = vi.fn(
      () => new Promise<Response>((resolve) => {
        resolveFetch = resolve;
      }),
    );
    vi.stubGlobal('fetch', fetchMock);

    const requests = [
      apiFetch('/api/inbox?platform=avibe&limit=30'),
      apiFetch('/api/inbox?platform=avibe&limit=30'),
      apiFetch('https://instance.example/api/inbox?platform=avibe&limit=30'),
      apiFetch('/api/inbox?platform=avibe&limit=30', { credentials: 'same-origin' }),
    ];

    expect(fetchMock).toHaveBeenCalledTimes(1);

    resolveFetch(Response.json({ sessions: ['s1'], unread: 2 }));
    const responses = await Promise.all(requests);
    const payloads = await Promise.all(responses.map((res) => res.json()));

    expect(payloads).toEqual([
      { sessions: ['s1'], unread: 2 },
      { sessions: ['s1'], unread: 2 },
      { sessions: ['s1'], unread: 2 },
      { sessions: ['s1'], unread: 2 },
    ]);
  });

  it('tells since when the request is under way that a GET would join', async () => {
    const now = vi.spyOn(Date, 'now').mockReturnValue(10_000);
    let answer!: (response: Response) => void;
    vi.stubGlobal('fetch', vi.fn(() => new Promise<Response>((resolve) => { answer = resolve; })));
    expect(inFlightGetSince('/api/inbox?limit=30')).toBeNull();
    const request = apiFetch('/api/inbox?limit=30');
    now.mockReturnValue(12_000);
    expect([inFlightGetSince('/api/inbox?limit=30'), inFlightGetSince('/api/inbox')]).toEqual([10_000, null]);
    answer(Response.json({}));
    await request;
    expect(inFlightGetSince('/api/inbox?limit=30')).toBeNull();
    now.mockRestore();
  });

  it('propagates a fetch failure to every joined GET caller', async () => {
    let rejectFetch!: (error: unknown) => void;
    const fetchMock = vi.fn(
      () => new Promise<Response>((_, reject) => {
        rejectFetch = reject;
      }),
    );
    vi.stubGlobal('fetch', fetchMock);

    // Callers that act on getting no answer; the others wait for one (unansweredReads.test.ts).
    const r1 = apiFetch('/api/vault/requests?status=pending', { unanswered: 'fail' });
    const r2 = apiFetch('/api/vault/requests?status=pending', { unanswered: 'fail' });
    const r3 = apiFetch('/api/vault/requests?status=pending', { unanswered: 'fail' });
    expect(fetchMock).toHaveBeenCalledTimes(1);

    const networkError = new TypeError('Failed to fetch');
    rejectFetch(networkError);

    await expect(r1).rejects.toBe(networkError);
    await expect(r2).rejects.toBe(networkError);
    await expect(r3).rejects.toBe(networkError);
  });

  it('fetches again after the first GET settles (no caching beyond in-flight)', async () => {
    let seq = 0;
    const fetchMock = vi.fn(async () => {
      seq += 1;
      if (seq === 2) throw new TypeError('transient failure');
      return Response.json({ seq });
    });
    vi.stubGlobal('fetch', fetchMock);

    const first = await (await apiFetch('/api/bots')).json();
    const secondError = apiFetch('/api/bots', { unanswered: 'fail' });
    await expect(secondError).rejects.toThrow('transient failure');
    const third = await (await apiFetch('/api/bots')).json();

    expect(first).toEqual({ seq: 1 });
    expect(third).toEqual({ seq: 3 });
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it('isolates in-flight GETs across credentials, query strings, cache modes, and custom headers, and bypasses no-store/reload', async () => {
    const resolvers: Array<(response: Response) => void> = [];
    const fetchMock = vi.fn(
      () => new Promise<Response>((resolve) => {
        resolvers.push(resolve);
      }),
    );
    vi.stubGlobal('fetch', fetchMock);

    const pending = [
      apiFetch('/api/inbox?limit=1'),
      apiFetch('/api/inbox?limit=30'),
      apiFetch('/api/inbox?limit=1', { credentials: 'omit' }),
      apiFetch('/api/inbox?limit=1', { credentials: 'include' }),
      apiFetch('/api/inbox?limit=1', { cache: 'no-store' }),
      apiFetch('/api/inbox?limit=1', { cache: 'no-store' }),
      apiFetch('/api/inbox?limit=1', { cache: 'reload' }),
      apiFetch('/api/inbox?limit=1', { cache: 'reload' }),
      apiFetch('/api/inbox?limit=1', { headers: { 'X-Avibe-Background-Push': '1' } }),
    ];

    expect(fetchMock).toHaveBeenCalledTimes(9);

    for (const resolve of resolvers) resolve(Response.json({ ok: true }));
    await Promise.all(pending);
  });

  it('never de-duplicates mutations and evicts pre-mutation in-flight GETs so post-mutation reads fetch fresh state', async () => {
    const resolvers: Array<(response: Response) => void> = [];
    const fetchMock = vi.fn(
      () => new Promise<Response>((resolve) => {
        resolvers.push(resolve);
      }),
    );
    vi.stubGlobal('fetch', fetchMock);

    // Simultaneous identical POSTs are never coalesced.
    const post1 = apiFetch('/api/sessions/s1/messages', { method: 'POST', body: '{"text":"a"}' });
    const post2 = apiFetch('/api/sessions/s1/messages', { method: 'POST', body: '{"text":"a"}' });
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    resolvers.splice(0).forEach((resolve) => resolve(Response.json({ ok: true })));
    await Promise.all([post1, post2]);

    // A GET launched before a mutation must not be joined by a GET launched after it.
    let resolvePreGet!: (response: Response) => void;
    let resolveMutation!: (response: Response) => void;
    let resolvePostGet!: (response: Response) => void;
    let callIndex = 0;
    fetchMock.mockImplementation(() => new Promise<Response>((resolve) => {
      callIndex += 1;
      if (callIndex === 1) resolvePreGet = resolve;
      else if (callIndex === 2) resolveMutation = resolve;
      else resolvePostGet = resolve;
    }));

    const preGet = apiFetch('/api/sessions/s1');
    const mutation = apiFetch('/api/sessions/s1', { method: 'PATCH', body: '{"title":"New"}' });
    const postGet = apiFetch('/api/sessions/s1');

    await vi.waitFor(() => expect(callIndex).toBe(3));

    resolvePreGet(Response.json({ title: 'Old' }));
    resolveMutation(Response.json({ title: 'New' }));
    resolvePostGet(Response.json({ title: 'New' }));

    expect(await (await preGet).json()).toEqual({ title: 'Old' });
    expect(await (await mutation).json()).toEqual({ title: 'New' });
    expect(await (await postGet).json()).toEqual({ title: 'New' });
  });

  it('keeps the shared GET alive when one joiner aborts and aborts only when every waiter aborts', async () => {
    const issuedSignals: Array<AbortSignal | undefined> = [];
    const resolvers: Array<(response: Response) => void> = [];
    const fetchMock = vi.fn(
      (_input: RequestInfo | URL, init?: RequestInit) => new Promise<Response>((resolve, reject) => {
        issuedSignals.push(init?.signal ?? undefined);
        init?.signal?.addEventListener('abort', () => reject(init.signal?.reason), { once: true });
        resolvers.push(resolve);
      }),
    );
    vi.stubGlobal('fetch', fetchMock);

    // One caller with a signal aborts while a second joiner stays waiting.
    const c1 = new AbortController();
    const p1 = apiFetch('/api/sessions/s1/turn-state', { signal: c1.signal });
    const p2 = apiFetch('/api/sessions/s1/turn-state');
    expect(fetchMock).toHaveBeenCalledTimes(1);

    const abortReason = new DOMException('cancelled', 'AbortError');
    c1.abort(abortReason);
    await expect(p1).rejects.toBe(abortReason);
    expect(issuedSignals[0]?.aborted).toBe(false);

    resolvers[0](Response.json({ in_flight: false }));
    expect(await (await p2).json()).toEqual({ in_flight: false });

    // Every waiter aborts -> underlying fetch is aborted and next GET starts fresh.
    const c2 = new AbortController();
    const p3 = apiFetch('/api/sessions/s1/turn-state', { signal: c2.signal });
    expect(fetchMock).toHaveBeenCalledTimes(2);
    c2.abort(abortReason);
    await expect(p3).rejects.toBe(abortReason);
    expect(issuedSignals[1]?.aborted).toBe(true);

    const p4 = apiFetch('/api/sessions/s1/turn-state');
    expect(fetchMock).toHaveBeenCalledTimes(3);
    resolvers[2](Response.json({ in_flight: true }));
    expect(await (await p4).json()).toEqual({ in_flight: true });
  });

  it('preserves caller cancellation through response body reads for both single and joined callers', async () => {
    const encoder = new TextEncoder();
    const issuedSignals: Array<AbortSignal | undefined> = [];
    let bodyControllers: Array<ReadableStreamDefaultController<Uint8Array>> = [];
    const fetchMock = vi.fn((_input: RequestInfo | URL, init?: RequestInit) => {
      issuedSignals.push(init?.signal ?? undefined);
      const body = new ReadableStream<Uint8Array>({
        start(controller) {
          bodyControllers.push(controller);
          controller.enqueue(encoder.encode('{"part":'));
          init?.signal?.addEventListener('abort', () => {
            try {
              controller.error(init.signal?.reason);
            } catch {
              // Already closed or errored.
            }
          }, { once: true });
        },
      });
      return Promise.resolve(new Response(body, { headers: { 'Content-Type': 'text/plain' } }));
    });
    vi.stubGlobal('fetch', fetchMock);

    // Single caller: headers arrive, body stalls -> deadline abort rejects body read and aborts upstream.
    const singleController = new AbortController();
    const singleResponse = await apiFetch('/api/slow-body', { signal: singleController.signal });
    const singleRead = singleResponse.text();
    const singleTimeout = new DOMException('deadline', 'TimeoutError');
    singleController.abort(singleTimeout);
    await expect(singleRead).rejects.toBe(singleTimeout);
    expect(issuedSignals[0]?.aborted).toBe(true);

    // Two joined callers: caller 1 aborts during body read -> caller 1 rejects, caller 2 completes.
    bodyControllers = [];
    const c1 = new AbortController();
    const c2 = new AbortController();
    const [r1, r2] = await Promise.all([
      apiFetch('/api/slow-body-shared', { signal: c1.signal }),
      apiFetch('/api/slow-body-shared', { signal: c2.signal }),
    ]);
    expect(fetchMock).toHaveBeenCalledTimes(2);

    const read1 = r1.text();
    const read2 = r2.text();
    const c1Abort = new DOMException('caller 1 cancelled', 'TimeoutError');
    c1.abort(c1Abort);
    await expect(read1).rejects.toBe(c1Abort);
    expect(issuedSignals[1]?.aborted).toBe(false);

    bodyControllers[0].enqueue(encoder.encode('"done"}'));
    bodyControllers[0].close();
    expect(await read2).toBe('{"part":"done"}');
  });

  it('evicts in-flight GETs even when a mutation fails or aborts', async () => {
    let resolvePreGet!: (response: Response) => void;
    let resolvePostGet!: (response: Response) => void;
    let callIndex = 0;
    const fetchMock = vi.fn(() => {
      callIndex += 1;
      if (callIndex === 1) {
        return new Promise<Response>((resolve) => {
          resolvePreGet = resolve;
        });
      }
      if (callIndex === 2) {
        return Promise.reject(new TypeError('network reset'));
      }
      return new Promise<Response>((resolve) => {
        resolvePostGet = resolve;
      });
    });
    vi.stubGlobal('fetch', fetchMock);

    const preGet = apiFetch('/api/sessions/s2');
    const failedPost = apiFetch('/api/sessions/s2/messages', { method: 'POST', body: '{}' });
    await expect(failedPost).rejects.toThrow('network reset');

    // A GET launched after a failed mutation must not join a pre-mutation GET.
    const postGet = apiFetch('/api/sessions/s2');
    expect(callIndex).toBe(3);

    resolvePreGet(Response.json({ seq: 1 }));
    resolvePostGet(Response.json({ seq: 2 }));
    expect(await (await preGet).json()).toEqual({ seq: 1 });
    expect(await (await postGet).json()).toEqual({ seq: 2 });
  });

  it('does not join a hung no-deadline GET older than the max join age', async () => {
    vi.useFakeTimers();
    try {
      const resolvers: Array<(response: Response) => void> = [];
      const fetchMock = vi.fn(
        () => new Promise<Response>((resolve) => {
          resolvers.push(resolve);
        }),
      );
      vi.stubGlobal('fetch', fetchMock);

      const hung = apiFetch('/api/bots');
      expect(fetchMock).toHaveBeenCalledTimes(1);

      vi.advanceTimersByTime(10_000);
      const fresh = apiFetch('/api/bots');
      expect(fetchMock).toHaveBeenCalledTimes(2);

      resolvers[1](Response.json({ bots: ['fresh'] }));
      expect(await (await fresh).json()).toEqual({ bots: ['fresh'] });

      resolvers[0](Response.json({ bots: ['old'] }));
      expect(await (await hung).json()).toEqual({ bots: ['old'] });
    } finally {
      vi.useRealTimers();
    }
  });
});
