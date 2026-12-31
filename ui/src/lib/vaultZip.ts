/**
 * Minimal, zero-dependency, strictly-bounded browser ZIP extractor for reading
 * a single named UTF-8 text entry (specifically `export.data` from 1Password `.1pux`).
 *
 * Security boundaries:
 * - Caps raw archive bytes at 20 MiB (`MAX_IMPORT_FILE_BYTES`).
 * - Caps actual streamed decompressed bytes at 50 MiB (`MAX_UNCOMPRESSED_EXPORT_BYTES`),
 *   never trusting the ZIP header's declared `uncompressedSize`.
 * - Enforces a zip-bomb expansion ratio guard (>100x once actual output exceeds 1 MiB).
 * - Rejects encrypted entries, unsupported compression methods, ZIP64 sentinels,
 *   multi-disk archives, malformed headers, duplicate target entries, and path traversal.
 * - Never touches or decompresses any entry other than the requested target entry.
 */

export const MAX_IMPORT_FILE_BYTES = 20 * 1024 * 1024;
export const MAX_UNCOMPRESSED_EXPORT_BYTES = 50 * 1024 * 1024;
export const ZIP_BOMB_MIN_DECOMPRESSED_BYTES = 1 * 1024 * 1024;
export const ZIP_BOMB_MAX_RATIO = 100;

const EOCD_SIGNATURE = 0x06054b50;
const CD_SIGNATURE = 0x02014b50;
const LFH_SIGNATURE = 0x04034b50;
const ZIP64_LOCATOR_SIGNATURE = 0x07064b50;

const EOCD_MIN_BYTES = 22;
const EOCD_MAX_COMMENT_BYTES = 65535;
const CD_FIXED_BYTES = 46;
const LFH_FIXED_BYTES = 30;

const GP_FLAG_ENCRYPTED = 0x0001;
const GP_FLAG_DATA_DESCRIPTOR = 0x0008;
const GP_FLAG_STRONG_ENCRYPTION = 0x0040;

const METHOD_STORED = 0;
const METHOD_DEFLATE = 8;

const ZIP64_SENTINEL_16 = 0xffff;
const ZIP64_SENTINEL_32 = 0xffffffff;

const DECOMPRESS_CHUNK_BYTES = 32 * 1024;

export type VaultZipErrorCode =
  | 'file_too_large'
  | 'corrupt_archive'
  | 'missing_export_data'
  | 'archive_too_large'
  | 'invalid_utf8'
  | 'browser_unsupported';

export class VaultZipError extends Error {
  readonly code: VaultZipErrorCode;

  constructor(code: VaultZipErrorCode, message: string) {
    super(message);
    this.name = 'VaultZipError';
    this.code = code;
  }
}

type CentralDirectoryEntry = {
  name: string;
  flags: number;
  compressionMethod: number;
  crc32: number;
  compressedSize: number;
  uncompressedSize: number;
  localHeaderOffset: number;
};

let crc32Table: Uint32Array | null = null;

function getCrc32Table(): Uint32Array {
  if (crc32Table) return crc32Table;
  const table = new Uint32Array(256);
  for (let i = 0; i < 256; i += 1) {
    let c = i;
    for (let bit = 0; bit < 8; bit += 1) {
      c = (c & 1) !== 0 ? (0xedb88320 ^ (c >>> 1)) : (c >>> 1);
    }
    table[i] = c >>> 0;
  }
  crc32Table = table;
  return table;
}

function computeCrc32(bytes: Uint8Array): number {
  const table = getCrc32Table();
  let crc = 0xffffffff;
  for (let i = 0; i < bytes.byteLength; i += 1) {
    crc = table[(crc ^ bytes[i]) & 0xff] ^ (crc >>> 8);
  }
  return (crc ^ 0xffffffff) >>> 0;
}

function isUnsafeZipPath(name: string): boolean {
  if (!name) return true;
  if (name.startsWith('/') || name.startsWith('\\')) return true;
  if (name.includes('\\') || name.includes('\0')) return true;
  if (/^[A-Za-z]:/.test(name)) return true;
  const segments = name.split('/');
  return segments.some((segment) => segment === '..');
}

function decodeStrictUtf8(bytes: Uint8Array, errorCode: 'corrupt_archive' | 'invalid_utf8'): string {
  try {
    return new TextDecoder('utf-8', { fatal: true }).decode(bytes);
  } catch {
    throw new VaultZipError(
      errorCode,
      errorCode === 'invalid_utf8'
        ? 'Archive entry is not valid UTF-8 text.'
        : 'Archive contains an invalid entry name.',
    );
  }
}

function findEocdOffset(bytes: Uint8Array, view: DataView): number {
  const minOffset = Math.max(0, bytes.byteLength - EOCD_MIN_BYTES - EOCD_MAX_COMMENT_BYTES);
  for (let offset = bytes.byteLength - EOCD_MIN_BYTES; offset >= minOffset; offset -= 1) {
    if (view.getUint32(offset, true) !== EOCD_SIGNATURE) continue;
    const commentLen = view.getUint16(offset + 20, true);
    if (offset + EOCD_MIN_BYTES + commentLen === bytes.byteLength) {
      return offset;
    }
  }
  throw new VaultZipError('corrupt_archive', 'ZIP end-of-central-directory record not found.');
}

function createDeflateRawStream(): DecompressionStream {
  const Ctor = (globalThis as { DecompressionStream?: typeof DecompressionStream }).DecompressionStream;
  if (typeof Ctor !== 'function') {
    throw new VaultZipError(
      'browser_unsupported',
      'This browser does not support DecompressionStream for reading .1pux archives.',
    );
  }
  try {
    return new Ctor('deflate-raw');
  } catch {
    throw new VaultZipError(
      'browser_unsupported',
      'This browser does not support deflate-raw decompression for .1pux archives.',
    );
  }
}

async function inflateRawBounded(compressed: Uint8Array): Promise<Uint8Array> {
  const decompressor = createDeflateRawStream();
  let offset = 0;
  const source = new ReadableStream<Uint8Array<ArrayBuffer>>({
    pull(controller) {
      if (offset >= compressed.byteLength) {
        controller.close();
        return;
      }
      const end = Math.min(offset + DECOMPRESS_CHUNK_BYTES, compressed.byteLength);
      // Copy slice into a standalone ArrayBuffer so Web Streams typings and
      // detached/shared-buffer boundaries remain safe across runtimes.
      const slice = new Uint8Array(end - offset);
      slice.set(compressed.subarray(offset, end));
      offset = end;
      controller.enqueue(slice);
    },
  });

  const reader = source.pipeThrough(decompressor).getReader();
  const chunks: Uint8Array[] = [];
  let totalBytes = 0;

  const clearChunks = () => {
    for (const chunk of chunks) {
      chunk.fill(0);
    }
    chunks.length = 0;
  };

  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      if (!value || value.byteLength === 0) continue;

      totalBytes += value.byteLength;
      if (totalBytes > MAX_UNCOMPRESSED_EXPORT_BYTES) {
        value.fill(0);
        await reader.cancel().catch(() => {});
        throw new VaultZipError(
          'archive_too_large',
          'Decompressed archive entry exceeds the 50 MiB safety limit.',
        );
      }

      if (
        totalBytes > ZIP_BOMB_MIN_DECOMPRESSED_BYTES &&
        (compressed.byteLength === 0 || totalBytes / compressed.byteLength > ZIP_BOMB_MAX_RATIO)
      ) {
        value.fill(0);
        await reader.cancel().catch(() => {});
        throw new VaultZipError(
          'archive_too_large',
          'Archive expansion ratio exceeds the safety threshold.',
        );
      }

      chunks.push(value);
    }

    const output = new Uint8Array(totalBytes);
    let cursor = 0;
    for (const chunk of chunks) {
      output.set(chunk, cursor);
      cursor += chunk.byteLength;
    }
    return output;
  } catch (error) {
    if (error instanceof VaultZipError) {
      throw error;
    }
    throw new VaultZipError('corrupt_archive', 'Failed to decompress ZIP entry.');
  } finally {
    clearChunks();
    reader.releaseLock();
  }
}

/**
 * Extract a single UTF-8 text entry (by exact archive path) from a ZIP archive
 * in browser memory without extracting or decompressing any other entry.
 */
export async function extractZipTextEntry(
  bytes: Uint8Array,
  targetEntryName: string,
): Promise<string> {
  if (bytes.byteLength > MAX_IMPORT_FILE_BYTES) {
    throw new VaultZipError('file_too_large', 'Archive exceeds the 20 MiB import limit.');
  }
  if (isUnsafeZipPath(targetEntryName)) {
    throw new VaultZipError('corrupt_archive', 'Invalid target archive entry path.');
  }
  if (bytes.byteLength < EOCD_MIN_BYTES) {
    throw new VaultZipError('corrupt_archive', 'Archive is too small to be a valid ZIP file.');
  }

  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const eocdOffset = findEocdOffset(bytes, view);

  if (eocdOffset >= 20 && view.getUint32(eocdOffset - 20, true) === ZIP64_LOCATOR_SIGNATURE) {
    throw new VaultZipError('corrupt_archive', 'ZIP64 archives are not supported.');
  }

  const diskNumber = view.getUint16(eocdOffset + 4, true);
  const cdStartDisk = view.getUint16(eocdOffset + 6, true);
  const entriesOnDisk = view.getUint16(eocdOffset + 8, true);
  const totalEntries = view.getUint16(eocdOffset + 10, true);
  const cdSize = view.getUint32(eocdOffset + 12, true);
  const cdOffset = view.getUint32(eocdOffset + 16, true);

  if (
    entriesOnDisk === ZIP64_SENTINEL_16 ||
    totalEntries === ZIP64_SENTINEL_16 ||
    cdSize === ZIP64_SENTINEL_32 ||
    cdOffset === ZIP64_SENTINEL_32
  ) {
    throw new VaultZipError('corrupt_archive', 'ZIP64 sentinel values are not supported.');
  }

  if (diskNumber !== 0 || cdStartDisk !== 0 || entriesOnDisk !== totalEntries) {
    throw new VaultZipError('corrupt_archive', 'Multi-disk ZIP archives are not supported.');
  }

  const cdEnd = cdOffset + cdSize;
  if (cdOffset > eocdOffset || cdEnd > eocdOffset) {
    throw new VaultZipError('corrupt_archive', 'ZIP central directory bounds are invalid.');
  }

  let matched: CentralDirectoryEntry | null = null;
  let pos = cdOffset;

  for (let i = 0; i < totalEntries; i += 1) {
    if (pos + CD_FIXED_BYTES > cdEnd) {
      throw new VaultZipError('corrupt_archive', 'Truncated ZIP central directory header.');
    }
    if (view.getUint32(pos, true) !== CD_SIGNATURE) {
      throw new VaultZipError('corrupt_archive', 'Invalid ZIP central directory signature.');
    }

    const flags = view.getUint16(pos + 8, true);
    const compressionMethod = view.getUint16(pos + 10, true);
    const crc32 = view.getUint32(pos + 16, true);
    const compressedSize = view.getUint32(pos + 20, true);
    const uncompressedSize = view.getUint32(pos + 24, true);
    const nameLen = view.getUint16(pos + 28, true);
    const extraLen = view.getUint16(pos + 30, true);
    const commentLen = view.getUint16(pos + 32, true);
    const diskStart = view.getUint16(pos + 34, true);
    const localHeaderOffset = view.getUint32(pos + 42, true);

    if (
      compressedSize === ZIP64_SENTINEL_32 ||
      uncompressedSize === ZIP64_SENTINEL_32 ||
      localHeaderOffset === ZIP64_SENTINEL_32 ||
      diskStart === ZIP64_SENTINEL_16
    ) {
      throw new VaultZipError('corrupt_archive', 'ZIP64 entry sizes are not supported.');
    }

    const headerEnd = pos + CD_FIXED_BYTES + nameLen + extraLen + commentLen;
    if (headerEnd > cdEnd) {
      throw new VaultZipError('corrupt_archive', 'ZIP central directory entry exceeds bounds.');
    }

    const nameBytes = bytes.subarray(pos + CD_FIXED_BYTES, pos + CD_FIXED_BYTES + nameLen);
    const entryName = decodeStrictUtf8(nameBytes, 'corrupt_archive');

    if (isUnsafeZipPath(entryName)) {
      throw new VaultZipError('corrupt_archive', 'ZIP archive contains an unsafe entry path.');
    }

    if (entryName === targetEntryName) {
      if (matched !== null) {
        throw new VaultZipError('corrupt_archive', 'ZIP archive contains duplicate target entries.');
      }
      matched = {
        name: entryName,
        flags,
        compressionMethod,
        crc32,
        compressedSize,
        uncompressedSize,
        localHeaderOffset,
      };
    }

    pos = headerEnd;
  }

  if (pos !== cdEnd) {
    throw new VaultZipError('corrupt_archive', 'ZIP central directory contains unexpected trailing bytes.');
  }

  if (!matched) {
    throw new VaultZipError('missing_export_data', `Required archive entry "${targetEntryName}" was not found.`);
  }

  if ((matched.flags & (GP_FLAG_ENCRYPTED | GP_FLAG_STRONG_ENCRYPTION)) !== 0) {
    throw new VaultZipError('corrupt_archive', 'Encrypted ZIP entries are not supported.');
  }

  if (matched.compressionMethod !== METHOD_STORED && matched.compressionMethod !== METHOD_DEFLATE) {
    throw new VaultZipError('corrupt_archive', 'Unsupported ZIP compression method.');
  }

  if (matched.uncompressedSize > MAX_UNCOMPRESSED_EXPORT_BYTES) {
    throw new VaultZipError('archive_too_large', 'Archive entry exceeds the 50 MiB safety limit.');
  }

  const lfhOffset = matched.localHeaderOffset;
  if (lfhOffset + LFH_FIXED_BYTES > cdOffset) {
    throw new VaultZipError('corrupt_archive', 'ZIP local file header offset is out of bounds.');
  }
  if (view.getUint32(lfhOffset, true) !== LFH_SIGNATURE) {
    throw new VaultZipError('corrupt_archive', 'Invalid ZIP local file header signature.');
  }

  const lfhFlags = view.getUint16(lfhOffset + 6, true);
  const lfhMethod = view.getUint16(lfhOffset + 8, true);
  const lfhCompressedSize = view.getUint32(lfhOffset + 18, true);
  const lfhUncompressedSize = view.getUint32(lfhOffset + 22, true);
  const lfhNameLen = view.getUint16(lfhOffset + 26, true);
  const lfhExtraLen = view.getUint16(lfhOffset + 28, true);

  if ((lfhFlags & (GP_FLAG_ENCRYPTED | GP_FLAG_STRONG_ENCRYPTION)) !== 0) {
    throw new VaultZipError('corrupt_archive', 'Encrypted ZIP local header is not supported.');
  }
  if (lfhMethod !== matched.compressionMethod) {
    throw new VaultZipError('corrupt_archive', 'ZIP local header compression method mismatch.');
  }

  const hasDataDescriptor = ((matched.flags | lfhFlags) & GP_FLAG_DATA_DESCRIPTOR) !== 0;
  if (!hasDataDescriptor) {
    if (lfhCompressedSize === ZIP64_SENTINEL_32 || lfhUncompressedSize === ZIP64_SENTINEL_32) {
      throw new VaultZipError('corrupt_archive', 'ZIP64 local file header sizes are not supported.');
    }
    if (lfhCompressedSize !== matched.compressedSize) {
      throw new VaultZipError('corrupt_archive', 'ZIP local header compressed size mismatch.');
    }
  }

  const lfhNameEnd = lfhOffset + LFH_FIXED_BYTES + lfhNameLen;
  const dataStart = lfhNameEnd + lfhExtraLen;
  const dataEnd = dataStart + matched.compressedSize;
  if (lfhNameEnd > cdOffset || dataStart > cdOffset || dataEnd > cdOffset) {
    throw new VaultZipError('corrupt_archive', 'ZIP local file header data exceeds archive bounds.');
  }

  const lfhName = decodeStrictUtf8(bytes.subarray(lfhOffset + LFH_FIXED_BYTES, lfhNameEnd), 'corrupt_archive');
  if (lfhName !== matched.name) {
    throw new VaultZipError('corrupt_archive', 'ZIP local header filename does not match central directory.');
  }

  const compressedSlice = bytes.subarray(dataStart, dataEnd);

  if (matched.compressionMethod === METHOD_STORED) {
    if (matched.compressedSize !== matched.uncompressedSize) {
      throw new VaultZipError('corrupt_archive', 'Stored ZIP entry has mismatched sizes.');
    }
    if (compressedSlice.byteLength > MAX_UNCOMPRESSED_EXPORT_BYTES) {
      throw new VaultZipError('archive_too_large', 'Stored archive entry exceeds the 50 MiB safety limit.');
    }
    if (computeCrc32(compressedSlice) !== matched.crc32) {
      throw new VaultZipError('corrupt_archive', 'Stored ZIP entry failed CRC32 verification.');
    }
    return decodeStrictUtf8(compressedSlice, 'invalid_utf8');
  }

  const decompressed = await inflateRawBounded(compressedSlice);
  try {
    if (decompressed.byteLength !== matched.uncompressedSize) {
      throw new VaultZipError('corrupt_archive', 'Decompressed ZIP entry size does not match header.');
    }
    if (computeCrc32(decompressed) !== matched.crc32) {
      throw new VaultZipError('corrupt_archive', 'Decompressed ZIP entry failed CRC32 verification.');
    }
    return decodeStrictUtf8(decompressed, 'invalid_utf8');
  } finally {
    decompressed.fill(0);
  }
}
