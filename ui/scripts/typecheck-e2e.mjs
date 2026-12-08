// Type-checks every browser suite under e2e/, whether or not CI runs its cases.
//
//   node scripts/typecheck-e2e.mjs [e2e directory]
//
// The browser lanes check their own suites beside Playwright (scripts/e2e-suite.mjs),
// so a suite outside the lanes was checked by nobody: a prop a shared component
// made required broke one fixture unnoticed. This checks them all, and fails when
// a suite cannot be checked at all.
//
// A suite is a directory directly under e2e/ that holds a `*.spec.ts` or
// `*.spec.tsx`. Each needs a tsconfig.json beside its specs; a directory with a
// tsconfig.json is checked whether or not it has specs. Shared helpers without
// specs (e2e/support) are checked through the suites that import them.
//
// Every suite runs its own isolated `tsc -p <tsconfig> --noEmit` invocation.
// To avoid re-checking the entire shared ui/src/ graph from scratch 25 times,
// suites run with `--incremental --tsBuildInfoFile <private temp copy>` seeded
// from a previously passing suite's `.tsbuildinfo` whose `compilerOptions`
// match and whose `affectsGlobalScope` files (as recorded by TypeScript itself
// in `.tsbuildinfo`) are all present in the target suite's program. Requiring
// `seed.globalScopeFiles ⊆ target.fileSet` avoids TypeScript 7.0.2's
// incremental invalidation gap when a global-scope-affecting file is removed
// from a seeded buildinfo while letting TypeScript natively reuse cached
// diagnostics for shared modules.
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import { createRequire } from 'node:module';
import os from 'node:os';
import path from 'node:path';

const require = createRequire(import.meta.url);
const TSC = path.join(path.dirname(require.resolve('typescript/package.json')), 'bin/tsc');
const INSPECT_CONCURRENCY = Math.max(1, Math.min(4, os.availableParallelism()));
// Native tsc (TS 7) is itself multi-threaded and uses ~1.5-2 GB RAM on a cold
// full-UI check; capping concurrent checks at 2 avoids CPU/cache/memory
// thrashing on 4-vCPU CI runners.
const CHECK_CONCURRENCY = Math.max(1, Math.min(2, os.availableParallelism()));
const DECLARATION_FILE_RE = /\.d\.[cm]?ts$/i;
const DEFAULT_LIB_FILE_RE = /(?:^|[/\\])lib(?:\.[^/\\]+)?\.d\.ts$/i;

const root = path.resolve(process.argv[2] ?? 'e2e');
const label = (file) => path.relative(process.cwd(), file) || '.';
const CASE_INSENSITIVE_FS = process.platform === 'darwin' || process.platform === 'win32';
const normalizeCase = (value) => (CASE_INSENSITIVE_FS ? value.toLowerCase() : value);
const canonicalPath = (file) => {
  if (file.startsWith('bundled:///')) return normalizeCase(file);
  const resolved = path.resolve(file);
  try { return normalizeCase(fs.realpathSync.native(resolved)); } catch { return normalizeCase(resolved); }
};

const tmpDir = fs.realpathSync.native(fs.mkdtempSync(path.join(os.tmpdir(), 'avibe-typecheck-e2e-')));
function cleanupTmpDir() {
  try { fs.rmSync(tmpDir, { recursive: true, force: true }); } catch { /* best-effort cleanup */ }
}
process.on('exit', cleanupTmpDir);
for (const signal of ['SIGINT', 'SIGTERM']) {
  process.on(signal, () => {
    cleanupTmpDir();
    process.exit(128 + (signal === 'SIGINT' ? 2 : 15));
  });
}

function runTsc(args, { threads } = {}) {
  return new Promise((resolve) => {
    const started = performance.now();
    const env = threads ? { ...process.env, GOMAXPROCS: String(threads) } : process.env;
    const child = spawn(process.execPath, [TSC, ...args], { stdio: ['ignore', 'pipe', 'pipe'], env });
    let stdout = '';
    let stderr = '';
    child.stdout.on('data', (chunk) => { stdout += chunk; });
    child.stderr.on('data', (chunk) => { stderr += chunk; });
    child.on('error', (error) => {
      resolve({ code: 1, stdout, stderr: `${stderr}${error.message}\n`, seconds: (performance.now() - started) / 1000 });
    });
    child.on('close', (code) => {
      resolve({ code: code ?? 1, stdout, stderr, seconds: (performance.now() - started) / 1000 });
    });
  });
}

async function runPool(items, concurrency, worker) {
  const queue = items.map((item, index) => ({ item, index }));
  const results = new Array(items.length);
  await Promise.all(
    Array.from({ length: Math.min(concurrency, items.length) }, async () => {
      while (queue.length) {
        const { item, index } = queue.shift();
        results[index] = await worker(item, index);
      }
    }),
  );
  return results;
}

// Inspect each suite's resolved options and file list to schedule cache-similar
// suites together and pick a sound `.tsbuildinfo` seed.
async function inspectSuite(tsconfig) {
  const [shown, listed] = await Promise.all([
    runTsc(['-p', tsconfig, '--showConfig']),
    runTsc(['-p', tsconfig, '--noEmit', '--listFilesOnly']),
  ]);
  if (shown.code !== 0 || listed.code !== 0) {
    return { tsconfig, canSeed: false, optsKey: tsconfig, dtsKey: '', dtsSet: new Set(), fileSet: new Set() };
  }

  let config;
  try { config = JSON.parse(shown.stdout); } catch {
    return { tsconfig, canSeed: false, optsKey: tsconfig, dtsKey: '', dtsSet: new Set(), fileSet: new Set() };
  }
  const compilerOptions = config.compilerOptions ?? {};
  const files = listed.stdout.trim().split(/\r?\n/u).filter(Boolean).map(canonicalPath);
  if (
    compilerOptions.composite ||
    compilerOptions.noResolve ||
    !Array.isArray(config.files) ||
    config.files.length === 0 ||
    files.length === 0
  ) {
    return { tsconfig, canSeed: false, optsKey: tsconfig, dtsKey: '', dtsSet: new Set(), fileSet: new Set() };
  }

  const normalizedOpts = Object.fromEntries(
    Object.keys(compilerOptions)
      .filter((key) => key !== 'tsBuildInfoFile')
      .sort()
      .map((key) => [key, compilerOptions[key]]),
  );
  const optsKey = JSON.stringify(normalizedOpts);
  const fileSet = new Set(files);
  const dtsFiles = files.filter((file) => DECLARATION_FILE_RE.test(file)).sort();
  const libBasenames = new Set(
    dtsFiles.filter((file) => DEFAULT_LIB_FILE_RE.test(file)).map((file) => normalizeCase(path.basename(file))),
  );
  // Pure scheduling hint: prefer suites whose own root files do not contain
  // `declare global` as bucket leaders so their `.tsbuildinfo` can seed siblings.
  const suiteDir = path.dirname(tsconfig);
  const hasOwnGlobal = config.files.some((file) => {
    try { return fs.readFileSync(path.resolve(suiteDir, file), 'utf8').includes('declare global'); } catch { return false; }
  });
  return {
    tsconfig,
    canSeed: true,
    hasOwnGlobal,
    optsKey,
    dtsKey: JSON.stringify(dtsFiles),
    dtsSet: new Set(dtsFiles),
    fileSet,
    libBasenames,
  };
}

// Read TypeScript's own `affectsGlobalScope` markers from a freshly emitted
// `.tsbuildinfo` file. Returns `null` if the file cannot be parsed (fail closed:
// do not use as a seed).
function readGlobalScopeFiles(infoPath) {
  let parsed;
  try { parsed = JSON.parse(fs.readFileSync(infoPath, 'utf8')); } catch { return null; }
  const fileNames = parsed?.fileNames;
  const fileInfos = parsed?.fileInfos;
  if (!Array.isArray(fileNames) || !Array.isArray(fileInfos) || fileNames.length !== fileInfos.length) {
    return null;
  }
  const baseDir = path.dirname(infoPath);
  const files = [];
  const bareLibs = [];
  for (let index = 0; index < fileNames.length; index += 1) {
    const info = fileInfos[index];
    if (info && typeof info === 'object' && info.affectsGlobalScope) {
      const entry = fileNames[index];
      // TypeScript records default lib files (e.g. `lib.es5.d.ts`) as bare
      // basenames in `.tsbuildinfo`, while `--listFilesOnly` prints full paths.
      if (!entry.startsWith('.') && !path.isAbsolute(entry) && !entry.includes('/') && !entry.includes('\\')) {
        bareLibs.push(normalizeCase(entry));
      } else {
        files.push(canonicalPath(path.resolve(baseDir, entry)));
      }
    }
  }
  return { files, bareLibs };
}

function pickBestSeed(suite, completed) {
  let best = null;
  let bestDtsDiff = Infinity;
  let bestFileOverlap = -1;
  for (const candidate of completed) {
    if (candidate.optsKey !== suite.optsKey) continue;
    // Never remove a global-scope-affecting file when seeding from an earlier
    // buildinfo: every `affectsGlobalScope` file in the seed must still exist
    // in the target suite's resolved program.
    let removesGlobal = false;
    for (const globalFile of candidate.globalScopeFiles.files) {
      if (!suite.fileSet.has(globalFile)) {
        removesGlobal = true;
        break;
      }
    }
    if (!removesGlobal) {
      for (const bareLib of candidate.globalScopeFiles.bareLibs) {
        if (!suite.libBasenames.has(bareLib)) {
          removesGlobal = true;
          break;
        }
      }
    }
    if (removesGlobal) continue;

    let dtsOverlap = 0;
    for (const file of suite.dtsSet) if (candidate.dtsSet.has(file)) dtsOverlap += 1;
    const dtsDiff = suite.dtsSet.size + candidate.dtsSet.size - 2 * dtsOverlap;

    let fileOverlap = 0;
    const [smaller, larger] = suite.fileSet.size < candidate.fileSet.size
      ? [suite.fileSet, candidate.fileSet]
      : [candidate.fileSet, suite.fileSet];
    for (const file of smaller) if (larger.has(file)) fileOverlap += 1;

    if (dtsDiff < bestDtsDiff || (dtsDiff === bestDtsDiff && fileOverlap > bestFileOverlap)) {
      bestDtsDiff = dtsDiff;
      bestFileOverlap = fileOverlap;
      best = candidate;
    }
  }
  return best;
}

const suites = [];
const missing = [];
for (const entry of fs.readdirSync(root, { withFileTypes: true })) {
  if (!entry.isDirectory() || entry.name.startsWith('.')) continue;
  const directory = path.join(root, entry.name);
  const names = fs.readdirSync(directory);
  const tsconfig = path.join(directory, 'tsconfig.json');
  if (names.includes('tsconfig.json')) suites.push(tsconfig);
  else if (names.some((name) => /\.spec\.tsx?$/.test(name))) missing.push(directory);
}
suites.sort();
missing.sort();

const inspected = await runPool(suites, INSPECT_CONCURRENCY, inspectSuite);

// Group suites by `(compilerOptions, .d.ts set)` for cache locality: run each
// bucket's smallest program first (most likely to have a subset of global-scope
// files so it can seed larger siblings), then run the remaining suites in that
// bucket against the warm cache.
const buckets = new Map();
for (const suite of inspected) {
  const bucketKey = suite.canSeed ? `${suite.optsKey}\0${suite.dtsKey}` : `isolated:${suite.tsconfig}`;
  if (!buckets.has(bucketKey)) buckets.set(bucketKey, []);
  buckets.get(bucketKey).push(suite);
}
const leaders = [];
const followers = [];
for (const bucket of buckets.values()) {
  bucket.sort((a, b) =>
    Number(Boolean(a.hasOwnGlobal)) - Number(Boolean(b.hasOwnGlobal)) ||
    a.fileSet.size - b.fileSet.size ||
    a.tsconfig.localeCompare(b.tsconfig),
  );
  leaders.push(bucket[0]);
  for (const follower of bucket.slice(1)) followers.push(follower);
}
// Sort leaders smallest-first so programs with fewer `affectsGlobalScope` files
// finish first and can seed larger supersets under `seed.globalScopeFiles ⊆ target`.
leaders.sort((a, b) => a.fileSet.size - b.fileSet.size || a.tsconfig.localeCompare(b.tsconfig));
followers.sort((a, b) => b.fileSet.size - a.fileSet.size || a.tsconfig.localeCompare(b.tsconfig));

const completed = [];
let runCounter = 0;

async function checkSuite(suite, threads) {
  let result;
  if (!suite.canSeed) {
    result = await runTsc(['-p', suite.tsconfig, '--noEmit'], { threads });
  } else {
    const infoPath = path.join(tmpDir, `suite-${runCounter++}.tsbuildinfo`);
    const seed = pickBestSeed(suite, completed);
    if (seed && fs.existsSync(seed.infoPath)) {
      try { fs.copyFileSync(seed.infoPath, infoPath); } catch { /* fall back to unseeded run */ }
    }
    result = await runTsc(
      ['-p', suite.tsconfig, '--noEmit', '--incremental', '--tsBuildInfoFile', infoPath],
      { threads },
    );
    if (result.code === 0 && fs.existsSync(infoPath)) {
      const globalScopeFiles = readGlobalScopeFiles(infoPath);
      if (globalScopeFiles !== null) {
        completed.push({ ...suite, infoPath, globalScopeFiles });
      }
    }
  }

  const seconds = result.seconds.toFixed(1);
  if (result.code === 0) {
    console.log(`ok    ${label(suite.tsconfig)} (${seconds} s)`);
    return true;
  }
  console.error(`FAIL  ${label(suite.tsconfig)} (${seconds} s)\n${result.stdout}${result.stderr}`);
  return false;
}

const activeWorkers = Math.min(CHECK_CONCURRENCY, Math.max(leaders.length, followers.length));
const threadsPerWorker = activeWorkers > 1
  ? Math.max(1, Math.floor(os.availableParallelism() / activeWorkers))
  : undefined;

let results;
try {
  const leaderResults = await runPool(leaders, CHECK_CONCURRENCY, (suite) => checkSuite(suite, threadsPerWorker));
  const followerResults = await runPool(followers, CHECK_CONCURRENCY, (suite) => checkSuite(suite, threadsPerWorker));
  results = [...leaderResults, ...followerResults];
} finally {
  cleanupTmpDir();
}

for (const directory of missing) {
  console.error(`FAIL  ${label(directory)} has browser specs but no tsconfig.json, so nothing type-checks them`);
}
const failed = results.filter((passed) => !passed).length + missing.length;
if (suites.length + missing.length === 0) {
  console.error(`No e2e suite found under ${label(root)}`);
  process.exitCode = 1;
} else if (failed) {
  console.error(`${failed} of ${suites.length + missing.length} e2e suites failed their type check`);
  process.exitCode = 1;
} else {
  console.log(`${suites.length} e2e suites type-check`);
}
