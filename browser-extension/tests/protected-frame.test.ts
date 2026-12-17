import { describe, expect, it } from 'vitest';
import { utf8 } from '../lib/encoding';
import { encodeProtectedFrame, frameChunks, maxProtectedFrameBytes, readProtectedFrame } from '../lib/protected-frame';

const chunkBytes = 65_518;
const cap = 4 * 1024 * 1024;
const base = { type: 'browser.result', hold_id: 'test-hold', operation_id: 'test-operation', code: 'ok' };
const overhead = utf8.encode(JSON.stringify({ ...base, snapshot: '' })).length;

function read(chunks: Uint8Array[]) {
  const packets = chunks.values();
  return readProtectedFrame(async () => {
    const packet = packets.next();
    if (packet.done) throw new Error('Incomplete stream');
    return packet.value;
  });
}

describe('protected application frames', () => {
  it.each([chunkBytes, chunkBytes + 1, cap])('round-trips a frame of %i bytes', async (size) => {
    const frame = { ...base, snapshot: 'a'.repeat(size - overhead - 2) + 'é' };
    const bytes = encodeProtectedFrame(frame)!;
    expect(bytes.length).toBe(size);
    const chunks = [...frameChunks(bytes)];
    expect(chunks.length).toBe(Math.ceil(size / chunkBytes));
    expect(chunks.slice(0, -1).every((chunk) => chunk.length === 65_519 && chunk[0] === 0)).toBe(true);
    expect(chunks.at(-1)![0]).toBe(1);
    expect(await read(chunks)).toEqual(frame);
  });

  it('reassembles bytes before decoding a split Unicode code point', async () => {
    const frame = { ...base, snapshot: '\u200b'.repeat(34_000) };
    const bytes = encodeProtectedFrame(frame)!;
    expect(bytes.length).toBeGreaterThan(100 * 1024 - 1024);
    const split = bytes.indexOf(0xe2) + 1;
    const chunks = [Uint8Array.of(0, ...bytes.subarray(0, split)), ...frameChunks(bytes.subarray(split))];
    expect(await read(chunks)).toEqual(frame);
  });

  it('round-trips a synthetic screenshot-shaped data URL across several chunks', async () => {
    const bytes = Buffer.alloc(160_000, 3);
    const frame = { type: 'fixture.screenshot', image: `data:image/png;base64,${bytes.toString('base64')}` };
    const chunks = [...frameChunks(encodeProtectedFrame(frame)!)];
    expect(chunks.length).toBeGreaterThan(3);
    expect(await read(chunks)).toEqual(frame);
  });

  it('checks the size of the encoded JSON and rejects a one-byte overflow on receive', async () => {
    expect(maxProtectedFrameBytes).toBe(cap);
    expect(encodeProtectedFrame({ ...base, snapshot: '界'.repeat(Math.ceil(cap / 3)) })).toBeUndefined();
    expect(encodeProtectedFrame({ ...base, snapshot: '\\'.repeat(cap / 2) })).toBeUndefined();
    expect(() => [...frameChunks(new Uint8Array(cap + 1))]).toThrow('Invalid protected frame size');

    const chunks = [...frameChunks(new Uint8Array(cap))];
    chunks[chunks.length - 1] = Uint8Array.of(...chunks.at(-1)!, 0);
    await expect(read(chunks)).rejects.toThrow('Invalid protected frame chunk');
  });

  it.each([
    new Uint8Array(0), Uint8Array.of(1), Uint8Array.of(2, 1), new Uint8Array(65_520),
  ])('rejects invalid chunk %#', async (chunk) => {
    await expect(read([chunk])).rejects.toThrow('Invalid protected frame chunk');
  });

  it('discards an interrupted frame and starts clean on the next read', async () => {
    await expect(read([Uint8Array.of(0, 123)])).rejects.toThrow('Incomplete stream');
    const frame = { type: 'pong', seq: 1 };
    expect(await read([...frameChunks(encodeProtectedFrame(frame)!)])).toEqual(frame);
  });
});
