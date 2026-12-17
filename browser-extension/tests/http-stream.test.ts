import { describe, expect, it, vi } from 'vitest';
import { HttpStream, InvalidTransportResponse, TransportUnavailable, connectionPath } from '../lib/http-stream';

const origin = 'https://instance.example';
const streamHeader = 'X-Avibe-Stream';
const token = 'AAAAAAAAAAAAAAAAAAAAAA';
const preamble = [65, 86, 66, 50];
const framed = (...chunks: number[][]) => new Response(new ReadableStream({ start(controller) {
  for (const chunk of chunks) controller.enqueue(Uint8Array.from(chunk));
  controller.close();
} }), { headers: { 'Content-Type': 'application/octet-stream', [streamHeader]: token } });

describe('instance HTTP stream', () => {
  it('reads frames split across chunks and posts exactly the unprefixed Noise message without credentials', async () => {
    const fetcher = vi.fn<typeof fetch>().mockResolvedValueOnce(framed([65, 86], [66, 50, 0, 0], [0, 2, 5], [6, 0, 0, 0, 1, 7]))
      .mockResolvedValueOnce(new Response(null, { status: 204 }));
    const stream = await HttpStream.open(origin, fetcher);
    expect(Array.from(await stream.read())).toEqual([5, 6]);
    expect(Array.from(await stream.read())).toEqual([7]);
    await stream.post(Uint8Array.of(8, 9), fetcher);
    for (const [url, options] of fetcher.mock.calls) {
      expect(String(url)).toBe(origin + connectionPath);
      expect(options).toMatchObject({ credentials: 'omit', redirect: 'error', mode: 'cors' });
      const headers = new Headers(options?.headers);
      expect(headers.has('Cookie')).toBe(false);
      expect(headers.has('Authorization')).toBe(false);
    }
    expect(fetcher.mock.calls[0]?.[1]?.cache).toBe('no-store');
    const upload = fetcher.mock.calls[1]?.[1];
    expect(upload).toMatchObject({ method: 'POST', body: Uint8Array.of(8, 9), headers: { [streamHeader]: token } });
    expect(upload?.cache ?? 'default').toBe('default');
  });

  it.each([[0, 0, 0, 0], [0, 1, 0, 0], [0, 0, 0, 2, 7]])('aborts on invalid or truncated downstream frames %j', async (...prefix) => {
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(framed(preamble, prefix));
    const stream = await HttpStream.open(origin, fetcher);
    await expect(stream.read()).rejects.toThrow();
    await expect(stream.post(Uint8Array.of(3), fetcher)).rejects.toThrow();
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it.each([[], [65, 86], [0, 0, 0, 48]])('rejects a missing, truncated or wrong preamble %j', async (...prefix) => {
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(framed(prefix));
    await expect(HttpStream.open(origin, fetcher)).rejects.toBeInstanceOf(InvalidTransportResponse);
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(fetcher.mock.calls[0]?.[1]?.signal?.aborted).toBe(true);
  });

  it('keeps the open deadline until all four preamble bytes arrive', async () => {
    vi.useFakeTimers();
    try {
      const cancel = vi.fn();
      const body = new ReadableStream({
        start(controller) { controller.enqueue(Uint8Array.of(65, 86)); },
        cancel,
      });
      const fetcher = vi.fn<typeof fetch>().mockResolvedValue(new Response(body, {
        headers: { 'Content-Type': 'application/octet-stream', [streamHeader]: token },
      }));
      const result = expect(HttpStream.open(origin, fetcher)).rejects.toBeInstanceOf(TransportUnavailable);
      await vi.advanceTimersByTimeAsync(5_000);
      await result;
      expect(cancel).toHaveBeenCalledOnce();
    } finally { vi.useRealTimers(); }
  });

  it('does not reuse a channel after an uncertain upload acknowledgment', async () => {
    const fetcher = vi.fn<typeof fetch>().mockResolvedValueOnce(framed(preamble, [0, 0, 0, 1, 7]))
      .mockRejectedValueOnce(new Error('Connection lost'));
    const stream = await HttpStream.open(origin, fetcher);
    await expect(stream.post(Uint8Array.of(3), fetcher)).rejects.toThrow('Stream upload unavailable');
    await expect(stream.post(Uint8Array.of(3), fetcher)).rejects.toThrow('Invalid stream upload');
    expect(fetcher).toHaveBeenCalledTimes(2);
  });
});
