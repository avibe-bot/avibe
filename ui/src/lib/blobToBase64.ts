// Convert a Blob or Uint8Array to standard Base64 without FileReader.
//
// WebKit's Lockdown Mode disables or marks FileReader unavailable, while
// Blob.prototype.arrayBuffer() stays available. Encoding in 3-byte-aligned
// chunks avoids both O(n^2)/one-char-at-a-time string building on large files
// (e.g. 50 MB skill zips) and call-stack overflows from spreading large typed
// arrays into String.fromCharCode.

// Multiple of 3 so every non-final chunk encodes with zero '=' padding, and
// well below any JS engine's maximum argument count (JSC/WebKit, V8, SpiderMonkey).
const BASE64_CHUNK_BYTES = 12_288;

type Uint8ArrayWithToBase64 = Uint8Array & { toBase64?: () => string };

/** Encodes raw bytes as standard Base64 using chunked btoa (no stack overflow, no char-by-char loop). */
function bytesToBase64Chunked(bytes: Uint8Array): string {
  if (bytes.byteLength === 0) return '';
  const parts: string[] = [];
  for (let offset = 0; offset < bytes.byteLength; offset += BASE64_CHUNK_BYTES) {
    const chunk = bytes.subarray(offset, Math.min(offset + BASE64_CHUNK_BYTES, bytes.byteLength));
    parts.push(btoa(String.fromCharCode.apply(null, chunk as unknown as number[])));
  }
  return parts.join('');
}

/** Encodes raw bytes as standard Base64, preferring native Uint8Array#toBase64 when present. */
function bytesToBase64(bytes: Uint8Array): string {
  if (bytes.byteLength === 0) return '';
  const nativeToBase64 = (bytes as Uint8ArrayWithToBase64).toBase64;
  if (typeof nativeToBase64 === 'function') {
    return nativeToBase64.call(bytes);
  }
  return bytesToBase64Chunked(bytes);
}

/** Reads a Blob via arrayBuffer() (never FileReader) and returns its standard Base64 string. */
export async function blobToBase64(blob: Blob): Promise<string> {
  return bytesToBase64(new Uint8Array(await blob.arrayBuffer()));
}
