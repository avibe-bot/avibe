import { decodeBase64url } from './encoding';
import { httpsOrigin, lanOrigin, loopbackOrigin } from './manifest-trust';

export const connectionPath = '/api/device/v1/browser/connection';
export const maxMessageBytes = 65_535;
const binary = 'application/octet-stream';
const streamHeader = 'X-Avibe-Stream';
const preamble = Uint8Array.of(0x41, 0x56, 0x42, 0x32); // AVB2
const options = { credentials: 'omit', redirect: 'error', mode: 'cors' } as const;

export class TransportUnavailable extends Error {}
export class InvalidTransportResponse extends Error {}

export class HttpStream {
  private chunk: Uint8Array<ArrayBufferLike> = new Uint8Array(0);
  private offset = 0;
  private posting = false;

  private constructor(private readonly url: URL, private readonly token: string,
    private readonly reader: ReadableStreamDefaultReader<Uint8Array>, private readonly abort: AbortController) {}

  static async open(origin: string, fetcher = fetch) {
    return this.connect(httpsOrigin(origin), fetcher);
  }

  static async openLoopback(port: number, signal: AbortSignal, fetcher = fetch) {
    return this.connect(loopbackOrigin(port), fetcher, signal);
  }

  static async openLan(host: string, port: number, signal: AbortSignal, fetcher = fetch) {
    // Observe a redirect as an invalid protocol response without following it.
    return this.connect(lanOrigin(host, port), fetcher, signal, 'manual');
  }

  private static async connect(origin: string, fetcher: typeof fetch, signal?: AbortSignal, redirect: RequestRedirect = options.redirect) {
    const url = new URL(connectionPath, origin);
    const abort = new AbortController();
    const deadline = setTimeout(() => abort.abort(), 5_000);
    try {
      const streamSignal = signal ? AbortSignal.any([signal, abort.signal]) : abort.signal;
      const response = await fetcher(url, { ...options, redirect, cache: 'no-store', signal: streamSignal }).catch(() => {
        throw new TransportUnavailable('Stream unavailable');
      });
      if (response.status === 404 || response.status === 503) throw new TransportUnavailable('Endpoint unavailable');
      const token = response.headers.get(streamHeader);
      if (response.status !== 200 || response.headers.get('Content-Type') !== binary ||
          !response.body || !token || decodeBase64url(token).length !== 16) {
        throw new InvalidTransportResponse('Invalid stream response');
      }
      const reader = response.body.getReader();
      const stream = new HttpStream(url, token, reader, abort);
      const cancelRead = () => { void reader.cancel().catch(() => {}); };
      streamSignal.addEventListener('abort', cancelRead, { once: true });
      try {
        if (streamSignal.aborted) throw new TransportUnavailable('Stream unavailable');
        const prefix = await stream.readBytes(preamble.length, true);
        if (streamSignal.aborted) throw new TransportUnavailable('Stream unavailable');
        if (!prefix.every((byte, index) => byte === preamble[index])) {
          throw new InvalidTransportResponse('Invalid downstream preamble');
        }
        return stream;
      } catch (error) {
        cancelRead();
        if (streamSignal.aborted) throw new TransportUnavailable('Stream unavailable');
        throw error;
      } finally {
        streamSignal.removeEventListener('abort', cancelRead);
      }
    } catch (error) {
      abort.abort();
      throw error;
    } finally {
      clearTimeout(deadline);
    }
  }

  async post(packet: Uint8Array, fetcher = fetch, signal?: AbortSignal) {
    if (this.posting || this.abort.signal.aborted || !packet.length || packet.length > maxMessageBytes) {
      this.close();
      throw new Error('Invalid stream upload');
    }
    this.posting = true;
    try {
      // Chromium bypasses its CORS preflight cache for fetch's no-store mode.
      // The server sends Cache-Control: no-store on the upload response.
      const response = await fetcher(this.url, { ...options, method: 'POST', body: new Uint8Array(packet),
        signal: AbortSignal.any([this.abort.signal, AbortSignal.timeout(5_000), ...(signal ? [signal] : [])]),
        headers: { [streamHeader]: this.token, 'Content-Type': binary } }).catch(() => {
        throw new TransportUnavailable('Stream upload unavailable');
      });
      if (response.status !== 204) throw new InvalidTransportResponse('Stream upload rejected');
    } catch (error) {
      this.close();
      throw error;
    } finally {
      this.posting = false;
    }
  }

  async read() {
    try {
      const header = await this.readBytes(4);
      const length = new DataView(header.buffer).getUint32(0);
      if (length < 1 || length > maxMessageBytes) throw new InvalidTransportResponse('Invalid downstream frame length');
      return await this.readBytes(length, true);
    } catch (error) {
      this.close();
      throw error;
    }
  }

  private async readBytes(length: number, requireBytes = false) {
    const bytes = new Uint8Array(length);
    let written = 0;
    while (written < length) {
      if (this.offset === this.chunk.length) {
        const next = await this.reader.read().catch(() => { throw new TransportUnavailable('Stream read unavailable'); });
        if (next.done) {
          if (requireBytes || written !== 0) throw new InvalidTransportResponse('Truncated downstream data');
          throw new TransportUnavailable('Stream ended');
        }
        this.chunk = next.value;
        this.offset = 0;
      }
      const available = Math.min(length - written, this.chunk.length - this.offset);
      bytes.set(this.chunk.subarray(this.offset, this.offset + available), written);
      this.offset += available;
      written += available;
    }
    return bytes;
  }

  close() { this.abort.abort(); }
}
