// Duration-weighted LPT shard planner and runner for `ui/` Vitest CI shards.
//
// Zero external dependencies so planning and soundness tests work without
// `node_modules`. Runtime discovery mirrors `ui/vite.config.ts`:
//   - include: Vitest default `**/*.{test,spec}.?(c|m)[jt]s?(x)`
//   - exclude: Vitest default `**/node_modules/**`, `**/.git/**`, plus `e2e/**`
//
// In `--run` mode, the runner also seeds Vitest's native results cache
// (`node_modules/.vite/vitest/<sha1("")>/results.json`) with recorded per-file
// durations so Vitest's built-in `BaseSequencer` launches the slowest files
// (e.g. `scripts/localizedUserText.test.mjs`) immediately at t=0 instead of
// ordering by file size and creating a late serial tail.
import { spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

export const DEFAULT_PER_FILE_OVERHEAD_MS = 500;
export const DEFAULT_UNMEASURED_DURATION_MS = 500;
export const VITEST_INCLUDE_RE = /\.(?:test|spec)\.[cm]?[jt]sx?$/;
export const VITEST_EXCLUDED_ANYWHERE_DIRS = new Set(['node_modules', '.git']);
export const VITEST_EXCLUDED_ROOT_DIRS = new Set(['e2e']);
const SAFE_RELATIVE_PATH_RE = /^[A-Za-z0-9_./-]+$/;
const VITEST_RESULTS_CACHE_VERSION = '5.1.2';

function codePointCompare(a, b) {
  return a < b ? -1 : a > b ? 1 : 0;
}

function statSyncSafe(target) {
  try {
    return fs.statSync(target);
  } catch {
    return null;
  }
}

/**
 * Discover all Vitest test files under `uiRoot` matching `ui/vite.config.ts`.
 * Returns POSIX relative paths sorted in deterministic code-point order.
 */
export function discoverTestFiles(uiRoot) {
  const resolvedRoot = path.resolve(uiRoot);
  if (!fs.existsSync(resolvedRoot) || !fs.statSync(resolvedRoot).isDirectory()) {
    throw new Error(`UI root directory does not exist: ${resolvedRoot}`);
  }

  const found = [];
  function walk(absDir, relDir) {
    const entries = fs.readdirSync(absDir, { withFileTypes: true });
    entries.sort((a, b) => codePointCompare(a.name, b.name));
    for (const entry of entries) {
      const absPath = path.join(absDir, entry.name);
      const relPosix = relDir ? `${relDir}/${entry.name}` : entry.name;
      if (entry.isDirectory()) {
        if (VITEST_EXCLUDED_ANYWHERE_DIRS.has(entry.name)) continue;
        if (relDir === '' && VITEST_EXCLUDED_ROOT_DIRS.has(entry.name)) continue;
        walk(absPath, relPosix);
        continue;
      }
      if (entry.isFile() || (entry.isSymbolicLink() && statSyncSafe(absPath)?.isFile())) {
        if (VITEST_INCLUDE_RE.test(entry.name)) {
          found.push(relPosix);
        }
      }
    }
  }

  walk(resolvedRoot, '');
  found.sort(codePointCompare);
  if (found.length === 0) {
    throw new Error(`No Vitest test files discovered under ${resolvedRoot}`);
  }
  return found;
}

/**
 * Load per-file Vitest duration weights from JSON.
 * Fails closed on malformed JSON or invalid schema; tolerates a missing file
 * only when `required` is false.
 */
export function loadWeights(weightsPath, { required = false } = {}) {
  const defaults = {
    perFileOverheadMs: DEFAULT_PER_FILE_OVERHEAD_MS,
    defaultDurationMs: DEFAULT_UNMEASURED_DURATION_MS,
    durationsMs: {},
  };
  if (!weightsPath || !fs.existsSync(weightsPath)) {
    if (required) {
      throw new Error(`Required Vitest weights file does not exist: ${weightsPath}`);
    }
    return defaults;
  }

  let parsed;
  try {
    parsed = JSON.parse(fs.readFileSync(weightsPath, 'utf8'));
  } catch (error) {
    throw new Error(`Invalid Vitest weights JSON at ${weightsPath}: ${error.message}`);
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    throw new Error(`Vitest weights JSON must be an object: ${weightsPath}`);
  }

  const rawDurations = parsed.durations_ms ?? parsed;
  if (!rawDurations || typeof rawDurations !== 'object' || Array.isArray(rawDurations)) {
    throw new Error(`Vitest weights durations_ms must be an object: ${weightsPath}`);
  }

  const perFileOverheadMs = parsed.per_file_overhead_ms ?? DEFAULT_PER_FILE_OVERHEAD_MS;
  const defaultDurationMs = parsed.default_duration_ms ?? DEFAULT_UNMEASURED_DURATION_MS;
  if (typeof perFileOverheadMs !== 'number' || !Number.isFinite(perFileOverheadMs) || perFileOverheadMs < 0) {
    throw new Error(`Invalid per_file_overhead_ms in ${weightsPath}: ${perFileOverheadMs}`);
  }
  if (typeof defaultDurationMs !== 'number' || !Number.isFinite(defaultDurationMs) || defaultDurationMs <= 0) {
    throw new Error(`Invalid default_duration_ms in ${weightsPath}: ${defaultDurationMs}`);
  }

  const durationsMs = {};
  for (const [file, value] of Object.entries(rawDurations)) {
    if (typeof file !== 'string' || !file || typeof value !== 'number' || !Number.isFinite(value) || value < 0) {
      throw new Error(`Invalid duration weight for ${JSON.stringify(file)} in ${weightsPath}: ${value}`);
    }
    durationsMs[file] = value;
  }

  return { perFileOverheadMs, defaultDurationMs, durationsMs };
}

/**
 * Group files whose paths are case-insensitive substrings of each other
 * (for example `Foo.test.ts` and `Foo.test.tsx`).
 *
 * Vitest CLI positional arguments act as case-insensitive substring filters
 * (`testFile.includes(filter)`), so keeping colliding files in the same shard
 * prevents any file from executing twice across shards.
 */
export function groupFilterCollisions(files) {
  const sorted = [...files].sort(codePointCompare);
  const lower = sorted.map((file) => file.toLowerCase());
  const parent = sorted.map((_, index) => index);

  function find(x) {
    while (parent[x] !== x) {
      parent[x] = parent[parent[x]];
      x = parent[x];
    }
    return x;
  }

  function union(a, b) {
    const ra = find(a);
    const rb = find(b);
    if (ra !== rb) {
      if (ra < rb) parent[rb] = ra;
      else parent[ra] = rb;
    }
  }

  for (let i = 0; i < sorted.length; i += 1) {
    for (let j = i + 1; j < sorted.length; j += 1) {
      if (lower[j].includes(lower[i]) || lower[i].includes(lower[j])) {
        union(i, j);
      }
    }
  }

  const byRoot = new Map();
  for (let i = 0; i < sorted.length; i += 1) {
    const root = find(i);
    if (!byRoot.has(root)) byRoot.set(root, []);
    byRoot.get(root).push(sorted[i]);
  }
  return [...byRoot.values()].sort((a, b) => codePointCompare(a[0], b[0]));
}

/**
 * Partition `files` into `shardTotal` balanced shards using Longest Processing
 * Time first (LPT) with deterministic tie-breaking and exact-partition verification.
 */
export function planShards(files, shardTotal, weightsData = {}) {
  if (!Number.isInteger(shardTotal) || shardTotal < 1) {
    throw new Error(`shardTotal must be a positive integer, got: ${shardTotal}`);
  }
  if (!Array.isArray(files) || files.length === 0) {
    throw new Error('Cannot plan shards for an empty file list');
  }
  const uniqueFiles = new Set(files);
  if (uniqueFiles.size !== files.length) {
    throw new Error('Input file list contains duplicate paths');
  }

  const perFileOverheadMs = weightsData.perFileOverheadMs ?? DEFAULT_PER_FILE_OVERHEAD_MS;
  const defaultDurationMs = weightsData.defaultDurationMs ?? DEFAULT_UNMEASURED_DURATION_MS;
  const durationsMs = weightsData.durationsMs ?? {};

  const fileDuration = (file) => (
    Object.hasOwn(durationsMs, file) ? durationsMs[file] : defaultDurationMs
  );

  const groups = groupFilterCollisions(files).map((groupFiles) => {
    let rawMs = 0;
    let effectiveMs = 0;
    for (const file of groupFiles) {
      const duration = fileDuration(file);
      rawMs += duration;
      effectiveMs += duration + perFileOverheadMs;
    }
    return { files: groupFiles, rawMs, effectiveMs };
  });

  if (groups.length < shardTotal) {
    throw new Error(
      `Cannot partition ${groups.length} test group(s) across ${shardTotal} shard(s) without empty shards`,
    );
  }

  groups.sort(
    (a, b) => (b.effectiveMs - a.effectiveMs) || codePointCompare(a.files[0], b.files[0]),
  );

  const shards = Array.from({ length: shardTotal }, (_, index) => ({
    shard: index + 1,
    rawMs: 0,
    effectiveMs: 0,
    files: [],
  }));

  for (const group of groups) {
    let target = shards[0];
    for (let i = 1; i < shards.length; i += 1) {
      const candidate = shards[i];
      if (
        candidate.effectiveMs < target.effectiveMs
        || (candidate.effectiveMs === target.effectiveMs && candidate.files.length < target.files.length)
        || (
          candidate.effectiveMs === target.effectiveMs
          && candidate.files.length === target.files.length
          && candidate.shard < target.shard
        )
      ) {
        target = candidate;
      }
    }
    target.rawMs += group.rawMs;
    target.effectiveMs += group.effectiveMs;
    target.files.push(...group.files);
  }

  const seen = new Set();
  for (const shard of shards) {
    shard.files.sort(codePointCompare);
    if (shard.files.length === 0) {
      throw new Error(`Shard ${shard.shard}/${shardTotal} is empty`);
    }
    for (const file of shard.files) {
      if (seen.has(file)) {
        throw new Error(`Duplicate file across shards: ${file}`);
      }
      seen.add(file);
    }
  }
  if (seen.size !== uniqueFiles.size) {
    throw new Error(`Shard union mismatch: planned ${seen.size} of ${uniqueFiles.size} file(s)`);
  }

  return shards;
}

/**
 * Seed Vitest's native results cache (`node_modules/.vite/vitest/<sha1("")>/results.json`)
 * so `BaseSequencer.sort` starts the heaviest test files immediately at t=0.
 *
 * Returns the written cache path, or `null` if `node_modules` is absent or unwritable.
 */
export function seedVitestDurationCache(uiRoot, shardFiles, weightsData = {}) {
  const resolvedRoot = path.resolve(uiRoot);
  const nodeModulesDir = path.join(resolvedRoot, 'node_modules');
  if (!fs.existsSync(nodeModulesDir)) {
    return null;
  }
  const defaultDurationMs = weightsData.defaultDurationMs ?? DEFAULT_UNMEASURED_DURATION_MS;
  const durationsMs = weightsData.durationsMs ?? {};
  const projectHash = createHash('sha1').update('').digest('hex');
  const cacheDir = path.join(nodeModulesDir, '.vite', 'vitest', projectHash);
  const cachePath = path.join(cacheDir, 'results.json');
  const results = shardFiles.map((file) => [
    `:${file}`,
    {
      duration: Object.hasOwn(durationsMs, file) ? durationsMs[file] : defaultDurationMs,
      failed: false,
    },
  ]);

  try {
    fs.mkdirSync(cacheDir, { recursive: true });
    fs.writeFileSync(
      cachePath,
      JSON.stringify({ version: VITEST_RESULTS_CACHE_VERSION, results }),
      'utf8',
    );
    return cachePath;
  } catch (error) {
    console.warn(`Warning: unable to seed Vitest duration cache at ${cachePath}: ${error.message}`);
    return null;
  }
}

function validateSelectedFiles(uiRoot, files) {
  const realRoot = fs.realpathSync(uiRoot);
  for (const file of files) {
    if (
      typeof file !== 'string'
      || !SAFE_RELATIVE_PATH_RE.test(file)
      || file.startsWith('-')
      || file.startsWith('/')
      || file.includes('..')
    ) {
      throw new Error(`Unsafe Vitest file path: ${JSON.stringify(file)}`);
    }
    const absPath = path.join(uiRoot, file);
    if (!fs.existsSync(absPath)) {
      throw new Error(`Planned Vitest file does not exist: ${file}`);
    }
    const realFile = fs.realpathSync(absPath);
    if (!realFile.startsWith(`${realRoot}${path.sep}`)) {
      throw new Error(`Planned Vitest file escapes UI root: ${file}`);
    }
  }
}

function parseIntArg(flag, raw) {
  if (typeof raw !== 'string' || !/^[1-9][0-9]*$/.test(raw)) {
    throw new Error(`${flag} must be a positive integer, got: ${JSON.stringify(raw)}`);
  }
  return Number.parseInt(raw, 10);
}

export function parseCliArgs(argv) {
  const opts = {
    shard: null,
    total: null,
    mode: null,
    json: false,
    seedCache: true,
    root: process.cwd(),
    weights: null,
    extraVitestArgs: [],
  };

  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === '--') {
      opts.extraVitestArgs = argv.slice(i + 1);
      break;
    }
    if (arg === '--shard') {
      opts.shard = parseIntArg('--shard', argv[i + 1]);
      i += 1;
    } else if (arg.startsWith('--shard=')) {
      opts.shard = parseIntArg('--shard', arg.slice('--shard='.length));
    } else if (arg === '--total') {
      opts.total = parseIntArg('--total', argv[i + 1]);
      i += 1;
    } else if (arg.startsWith('--total=')) {
      opts.total = parseIntArg('--total', arg.slice('--total='.length));
    } else if (arg === '--plan') {
      if (opts.mode && opts.mode !== 'plan') throw new Error('Specify only one of --plan or --run');
      opts.mode = 'plan';
    } else if (arg === '--run') {
      if (opts.mode && opts.mode !== 'run') throw new Error('Specify only one of --plan or --run');
      opts.mode = 'run';
    } else if (arg === '--json') {
      opts.json = true;
    } else if (arg === '--no-seed-cache') {
      opts.seedCache = false;
    } else if (arg === '--root') {
      if (!argv[i + 1]) throw new Error('--root requires a directory path');
      opts.root = path.resolve(argv[i + 1]);
      i += 1;
    } else if (arg.startsWith('--root=')) {
      opts.root = path.resolve(arg.slice('--root='.length));
    } else if (arg === '--weights') {
      if (!argv[i + 1]) throw new Error('--weights requires a file path');
      opts.weights = path.resolve(argv[i + 1]);
      i += 1;
    } else if (arg.startsWith('--weights=')) {
      opts.weights = path.resolve(arg.slice('--weights='.length));
    } else {
      throw new Error(`Unknown argument: ${arg}`);
    }
  }

  if (opts.shard === null || opts.total === null) {
    throw new Error('Both --shard <1..N> and --total <N> are required');
  }
  if (opts.shard > opts.total) {
    throw new Error(`--shard (${opts.shard}) must be <= --total (${opts.total})`);
  }
  if (!opts.mode) {
    throw new Error('Specify either --plan or --run');
  }
  return opts;
}

export function main(argv = process.argv.slice(2)) {
  let opts;
  try {
    opts = parseCliArgs(argv);
  } catch (error) {
    console.error(`ci_vitest_shard: ${error.message}`);
    return 2;
  }

  let files;
  let weightsData;
  let shards;
  try {
    const defaultWeightsPath = path.join(opts.root, 'scripts', 'ci_vitest_weights.json');
    const weightsPath = opts.weights ?? defaultWeightsPath;
    files = discoverTestFiles(opts.root);
    weightsData = loadWeights(weightsPath, { required: Boolean(opts.weights) });
    shards = planShards(files, opts.total, weightsData);
  } catch (error) {
    console.error(`ci_vitest_shard: ${error.message}`);
    return 2;
  }

  const shardPlan = shards[opts.shard - 1];
  const durationsMs = weightsData.durationsMs;
  const defaultDurationMs = weightsData.defaultDurationMs;
  let topFile = shardPlan.files[0];
  let topMs = Object.hasOwn(durationsMs, topFile) ? durationsMs[topFile] : defaultDurationMs;
  for (const file of shardPlan.files) {
    const ms = Object.hasOwn(durationsMs, file) ? durationsMs[file] : defaultDurationMs;
    if (ms > topMs) {
      topMs = ms;
      topFile = file;
    }
  }

  if (opts.mode === 'plan') {
    if (opts.json) {
      process.stdout.write(`${JSON.stringify({
        shard: shardPlan.shard,
        total: opts.total,
        total_files: files.length,
        shard_files: shardPlan.files.length,
        estimated_raw_ms: shardPlan.rawMs,
        estimated_effective_ms: shardPlan.effectiveMs,
        top_file: topFile,
        top_ms: topMs,
        files: shardPlan.files,
      }, null, 2)}\n`);
    } else {
      for (const file of shardPlan.files) {
        process.stdout.write(`${file}\n`);
      }
    }
    return 0;
  }

  try {
    validateSelectedFiles(opts.root, shardPlan.files);
  } catch (error) {
    console.error(`ci_vitest_shard: ${error.message}`);
    return 2;
  }

  const measuredCount = shardPlan.files.filter((file) => Object.hasOwn(durationsMs, file)).length;
  console.log(
    `Planned ${files.length} Vitest file(s) across ${opts.total} shard(s); `
    + `shard ${opts.shard}/${opts.total} has ${shardPlan.files.length} file(s) `
    + `(${measuredCount} measured), estimated test sum ${(shardPlan.rawMs / 1000).toFixed(1)}s `
    + `(top: ${topFile} ${(topMs / 1000).toFixed(1)}s).`,
  );

  if (opts.seedCache) {
    seedVitestDurationCache(opts.root, shardPlan.files, weightsData);
  }

  const npxCmd = process.platform === 'win32' ? 'npx.cmd' : 'npx';
  const result = spawnSync(
    npxCmd,
    ['--no-install', 'vitest', 'run', ...opts.extraVitestArgs, ...shardPlan.files],
    { cwd: opts.root, stdio: 'inherit' },
  );
  if (result.error) {
    console.error(`ci_vitest_shard: failed to spawn vitest: ${result.error.message}`);
    return 1;
  }
  if (result.signal) {
    console.error(`ci_vitest_shard: vitest terminated by signal ${result.signal}`);
    return 1;
  }
  return result.status ?? 1;
}

const isEntrypoint = (() => {
  if (!process.argv[1]) return false;
  try {
    return fs.realpathSync(fileURLToPath(import.meta.url)) === fs.realpathSync(process.argv[1]);
  } catch {
    return import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href;
  }
})();

if (isEntrypoint) {
  process.exit(main());
}
