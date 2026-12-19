import { describe, expect, it, vi } from 'vitest';
import { HttpStream, InvalidTransportResponse, TransportUnavailable, connectionPath } from '../lib/http-stream';
import { selectBrowserRoute } from '../lib/select-browser-route';

const candidate = { port: 49152, expires: 101 };
const now = () => 100;
const running = () => false;
const lan = [
  { host: '192.168.70.20', port: 49153, expires: 101 },
  { host: '10.20.30.40', port: 49154, expires: 102 },
];

describe('browser route selection', () => {
  it('selects one completed local handshake and skips expired candidates', async () => {
    const connect = vi.fn(async (port?: number) => port === undefined ? 'tunnel' : 'local');
    await expect(selectBrowserRoute(candidate, connect, running, now)).resolves.toBe('local');
    expect(connect).toHaveBeenCalledExactlyOnceWith(candidate.port, expect.any(AbortSignal));
    connect.mockClear();
    await expect(selectBrowserRoute(candidate, connect, running, () => 101)).resolves.toBe('tunnel');
    expect(connect).toHaveBeenCalledExactlyOnceWith();
  });

  it('cancels a stalled local attempt before starting the tunnel', async () => {
    let local: AbortSignal | undefined;
    const connect = vi.fn(async (port?: number, signal?: AbortSignal) => {
      if (port === undefined) {
        expect(local?.aborted).toBe(true);
        return 'tunnel';
      }
      local = signal!;
      return new Promise<string>((_, reject) => {
        local!.addEventListener('abort', () => reject(new TransportUnavailable()), { once: true });
      });
    });
    await expect(selectBrowserRoute(candidate, connect, running, now, 1)).resolves.toBe('tunnel');
    expect(connect).toHaveBeenCalledTimes(2);
  });

  it.each([400, 401, 403])('fails closed after an explicit local rejection %i', async (status) => {
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(new Response(null, { status }));
    const connect = vi.fn((port?: number, signal?: AbortSignal) => HttpStream.openLoopback(port!, signal!, fetcher));
    await expect(selectBrowserRoute(candidate, connect, running, now)).rejects.toBeInstanceOf(InvalidTransportResponse);
    expect(connect).toHaveBeenCalledTimes(1);
    const [url, options] = fetcher.mock.calls[0]!;
    expect(String(url)).toBe(`http://127.0.0.1:${candidate.port}${connectionPath}`);
    expect(options).toMatchObject({ credentials: 'omit', redirect: 'error' });
  });

  it('does not try the tunnel when the local responder fails Noise authentication', async () => {
    const identityFailure = new Error('Invalid responder');
    const connect = vi.fn(async () => { throw identityFailure; });
    await expect(selectBrowserRoute(candidate, connect, running, now)).rejects.toBe(identityFailure);
    expect(connect).toHaveBeenCalledTimes(1);
  });

  it('tests LAN only after loopback and skips a lease that expired during the first LAN attempt', async () => {
    let tick = 100;
    const connect = vi.fn(async (port?: number, _signal?: AbortSignal, host?: string) => {
      if (port === undefined) return 'tunnel';
      if (host === lan[0]!.host) tick = 102;
      throw new TransportUnavailable();
    });
    await expect(selectBrowserRoute(candidate, connect, running, () => tick, undefined, lan)).resolves.toBe('tunnel');
    expect(connect.mock.calls).toEqual([
      [candidate.port, expect.any(AbortSignal)], [lan[0]!.port, expect.any(AbortSignal), lan[0]!.host], [],
    ]);
  });

  it('does not move past a LAN responder that fails identity verification', async () => {
    const failure = new Error('Invalid responder');
    const connect = vi.fn(async (_port?: number, _signal?: AbortSignal, host?: string) => {
      throw host ? failure : new TransportUnavailable();
    });
    await expect(selectBrowserRoute(candidate, connect, running, now, undefined, lan)).rejects.toBe(failure);
    expect(connect).toHaveBeenCalledTimes(2);
  });

  it('does not follow a LAN redirect or treat it as a reason to fall back', async () => {
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(new Response(null, {
      status: 302, headers: { Location: 'http://192.168.70.25:49153/' },
    }));
    const connect = vi.fn((port?: number, signal?: AbortSignal, host?: string) => HttpStream.openLan(host!, port!, signal!, fetcher));
    await expect(selectBrowserRoute(undefined, connect, running, now, undefined, lan)).rejects.toBeInstanceOf(InvalidTransportResponse);
    expect(connect).toHaveBeenCalledTimes(1);
    expect(fetcher.mock.calls[0]?.[1]).toMatchObject({ credentials: 'omit', redirect: 'manual' });
  });
});
