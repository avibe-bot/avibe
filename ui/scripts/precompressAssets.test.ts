import { mkdtemp, mkdir, readFile, rm, symlink, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { brotliDecompressSync } from 'node:zlib';

import { afterEach, describe, expect, it } from 'vitest';

import {
  brotliCompressAssetSync,
  isCompressibleAssetName,
  precompressAssets,
  precompressAssetsDir,
} from './precompressAssets';

const tempDirs: string[] = [];

async function makeTempDir(): Promise<string> {
  const dir = await mkdtemp(join(tmpdir(), 'avibe-precompress-'));
  tempDirs.push(dir);
  return dir;
}

afterEach(async () => {
  while (tempDirs.length > 0) {
    const dir = tempDirs.pop();
    if (dir) await rm(dir, { recursive: true, force: true });
  }
});

describe('isCompressibleAssetName', () => {
  it('accepts only .js, .css, .svg, and .json and rejects .br and binary extensions', () => {
    expect(isCompressibleAssetName('index-abc123.js')).toBe(true);
    expect(isCompressibleAssetName('index-abc123.CSS')).toBe(true);
    expect(isCompressibleAssetName('icon-abc123.svg')).toBe(true);
    expect(isCompressibleAssetName('manifest-abc123.json')).toBe(true);

    expect(isCompressibleAssetName('index-abc123.js.br')).toBe(false);
    expect(isCompressibleAssetName('index.html')).toBe(false);
    expect(isCompressibleAssetName('logo-abc123.png')).toBe(false);
    expect(isCompressibleAssetName('font-abc123.ttf')).toBe(false);
    expect(isCompressibleAssetName('runtime-abc123.wasm')).toBe(false);
  });
});

describe('precompressAssetsDir', () => {
  it('writes valid .br sidecars for eligible assets >= 1024 B and skips small, binary, incompressible, and symlink files', async () => {
    const root = await makeTempDir();
    const assetsDir = join(root, 'assets');
    await mkdir(assetsDir);

    const jsContent = Buffer.from('export const message = "hello avibe";\n'.repeat(120));
    const cssContent = Buffer.from('.panel { display: flex; gap: 8px; }\n'.repeat(80));
    const svgContent = Buffer.from(`<svg>${'<rect width="10" height="10"/>'.repeat(80)}</svg>`);
    const jsonContent = Buffer.from(JSON.stringify({ items: Array.from({ length: 120 }, (_, i) => ({ id: i, ok: true })) }));
    const smallJs = Buffer.from('console.log("tiny");');
    const binaryPng = Buffer.concat([Buffer.from([0x89, 0x50, 0x4e, 0x47]), Buffer.alloc(2048, 0x42)]);
    // High-entropy pseudo-random bytes cannot shrink under Brotli.
    const incompressibleJs = Buffer.alloc(1200);
    let state = 0x12345678;
    for (let i = 0; i < incompressibleJs.length; i += 1) {
      state = (Math.imul(state, 1664525) + 1013904223) >>> 0;
      incompressibleJs[i] = state >>> 24;
    }

    await writeFile(join(root, 'index.html'), '<html>'.repeat(400));
    await writeFile(join(assetsDir, 'index-111.js'), jsContent);
    await writeFile(join(assetsDir, 'index-111.css'), cssContent);
    await writeFile(join(assetsDir, 'logo-111.svg'), svgContent);
    await writeFile(join(assetsDir, 'data-111.json'), jsonContent);
    await writeFile(join(assetsDir, 'small-111.js'), smallJs);
    await writeFile(join(assetsDir, 'logo-111.png'), binaryPng);
    await writeFile(join(assetsDir, 'random-111.js'), incompressibleJs);
    // Symlink inside assetsDir pointing outside must never be compressed.
    const outsideSecret = join(root, 'secret.js');
    await writeFile(outsideSecret, jsContent);
    await symlink(outsideSecret, join(assetsDir, 'link-111.js'));

    const summary = await precompressAssetsDir(assetsDir, { quality: 11 });

    expect(summary.compressed).toBe(4);
    expect(summary.skippedSmall).toBe(1);
    expect(summary.skippedLarger).toBe(1);
    expect(summary.compressedBytes).toBeLessThan(summary.rawBytes);

    for (const [name, original] of [
      ['index-111.js', jsContent],
      ['index-111.css', cssContent],
      ['logo-111.svg', svgContent],
      ['data-111.json', jsonContent],
    ] as const) {
      const sidecar = await readFile(join(assetsDir, `${name}.br`));
      expect(sidecar.length).toBeLessThan(original.length);
      expect(brotliDecompressSync(sidecar)).toEqual(original);
      expect(sidecar).toEqual(brotliCompressAssetSync(original, 11));
    }

    await expect(readFile(join(root, 'index.html.br'))).rejects.toThrow();
    await expect(readFile(join(assetsDir, 'small-111.js.br'))).rejects.toThrow();
    await expect(readFile(join(assetsDir, 'logo-111.png.br'))).rejects.toThrow();
    await expect(readFile(join(assetsDir, 'random-111.js.br'))).rejects.toThrow();
    await expect(readFile(join(assetsDir, 'link-111.js.br'))).rejects.toThrow();
  });

  it('skips design-only and i18n-surfaces builds when invoked as a Vite plugin', async () => {
    const root = await makeTempDir();
    const assetsDir = join(root, 'assets');
    await mkdir(assetsDir);
    await writeFile(join(assetsDir, 'app-111.js'), 'export const x = 1;\n'.repeat(120));

    const plugin = precompressAssets({ quality: 5 });
    const configResolved = plugin.configResolved as (config: { root: string; build: { outDir: string }; mode: string }) => void;
    const writeBundle = plugin.writeBundle as (
      outputOptions: { dir?: string },
      bundle: Record<string, unknown>,
    ) => Promise<void>;

    configResolved({ root, build: { outDir: '.' }, mode: 'i18n-surfaces' });
    await writeBundle({ dir: root }, { 'index.html': {} });
    await expect(readFile(join(assetsDir, 'app-111.js.br'))).rejects.toThrow();

    configResolved({ root, build: { outDir: '.' }, mode: 'production' });
    await writeBundle({ dir: root }, { 'design.html': {} });
    await expect(readFile(join(assetsDir, 'app-111.js.br'))).rejects.toThrow();

    await writeBundle({ dir: root }, { 'other.html': {} });
    await expect(readFile(join(assetsDir, 'app-111.js.br'))).rejects.toThrow();

    await writeBundle({ dir: root }, { 'index.html': {} });
    const br = await readFile(join(assetsDir, 'app-111.js.br'));
    expect(br.length).toBeGreaterThan(0);
  });
});
