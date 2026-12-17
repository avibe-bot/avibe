import { describe, expect, it, vi } from 'vitest';
import { HttpStream, InvalidTransportResponse, TransportUnavailable, connectionPath } from '../lib/http-stream';
import { selectBrowserRoute } from '../lib/select-browser-route';

const candidate = { port: 49152, expires: 101 };
const now = () => 100;
const running = () => false;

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
});
