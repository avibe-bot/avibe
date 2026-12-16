import { decodeBase64url } from './encoding';
import { httpsOrigin } from './manifest-trust';

export const connectionPath = '/api/device/v1/browser/connection';
export const maxMessageBytes = 65_535;
const binary = 'application/octet-stream';
const streamHeader = 'X-Avibe-Stream';
const options = { credentials: 'omit', redirect: 'error', cache: 'no-store', mode: 'cors' } as const;

export class HttpStream {
  private chunk: Uint8Array<ArrayBufferLike> = new Uint8Array(0);
  private offset = 0;
  private posting = false;

  private constructor(private readonly url: URL, private readonly token: string,
    private readonly reader: ReadableStreamDefaultReader<Uint8Array>, private readonly abort: AbortController) {}

  static async open(origin: string, fetcher = fetch) {
    const url = new URL(connectionPath, httpsOrigin(origin));
    const abort = new AbortController();
    const deadline = setTimeout(() => abort.abort(), 5_000);
    try {
      const response = await fetcher(url, { ...options, signal: abort.signal });
      const token = response.headers.get(streamHeader);
      if (response.status !== 200 || response.headers.get('Content-Type') !== binary ||
          !response.body || !token || decodeBase64url(token).length !== 16) throw new Error('Invalid stream response');
      return new HttpStream(url, token, response.body.getReader(), abort);
    } catch (error) {
      abort.abort();
      throw error;
    } finally {
      clearTimeout(deadline);
    }
  }

  async post(packet: Uint8Array, fetcher = fetch) {
    if (this.posting || this.abort.signal.aborted || !packet.length || packet.length > maxMessageBytes) {
      this.close();
      throw new Error('Invalid stream upload');
    }
    this.posting = true;
    try {
      const response = await fetcher(this.url, { ...options, method: 'POST', body: new Uint8Array(packet),
        signal: AbortSignal.any([this.abort.signal, AbortSignal.timeout(5_000)]),
        headers: { [streamHeader]: this.token, 'Content-Type': binary } });
      if (response.status !== 204) throw new Error('Stream upload rejected');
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
      if (length < 1 || length > maxMessageBytes) throw new Error('Invalid downstream frame length');
      return await this.readBytes(length);
    } catch (error) {
      this.close();
      throw error;
    }
  }

  private async readBytes(length: number) {
    const bytes = new Uint8Array(length);
    let written = 0;
    while (written < length) {
      if (this.offset === this.chunk.length) {
        const next = await this.reader.read();
        if (next.done) throw new Error('Stream ended');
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
