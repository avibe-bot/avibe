import { decodeUtf8, utf8 } from './encoding';
import { maxMessageBytes } from './http-stream';
import { parseFrame, type Frame } from './secure-frame';

export const maxProtectedFrameBytes = 4 * 1024 * 1024;
const chunkBytes = maxMessageBytes - 16 - 1; // Noise tag and encrypted continuation byte
const more = 0;
const final = 1;

export function encodeProtectedFrame(frame: Frame): Uint8Array | undefined {
  const json = JSON.stringify(frame);
  if (json.length > maxProtectedFrameBytes) return;
  const bytes = utf8.encode(json);
  if (bytes.length <= maxProtectedFrameBytes) return bytes;
}

export function* frameChunks(bytes: Uint8Array) {
  if (!bytes.length || bytes.length > maxProtectedFrameBytes) throw new Error('Invalid protected frame size');
  for (let offset = 0; offset < bytes.length; offset += chunkBytes) {
    const end = Math.min(offset + chunkBytes, bytes.length);
    const chunk = new Uint8Array(1 + end - offset);
    chunk[0] = end === bytes.length ? final : more;
    chunk.set(bytes.subarray(offset, end), 1);
    yield chunk;
  }
}

export async function readProtectedFrame(receive: () => Promise<Uint8Array>): Promise<Frame> {
  let bytes = new Uint8Array(0);
  let size = 0;
  while (true) {
    const chunk = await receive();
    const marker = chunk[0];
    const payload = chunk.subarray(1);
    const end = size + payload.length;
    if (!payload.length || payload.length > chunkBytes || end > maxProtectedFrameBytes ||
        (marker !== more && marker !== final) ||
        (marker === more && end === maxProtectedFrameBytes)) {
      throw new Error('Invalid protected frame chunk');
    }
    if (marker === final && size === 0) return parseFrame(decodeUtf8.decode(payload));
    if (end > bytes.length) {
      const grown = new Uint8Array(Math.min(maxProtectedFrameBytes, Math.max(end, bytes.length * 2)));
      grown.set(bytes.subarray(0, size));
      bytes = grown;
    }
    bytes.set(payload, size);
    size = end;
    if (marker === final) return parseFrame(decodeUtf8.decode(bytes.subarray(0, size)));
  }
}
