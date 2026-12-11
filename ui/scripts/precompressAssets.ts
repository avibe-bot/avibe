// Build-time Brotli (.br) precompression for static Web UI assets under
// `dist/assets/`. Uses Node's built-in `node:zlib` with zero extra npm
// dependencies so `vibe/ui_server.py` can serve precompressed `.br` sidecars
// directly from disk without burning CPU on per-request compression.
//
// Security boundary: ONLY public hashed build artifacts inside `dist/assets/`
// (`.js`, `.css`, `.svg`, `.json`) are precompressed. `index.html` and all
// top-level/dynamic documents are never precompressed.
import { readdir, readFile, unlink, writeFile } from 'node:fs/promises';
import { availableParallelism } from 'node:os';
import { extname, join, resolve } from 'node:path';
import { promisify } from 'node:util';
import { brotliCompress, brotliCompressSync, constants as zlibConstants } from 'node:zlib';
import type { Plugin } from 'vite';

const brotliCompressAsync = promisify(brotliCompress);

export const DEFAULT_MIN_BYTES = 1024;
export const DEFAULT_BROTLI_QUALITY = 11;
export const COMPRESSIBLE_EXTENSIONS = new Set(['.js', '.css', '.svg', '.json']);

export type PrecompressAssetsOptions = {
  minBytes?: number;
  quality?: number;
  concurrency?: number;
};

export type PrecompressSummary = {
  examined: number;
  compressed: number;
  skippedSmall: number;
  skippedLarger: number;
  rawBytes: number;
  compressedBytes: number;
};

export function isCompressibleAssetName(fileName: string): boolean {
  const lower = fileName.toLowerCase();
  if (lower.endsWith('.br')) return false;
  return COMPRESSIBLE_EXTENSIONS.has(extname(lower));
}

function brotliOptions(rawLength: number, quality: number) {
  return {
    params: {
      [zlibConstants.BROTLI_PARAM_MODE]: zlibConstants.BROTLI_MODE_TEXT,
      [zlibConstants.BROTLI_PARAM_QUALITY]: quality,
      [zlibConstants.BROTLI_PARAM_SIZE_HINT]: rawLength,
    },
  };
}

export function brotliCompressAssetSync(content: Buffer, quality = DEFAULT_BROTLI_QUALITY): Buffer {
  return brotliCompressSync(content, brotliOptions(content.length, quality));
}

export async function precompressAssetsDir(
  assetsDir: string,
  options: PrecompressAssetsOptions = {},
): Promise<PrecompressSummary> {
  const minBytes = options.minBytes ?? DEFAULT_MIN_BYTES;
  const quality = options.quality ?? DEFAULT_BROTLI_QUALITY;
  const summary: PrecompressSummary = {
    examined: 0,
    compressed: 0,
    skippedSmall: 0,
    skippedLarger: 0,
    rawBytes: 0,
    compressedBytes: 0,
  };

  let entries;
  try {
    entries = await readdir(assetsDir, { withFileTypes: true });
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return summary;
    throw error;
  }

  // Only regular files directly in `assetsDir` (never follow symlinks or recurse
  // outside the build asset directory).
  const candidates = entries
    .filter((entry) => entry.isFile() && isCompressibleAssetName(entry.name))
    .map((entry) => entry.name)
    .sort();

  if (candidates.length === 0) return summary;

  const maxWorkers = Math.max(
    1,
    Math.min(options.concurrency ?? availableParallelism(), 8, candidates.length),
  );
  let cursor = 0;

  const worker = async () => {
    while (true) {
      const index = cursor;
      cursor += 1;
      if (index >= candidates.length) return;

      const filePath = join(assetsDir, candidates[index]);
      const sidecarPath = `${filePath}.br`;
      const raw = await readFile(filePath);
      summary.examined += 1;

      if (raw.length < minBytes) {
        summary.skippedSmall += 1;
        await unlink(sidecarPath).catch((error: NodeJS.ErrnoException) => {
          if (error.code !== 'ENOENT') throw error;
        });
        continue;
      }

      const compressed = await brotliCompressAsync(raw, brotliOptions(raw.length, quality));
      if (compressed.length >= raw.length) {
        summary.skippedLarger += 1;
        await unlink(sidecarPath).catch((error: NodeJS.ErrnoException) => {
          if (error.code !== 'ENOENT') throw error;
        });
        continue;
      }

      await writeFile(sidecarPath, compressed);
      summary.compressed += 1;
      summary.rawBytes += raw.length;
      summary.compressedBytes += compressed.length;
    }
  };

  await Promise.all(Array.from({ length: maxWorkers }, () => worker()));
  return summary;
}

export function precompressAssets(options: PrecompressAssetsOptions = {}): Plugin {
  let root = process.cwd();
  let configuredOutDir = 'dist';
  let mode = 'production';

  return {
    name: 'avibe-precompress-assets',
    apply: 'build',
    configResolved(config) {
      root = config.root;
      configuredOutDir = config.build.outDir;
      mode = config.mode;
    },
    async writeBundle(outputOptions, bundle) {
      // `i18n:surfaces` only derives `src/i18n/surfaces.json`, and `design:build`
      // builds the standalone design canvas rather than the Web UI bundle.
      if (mode === 'i18n-surfaces') return;
      if ('design.html' in bundle && !('index.html' in bundle)) return;

      const outDir = outputOptions.dir ?? resolve(root, configuredOutDir);
      await precompressAssetsDir(join(outDir, 'assets'), options);
    },
  };
}
