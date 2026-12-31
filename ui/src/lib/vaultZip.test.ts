import { deflateRawSync } from 'node:zlib';
import { describe, expect, it } from 'vitest';

import {
  extractZipTextEntry,
  MAX_IMPORT_FILE_BYTES,
  MAX_UNCOMPRESSED_EXPORT_BYTES,
  VaultZipError,
} from './vaultZip';

type SyntheticZipEntry = {
  name: string;
  data: Uint8Array;
  method?: number;
  flags?: number;
  lfhFlags?: number;
  spoofedUncompressedSize?: number;
  spoofedCompressedSize?: number;
  spoofedCrc32?: number;
  lfhNameOverride?: string;
  rawCompressedOverride?: Uint8Array;
};

function crc32(bytes: Uint8Array): number {
  let crc = 0xffffffff;
  for (let i = 0; i < bytes.byteLength; i += 1) {
    crc ^= bytes[i];
    for (let bit = 0; bit < 8; bit += 1) {
      crc = (crc & 1) !== 0 ? (0xedb88320 ^ (crc >>> 1)) : (crc >>> 1);
    }
  }
  return (crc ^ 0xffffffff) >>> 0;
}

function buildSyntheticZip(
  entries: SyntheticZipEntry[],
  options?: {
    eocdTotalEntriesOverride?: number;
    eocdCdOffsetOverride?: number;
    eocdDiskNumberOverride?: number;
  },
): Uint8Array {
  const encoder = new TextEncoder();
  const localParts: Uint8Array[] = [];
  const cdParts: Uint8Array[] = [];
  let localOffset = 0;

  for (const entry of entries) {
    const nameBytes = encoder.encode(entry.name);
    const lfhNameBytes = encoder.encode(entry.lfhNameOverride ?? entry.name);
    const method = entry.method ?? 8;
    const flags = entry.flags ?? 0;
    const lfhFlags = entry.lfhFlags ?? flags;
    const compressed =
      entry.rawCompressedOverride ??
      (method === 8 ? new Uint8Array(deflateRawSync(entry.data)) : entry.data);
    const realCrc = entry.spoofedCrc32 ?? crc32(entry.data);
    const compressedSize = entry.spoofedCompressedSize ?? compressed.byteLength;
    const uncompressedSize = entry.spoofedUncompressedSize ?? entry.data.byteLength;
    const hasDataDescriptor = ((flags | lfhFlags) & 0x0008) !== 0;

    // Local File Header (30 bytes + name) + data
    const lfh = new Uint8Array(30 + lfhNameBytes.byteLength);
    const lfhView = new DataView(lfh.buffer);
    lfhView.setUint32(0, 0x04034b50, true);
    lfhView.setUint16(4, 20, true);
    lfhView.setUint16(6, lfhFlags, true);
    lfhView.setUint16(8, method, true);
    lfhView.setUint32(14, hasDataDescriptor ? 0 : realCrc, true);
    lfhView.setUint32(18, hasDataDescriptor ? 0 : compressedSize, true);
    lfhView.setUint32(22, hasDataDescriptor ? 0 : uncompressedSize, true);
    lfhView.setUint16(26, lfhNameBytes.byteLength, true);
    lfhView.setUint16(28, 0, true);
    lfh.set(lfhNameBytes, 30);

    localParts.push(lfh, compressed);

    // Central Directory Header (46 bytes + name)
    const cd = new Uint8Array(46 + nameBytes.byteLength);
    const cdView = new DataView(cd.buffer);
    cdView.setUint32(0, 0x02014b50, true);
    cdView.setUint16(4, 20, true);
    cdView.setUint16(6, 20, true);
    cdView.setUint16(8, flags, true);
    cdView.setUint16(10, method, true);
    cdView.setUint32(16, realCrc, true);
    cdView.setUint32(20, compressedSize, true);
    cdView.setUint32(24, uncompressedSize, true);
    cdView.setUint16(28, nameBytes.byteLength, true);
    cdView.setUint16(30, 0, true);
    cdView.setUint16(32, 0, true);
    cdView.setUint16(34, 0, true);
    cdView.setUint32(42, localOffset, true);
    cd.set(nameBytes, 46);

    cdParts.push(cd);
    localOffset += lfh.byteLength + compressed.byteLength;
  }

  const cdOffset = localOffset;
  const cdSize = cdParts.reduce((sum, part) => sum + part.byteLength, 0);

  const eocd = new Uint8Array(22);
  const eocdView = new DataView(eocd.buffer);
  eocdView.setUint32(0, 0x06054b50, true);
  eocdView.setUint16(4, options?.eocdDiskNumberOverride ?? 0, true);
  eocdView.setUint16(6, 0, true);
  eocdView.setUint16(8, options?.eocdTotalEntriesOverride ?? entries.length, true);
  eocdView.setUint16(10, options?.eocdTotalEntriesOverride ?? entries.length, true);
  eocdView.setUint32(12, cdSize, true);
  eocdView.setUint32(16, options?.eocdCdOffsetOverride ?? cdOffset, true);
  eocdView.setUint16(20, 0, true);

  const totalLen = cdOffset + cdSize + eocd.byteLength;
  const out = new Uint8Array(totalLen);
  let pos = 0;
  for (const part of [...localParts, ...cdParts, eocd]) {
    out.set(part, pos);
    pos += part.byteLength;
  }
  return out;
}

async function expectZipError(promise: Promise<unknown>, code: string): Promise<void> {
  try {
    await promise;
    expect.unreachable(`Expected VaultZipError(${code}) to be thrown`);
  } catch (error) {
    expect(error).toBeInstanceOf(VaultZipError);
    expect((error as VaultZipError).code).toBe(code);
  }
}

describe('extractZipTextEntry', () => {
  it('extracts stored (method 0) and deflated (method 8) UTF-8 entries including data descriptor flag', async () => {
    const payload = JSON.stringify({ accounts: [{ name: 'Café 测试 🔐' }] });
    const bytes = new TextEncoder().encode(payload);

    const storedZip = buildSyntheticZip([{ name: 'export.data', data: bytes, method: 0, flags: 0x0008 }]);
    await expect(extractZipTextEntry(storedZip, 'export.data')).resolves.toBe(payload);

    const deflatedZip = buildSyntheticZip([{ name: 'export.data', data: bytes, method: 8 }]);
    await expect(extractZipTextEntry(deflatedZip, 'export.data')).resolves.toBe(payload);
  });

  it('never touches or decompresses unrelated sibling entries such as attachments', async () => {
    const payload = '{"accounts":[]}';
    const zip = buildSyntheticZip([
      {
        name: 'files/attachment.bin',
        data: new Uint8Array([1, 2, 3, 4]),
        method: 99, // unsupported method on attachment
        flags: 0x0001, // encrypted flag on attachment
        rawCompressedOverride: new Uint8Array([0xff, 0xfe, 0xfd]),
      },
      {
        name: 'export.data',
        data: new TextEncoder().encode(payload),
        method: 8,
      },
    ]);

    await expect(extractZipTextEntry(zip, 'export.data')).resolves.toBe(payload);
  });

  it('rejects archives exceeding MAX_IMPORT_FILE_BYTES (20 MiB) with file_too_large', async () => {
    const oversized = new Uint8Array(MAX_IMPORT_FILE_BYTES + 1);
    await expectZipError(extractZipTextEntry(oversized, 'export.data'), 'file_too_large');
  });

  it('enforces the zip-bomb ratio guard (>100x over 1 MiB) even when header uncompressedSize is spoofed', async () => {
    // 2 MiB of zeros compresses to ~2 KiB (>1000x ratio); header lies and claims 64 bytes.
    const bombData = new Uint8Array(2 * 1024 * 1024);
    const zip = buildSyntheticZip([
      {
        name: 'export.data',
        data: bombData,
        method: 8,
        spoofedUncompressedSize: 64,
      },
    ]);

    await expectZipError(extractZipTextEntry(zip, 'export.data'), 'archive_too_large');
  });

  it('enforces the 50 MiB streamed uncompressed cap even when ratio stays below 100x and header is spoofed', async () => {
    // Build a 50.5 MiB payload with ~600 KiB of pseudorandom incompressible bytes followed by zeros.
    // Compressed size is ~600 KiB so expansion ratio is ~86x (<100x), exercising the 50 MiB cap itself.
    const totalLen = MAX_UNCOMPRESSED_EXPORT_BYTES + 512 * 1024;
    const payload = new Uint8Array(totalLen);
    let state = 0x12345678;
    for (let i = 0; i < 600 * 1024; i += 1) {
      state = (Math.imul(state, 1664525) + 1013904223) >>> 0;
      payload[i] = state >>> 24;
    }

    const zip = buildSyntheticZip([
      {
        name: 'export.data',
        data: payload,
        method: 8,
        spoofedUncompressedSize: 128,
        // The cap stops the stream before any checksum is compared, so none is computed here: this
        // helper's bit-by-bit CRC over 50 MiB took most of the test's time and, on a busy runner, all of it.
        spoofedCrc32: 0,
      },
    ]);

    await expectZipError(extractZipTextEntry(zip, 'export.data'), 'archive_too_large');
  });

  it('rejects missing target entry with missing_export_data', async () => {
    const zip = buildSyntheticZip([
      { name: 'export.attributes', data: new TextEncoder().encode('{}'), method: 0 },
    ]);
    await expectZipError(extractZipTextEntry(zip, 'export.data'), 'missing_export_data');
  });

  it('rejects encrypted target entry, unsupported compression methods, and corrupt deflate/CRC', async () => {
    const data = new TextEncoder().encode('{"accounts":[]}');

    const encryptedCd = buildSyntheticZip([{ name: 'export.data', data, method: 0, flags: 0x0001 }]);
    await expectZipError(extractZipTextEntry(encryptedCd, 'export.data'), 'corrupt_archive');

    const encryptedLfh = buildSyntheticZip([{ name: 'export.data', data, method: 0, flags: 0, lfhFlags: 0x0001 }]);
    await expectZipError(extractZipTextEntry(encryptedLfh, 'export.data'), 'corrupt_archive');

    const badMethod = buildSyntheticZip([
      { name: 'export.data', data, method: 12, rawCompressedOverride: data },
    ]);
    await expectZipError(extractZipTextEntry(badMethod, 'export.data'), 'corrupt_archive');

    const badCrc = buildSyntheticZip([{ name: 'export.data', data, method: 0, spoofedCrc32: 0xdeadbeef }]);
    await expectZipError(extractZipTextEntry(badCrc, 'export.data'), 'corrupt_archive');

    const badDeflate = buildSyntheticZip([
      { name: 'export.data', data, method: 8, rawCompressedOverride: new Uint8Array([0xff, 0xff, 0xff, 0xff]) },
    ]);
    await expectZipError(extractZipTextEntry(badDeflate, 'export.data'), 'corrupt_archive');

    const duplicateTarget = buildSyntheticZip([
      { name: 'export.data', data, method: 0 },
      { name: 'export.data', data, method: 0 },
    ]);
    await expectZipError(extractZipTextEntry(duplicateTarget, 'export.data'), 'corrupt_archive');
  });

  it('rejects ZIP64 sentinel sizes, malformed EOCD, multi-disk, and path traversal entries', async () => {
    const data = new TextEncoder().encode('{}');

    await expectZipError(extractZipTextEntry(new Uint8Array([1, 2, 3]), 'export.data'), 'corrupt_archive');

    const zip64Entry = buildSyntheticZip([{ name: 'export.data', data, method: 0, spoofedUncompressedSize: 0xffffffff }]);
    await expectZipError(extractZipTextEntry(zip64Entry, 'export.data'), 'corrupt_archive');

    const zip64Eocd = buildSyntheticZip([{ name: 'export.data', data, method: 0 }], {
      eocdTotalEntriesOverride: 0xffff,
    });
    await expectZipError(extractZipTextEntry(zip64Eocd, 'export.data'), 'corrupt_archive');

    const multiDisk = buildSyntheticZip([{ name: 'export.data', data, method: 0 }], {
      eocdDiskNumberOverride: 1,
    });
    await expectZipError(extractZipTextEntry(multiDisk, 'export.data'), 'corrupt_archive');

    for (const badPath of ['../export.data', '/export.data', 'files/../../secret', 'files\\evil.txt']) {
      const zip = buildSyntheticZip([
        { name: badPath, data, method: 0 },
        { name: 'export.data', data, method: 0 },
      ]);
      await expectZipError(extractZipTextEntry(zip, 'export.data'), 'corrupt_archive');
    }
  });

  it('rejects invalid UTF-8 bytes in the extracted entry with invalid_utf8', async () => {
    const invalidUtf8 = new Uint8Array([0xc3, 0x28, 0xff, 0xfe]);
    const zip = buildSyntheticZip([{ name: 'export.data', data: invalidUtf8, method: 8 }]);
    await expectZipError(extractZipTextEntry(zip, 'export.data'), 'invalid_utf8');
  });

  it('returns browser_unsupported cleanly when DecompressionStream is unavailable for deflate entries', async () => {
    const data = new TextEncoder().encode('{"accounts":[]}');
    const zip = buildSyntheticZip([{ name: 'export.data', data, method: 8 }]);
    const descriptor = Object.getOwnPropertyDescriptor(globalThis, 'DecompressionStream');
    try {
      Object.defineProperty(globalThis, 'DecompressionStream', {
        value: undefined,
        configurable: true,
        writable: true,
      });
      await expectZipError(extractZipTextEntry(zip, 'export.data'), 'browser_unsupported');
    } finally {
      if (descriptor) {
        Object.defineProperty(globalThis, 'DecompressionStream', descriptor);
      }
    }
  });
});
