/* @vitest-environment jsdom */
import { afterEach, describe, expect, it, vi } from 'vitest';

import { createBotsAgentsApi } from './apiClient/domains/botsAgentsApi';
import type { ApiTransport } from './apiClient/transport';
import { blobToBase64 } from './blobToBase64';

const toBase64Descriptor = Object.getOwnPropertyDescriptor(Uint8Array.prototype, 'toBase64');

afterEach(() => {
  vi.unstubAllGlobals();
  if (toBase64Descriptor) {
    Object.defineProperty(Uint8Array.prototype, 'toBase64', toBase64Descriptor);
  } else {
    Reflect.deleteProperty(Uint8Array.prototype, 'toBase64');
  }
});

describe('blobToBase64', () => {
  it.each([
    ['empty', new Uint8Array([])],
    ['1 byte (== padding)', new Uint8Array([0x61])],
    ['2 bytes (= padding)', new Uint8Array([0x61, 0x62])],
    ['3 bytes (no padding)', new Uint8Array([0x61, 0x62, 0x63])],
    ['all 256 byte values including 0x00 and 0x80..0x9F', Uint8Array.from({ length: 256 }, (_, i) => i)],
    // Crosses multiple 12,288-byte chunks with remainder 1 and 2 to verify stitch alignment.
    ['multi-chunk remainder 1 (36,865 bytes)', Uint8Array.from({ length: 12_288 * 3 + 1 }, (_, i) => (i * 31) & 0xff)],
    ['multi-chunk remainder 2 (36,866 bytes)', Uint8Array.from({ length: 12_288 * 3 + 2 }, (_, i) => (i * 17) & 0xff)],
  ])('matches reference Base64 on the chunked fallback for %s', async (_label, bytes) => {
    Reflect.deleteProperty(Uint8Array.prototype, 'toBase64');
    const encoded = await blobToBase64(new Blob([bytes]));
    expect(encoded).toBe(Buffer.from(bytes).toString('base64'));
  });

  it('encodes a large multi-megabyte blob without FileReader and without stack overflow', async () => {
    Reflect.deleteProperty(Uint8Array.prototype, 'toBase64');
    vi.stubGlobal('FileReader', undefined);

    const size = 2 * 1024 * 1024 + 5;
    const bytes = new Uint8Array(size);
    for (let i = 0; i < size; i += 1) bytes[i] = (i * 73 + 19) & 0xff;

    const encoded = await blobToBase64(new Blob([bytes], { type: 'application/zip' }));
    expect(encoded).toBe(Buffer.from(bytes).toString('base64'));
  });

  it('never constructs FileReader even when FileReader exists', async () => {
    const fileReaderSpy = vi.fn(() => {
      throw new Error('FileReader must not be called');
    });
    vi.stubGlobal('FileReader', fileReaderSpy);

    const bytes = new Uint8Array([0x50, 0x4b, 0x03, 0x04, 0x14, 0x00]);
    const encoded = await blobToBase64(new Blob([bytes]));
    expect(encoded).toBe(Buffer.from(bytes).toString('base64'));
    expect(fileReaderSpy).not.toHaveBeenCalled();
  });

  it('uses native Uint8Array#toBase64 when available', async () => {
    const nativeSpy = vi.fn(function (this: Uint8Array) {
      return Buffer.from(this).toString('base64');
    });
    Object.defineProperty(Uint8Array.prototype, 'toBase64', {
      configurable: true,
      writable: true,
      value: nativeSpy,
    });

    const bytes = new Uint8Array([1, 2, 3, 4, 5]);
    const encoded = await blobToBase64(new Blob([bytes]));
    expect(nativeSpy).toHaveBeenCalledOnce();
    expect(encoded).toBe(Buffer.from(bytes).toString('base64'));
  });

  it('uploads a skill zip in botsAgentsApi without FileReader', async () => {
    vi.stubGlobal('FileReader', undefined);
    const postJson = vi.fn(async () => ({ ok: true, skill: 'demo' }));
    const transport = {
      getJson: vi.fn(),
      getCachedJson: vi.fn(),
      postJson,
      putJson: vi.fn(),
      patchJson: vi.fn(),
      deleteJson: vi.fn(),
      invalidateGetCache: vi.fn(),
    } as unknown as ApiTransport;

    const api = createBotsAgentsApi(transport);
    const zipBytes = new Uint8Array([0x50, 0x4b, 0x03, 0x04, 0x00, 0x80, 0xff]);
    const file = new File([zipBytes], 'demo.zip', { type: 'application/zip' });

    await api.uploadSkillZip(file, { projectId: 'proj_1' });

    expect(postJson).toHaveBeenCalledWith('/api/skills/upload', {
      filename: 'demo.zip',
      content_base64: Buffer.from(zipBytes).toString('base64'),
      project_id: 'proj_1',
    });
  });
});
