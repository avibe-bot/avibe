import { afterEach, describe, expect, it, vi } from 'vitest';

import { DevicesApiError, LostAnswer, devicesApi } from './api';

const fetched = vi.hoisted(() => vi.fn());
vi.mock('@/lib/apiFetch', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/apiFetch')>();
  return { ...actual, apiFetch: fetched };
});

const answer = (status: number, body: unknown) => ({ ok: status >= 200 && status < 300, status, json: async () => body }) as unknown as Response;
afterEach(() => {
  vi.useRealTimers();
  fetched.mockReset();
});

describe('devicesApi', () => {
  it('reads a refused route optimization as an answer with its reason, not as a failure', async () => {
    fetched.mockResolvedValue(answer(409, { ok: false, error: 'route_optimization_debounce', retry_after_seconds: 6, running: true }));
    await expect(devicesApi.optimizeRoute()).resolves.toMatchObject({ ok: false, error: 'route_optimization_debounce', retry_after_seconds: 6 });
    fetched.mockResolvedValue(answer(500, { error: 'boom' }));
    await expect(devicesApi.optimizeRoute()).rejects.toBeInstanceOf(DevicesApiError);
  });

  it('reads what came with a bound address, and nothing that is not said plainly', async () => {
    fetched.mockResolvedValue(answer(200, { state: 'bound', hostname: 'max-app.avibe.bot', account: { email: 'max@example.test' }, organization: 'Example Studio', shared: true, replaces: 'MacBook Air' }));
    await expect(devicesApi.claim('c1')).resolves.toMatchObject({ email: 'max@example.test', organization: 'Example Studio', shared: true, replaces: 'MacBook Air' });
    fetched.mockResolvedValue(answer(200, { state: 'bound', account: null, organization: {}, shared: 'true', replaces: '' }));
    const plain = await devicesApi.claim('c1');
    for (const key of ['email', 'organization', 'shared', 'replaces'] as const) expect(plain[key]).toBeUndefined();
  });

  it('throws a refusal with the instance\'s code, and a request that never answered as a lost answer', async () => {
    fetched.mockResolvedValue(answer(409, { state: 'error', code: 'claim_in_progress', claim_id: 'c1' }));
    await expect(devicesApi.startClaim('zh')).rejects.toMatchObject({ status: 409, code: 'claim_in_progress', body: { claim_id: 'c1' } });
    fetched.mockRejectedValue(new TypeError('network'));
    await expect(devicesApi.changeConnection('protocol', 'http2')).rejects.toBeInstanceOf(LostAnswer);
    // A truncated answer to a change that was accepted says nothing about its outcome either.
    fetched.mockResolvedValue({ ok: true, status: 202, json: async () => { throw new SyntaxError('cut'); } } as unknown as Response);
    await expect(devicesApi.changeConnection('protocol', 'http2')).rejects.toBeInstanceOf(LostAnswer);
  });

  it('asks for "this computer only" with the mode alone: no address, and nothing afterwards', async () => {
    fetched.mockResolvedValue(answer(200, { ok: true, mode: 'this_computer' }));
    await devicesApi.restrictToThisComputer();
    expect(fetched).toHaveBeenCalledOnce();
    const [path, init] = fetched.mock.calls[0];
    expect(path).toBe('/api/devices/host/network-access');
    expect(init.method).toBe('POST');
    expect(JSON.parse(init.body)).toEqual({ mode: 'this_computer' });
    // The instance's refusals reach the page with their codes.
    fetched.mockResolvedValue(answer(409, { ok: false, error: 'network_access_bound' }));
    await expect(devicesApi.restrictToThisComputer()).rejects.toMatchObject({ status: 409, code: 'network_access_bound' });
  });

  it('says binding again is offered only on the instance\'s own word', async () => {
    // The instance has it: an overview, or its own refusal away from the computer.
    fetched.mockResolvedValue(answer(200, { binding_state: 'bound' }));
    await expect(devicesApi.rebindOffered()).resolves.toBe(true);
    fetched.mockResolvedValue(answer(403, { error: 'direct_loopback_required' }));
    await expect(devicesApi.rebindOffered()).resolves.toBe(true);
    // The role gate answers a member before any route is looked up, with or without the route;
    // the tunnel answers for an instance it cannot reach. Neither is the overview's word.
    fetched.mockResolvedValue(answer(403, { error: 'instance_access_forbidden' }));
    await expect(devicesApi.rebindOffered()).resolves.toBe(false);
    fetched.mockResolvedValue({ ok: false, status: 502, json: async () => { throw new SyntaxError('<html>'); } } as unknown as Response);
    await expect(devicesApi.rebindOffered()).resolves.toBe(false);
    fetched.mockResolvedValue(answer(503, { error: 'remote_access_disabled' }));
    await expect(devicesApi.rebindOffered()).resolves.toBe(false);
    // A build before it: no such route. Nor is a page of HTML, an empty answer or no answer its word.
    fetched.mockResolvedValue(answer(404, { error: 'not_found' }));
    await expect(devicesApi.rebindOffered()).resolves.toBe(false);
    fetched.mockResolvedValue({ ok: false, status: 404, json: async () => { throw new SyntaxError('<html>'); } } as unknown as Response);
    await expect(devicesApi.rebindOffered()).resolves.toBe(false);
    fetched.mockResolvedValue({ ok: true, status: 200, json: async () => { throw new SyntaxError('<!doctype html>'); } } as unknown as Response);
    await expect(devicesApi.rebindOffered()).resolves.toBe(false);
    fetched.mockResolvedValue({ ok: true, status: 200, json: async () => { throw new SyntaxError('Unexpected end of JSON input'); } } as unknown as Response);
    await expect(devicesApi.rebindOffered()).resolves.toBe(false);
    fetched.mockRejectedValue(new TypeError('network'));
    await expect(devicesApi.rebindOffered()).resolves.toBe(false);
  });

  it('names the change the instance took on for a switch, and none where it answered at once', async () => {
    fetched.mockResolvedValue(answer(202, { operation: { id: 'op-1', setting: 'direct', from: true, to: false, state: 'applying' } }));
    await expect(devicesApi.changeConnection('direct', false)).resolves.toEqual({ operationId: 'op-1' });
    fetched.mockResolvedValue(answer(200, { operation: null }));
    await expect(devicesApi.changeConnection('profile', 'stable')).resolves.toEqual({ operationId: null });
    // Another setting's running change is not this one's.
    fetched.mockResolvedValue(answer(200, { operation: { id: 'op-9', setting: 'protocol', state: 'verifying' } }));
    await expect(devicesApi.changeConnection('direct', true)).resolves.toEqual({ operationId: null });
  });

  it('says how many devices count as confirmed once the switch for new ones is on', async () => {
    fetched.mockResolvedValue(answer(200, { guard: { on: true, can_change: true }, known: 3, touch: true }));
    await expect(devicesApi.setGuard(true)).resolves.toEqual({ known: 3, touch: true });
    expect([fetched.mock.calls[0][0], fetched.mock.calls[0][1].method, fetched.mock.calls[0][1].body]).toEqual(['/api/devices/guard', 'PUT', '{"on":true}']);
    await devicesApi.setGuard(true, true);
    await devicesApi.setGuard(false, true);
    expect(fetched.mock.calls.slice(1).map((each) => each[1].body)).toEqual(['{"on":true,"touch":true}', '{"on":false}']);
    fetched.mockResolvedValue(answer(200, { guard: { on: false, can_change: true } }));
    await expect(devicesApi.setGuard(false)).resolves.toEqual({ known: 0, touch: false });
    fetched.mockResolvedValue(answer(200, { state: 'gone' }));
    await expect(devicesApi.answerWaiting('k 1', true)).resolves.toBe('gone');
    expect(fetched.mock.lastCall![0]).toBe('/api/devices/waiting/k%201');
  });

  it('keeps the activity cursor, and asks for the next page with it', async () => {
    fetched.mockResolvedValue(answer(200, { items: [{ id: 'e1', at: '2026-11-21T01:00:00Z', kind: 'signedIn', device_id: 'd1' }], next_cursor: 'c/2 ' }));
    const page = await devicesApi.activity(() => 'Chrome', 'c 1');
    expect(page).toEqual({ items: [{ id: 'e1', deviceId: 'd1', at: '2026-11-21T01:00:00.000Z', device: 'Chrome', event: { kind: 'signedIn' } }], nextCursor: 'c/2 ' });
    expect(fetched.mock.calls[0][0]).toBe('/api/devices/activity?limit=50&cursor=c%201');
  });

  it('reads a gateway status as a lost answer only when no error or code of the instance\'s is in it', async () => {
    // The instance's own claim routes answer {state: 'error', code} with a gateway status: a refusal.
    fetched.mockResolvedValue(answer(503, { state: 'error', code: 'control_plane_unreachable' }));
    await expect(devicesApi.startClaim('zh')).rejects.toMatchObject({ name: 'DevicesApiError', status: 503, code: 'control_plane_unreachable' });
    // Cloudflare's problem details: a numeric error_code and an error_name, nothing of the instance's.
    fetched.mockResolvedValue(answer(502, { title: 'Bad gateway', status: 502, error_code: 1033, error_name: 'masked' }));
    await expect(devicesApi.unbindCommit('unbind-1')).rejects.toBeInstanceOf(LostAnswer);
    fetched.mockResolvedValue(answer(530, { error: 'remote_access_busy' }));
    await expect(devicesApi.unbindCommit('unbind-1')).rejects.toBeInstanceOf(DevicesApiError);
  });

  it('keeps Health-only clear on /api/devices/health/clear and routes whole-device clear to /api/devices/storage/clear', async () => {
    fetched.mockResolvedValue(answer(200, { ok: true }));
    await devicesApi.clearHealth();
    expect(fetched.mock.calls[0][0]).toBe('/api/devices/health/clear');
    expect(fetched.mock.calls[0][1].method).toBe('POST');

    fetched.mockResolvedValue(answer(200, { ok: true }));
    await devicesApi.clearStorage();
    expect(fetched.mock.calls[1][0]).toBe('/api/devices/storage/clear');
    expect(fetched.mock.calls[1][1].method).toBe('POST');

    fetched.mockResolvedValue(answer(503, { error: 'private_storage_unavailable' }));
    await expect(devicesApi.clearStorage()).rejects.toMatchObject({ status: 503, code: 'private_storage_unavailable' });
  });

  it('sends Accept-Language when fetching /api/devices with a selected UI language', async () => {
    fetched.mockResolvedValue(answer(200, { mine: [], others: [], unattributed: [] }));
    await devicesApi.devices('zh');
    expect(fetched.mock.calls[0][0]).toBe('/api/devices');
    expect(fetched.mock.calls[0][1].headers).toEqual({ 'Accept-Language': 'zh' });

    await devicesApi.devices();
    expect(fetched.mock.calls[1][0]).toBe('/api/devices');
    expect(fetched.mock.calls[1][1].headers).toBeUndefined();
  });

  it('bounds unbindPreview and previewReset by a 10s deadline across both fetch and response body reads', async () => {
    vi.useFakeTimers();

    // 1. Hanging fetch stays pending at 9,999ms and rejects as LostAnswer at 10,000ms.
    fetched.mockImplementationOnce(() => new Promise<Response>(() => {}));
    const hangingFetch = devicesApi.unbindPreview().catch((error: unknown) => error);
    await vi.advanceTimersByTimeAsync(9_999);
    let settled = false;
    void hangingFetch.then(() => { settled = true; });
    await Promise.resolve();
    expect(settled).toBe(false);
    await vi.advanceTimersByTimeAsync(1);
    expect(await hangingFetch).toBeInstanceOf(LostAnswer);

    // 2. Hanging response.json() also rejects as LostAnswer at 10,000ms.
    fetched.mockResolvedValueOnce({ ok: true, status: 200, json: () => new Promise(() => {}) } as unknown as Response);
    const hangingBody = devicesApi.unbindPreview().catch((error: unknown) => error);
    await vi.advanceTimersByTimeAsync(9_999);
    let bodySettled = false;
    void hangingBody.then(() => { bodySettled = true; });
    await Promise.resolve();
    expect(bodySettled).toBe(false);
    await vi.advanceTimersByTimeAsync(1);
    expect(await hangingBody).toBeInstanceOf(LostAnswer);

    // 3. previewReset shares the same 10s deadline.
    fetched.mockImplementationOnce(() => new Promise<Response>(() => {}));
    const hangingResetPreview = devicesApi.previewReset('c1', 'unbind').catch((error: unknown) => error);
    await vi.advanceTimersByTimeAsync(9_999);
    let resetSettled = false;
    void hangingResetPreview.then(() => { resetSettled = true; });
    await Promise.resolve();
    expect(resetSettled).toBe(false);
    await vi.advanceTimersByTimeAsync(1);
    expect(await hangingResetPreview).toBeInstanceOf(LostAnswer);
  });
});
