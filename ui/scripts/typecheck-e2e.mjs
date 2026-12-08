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
// from a previously passing suite's immutable `.tsbuildinfo` whose
// `compilerOptions` match and whose `affectsGlobalScope` files (as recorded by
// TypeScript itself in `.tsbuildinfo`) are all present in the target suite's
// program. Requiring `seed.globalScopeFiles ⊆ target.fileSet` avoids
// TypeScript 7.0.2's incremental invalidation gap when a global-scope-affecting
// file is removed from a seeded buildinfo while letting TypeScript natively
// reuse cached diagnostics for shared modules.
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import { createRequire } from 'node:module';
import os from 'node:os';
import path from 'node:path';

const require = createRequire(import.meta.url);
const TSC = path.join(path.dirname(require.resolve('typescript/package.json')), 'bin/tsc');
const AVAILABLE_CPUS = Math.max(1, os.availableParallelism());

function parsePositiveInt(value) {
  if (!value) return null;
  const parsed = Number.parseInt(String(value), 10);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : null;
}

const MAX_WORKERS = parsePositiveInt(process.env.AVIBE_E2E_TYPECHECK_CONCURRENCY)
  ?? Math.max(1, Math.min(4, AVAILABLE_CPUS));
const INSPECT_CONCURRENCY = Math.max(1, Math.min(4, AVAILABLE_CPUS));
const CALLER_GOMAXPROCS = parsePositiveInt(process.env.GOMAXPROCS);
const TOTAL_THREAD_BUDGET = CALLER_GOMAXPROCS
  ? Math.min(AVAILABLE_CPUS, CALLER_GOMAXPROCS)
  : AVAILABLE_CPUS;

const DECLARATION_FILE_RE = /\.d\.[cm]?ts$/i;
const DEFAULT_LIB_FILE_RE = /(?:^|[/\\])lib(?:\.[^/\\]+)?\.d\.ts$/i;
const AMBIENT_OR_AUGMENT_RE = /\bdeclare\s+(?:module|global)\b/;

const root = path.resolve(process.argv[2] ?? 'e2e');
const label = (file) => path.relative(process.cwd(), file) || '.';
const CASE_INSENSITIVE_FS = process.platform === 'darwin' || process.platform === 'win32';
const normalizeCase = (value) => (CASE_INSENSITIVE_FS ? value.toLowerCase() : value);
const canonicalPath = (file) => {
  if (file.startsWith('bundled:///')) return normalizeCase(file);
  const resolved = path.resolve(file);
  try { return normalizeCase(fs.realpathSync.native(resolved)); } catch { return normalizeCase(resolved); }
};

const activeChildren = new Set();
const tmpDir = fs.realpathSync.native(fs.mkdtempSync(path.join(os.tmpdir(), 'avibe-typecheck-e2e-')));
function cleanupTmpDir() {
  try { fs.rmSync(tmpDir, { recursive: true, force: true }); } catch { /* best-effort cleanup */ }
}
process.on('exit', cleanupTmpDir);
for (const signal of ['SIGINT', 'SIGTERM']) {
  process.on(signal, () => {
    for (const child of activeChildren) {
      try { child.kill(signal); } catch { /* ignore already exited child */ }
    }
    cleanupTmpDir();
    process.exit(128 + (signal === 'SIGINT' ? 2 : 15));
  });
}

function runTsc(args, { threads } = {}) {
  return new Promise((resolve) => {
    const started = performance.now();
    const env = threads ? { ...process.env, GOMAXPROCS: String(threads) } : process.env;
    const child = spawn(process.execPath, [TSC, ...args], { stdio: ['ignore', 'pipe', 'pipe'], env });
    activeChildren.add(child);
    let stdout = '';
    let stderr = '';
    let settled = false;
    child.stdout.on('data', (chunk) => { stdout += chunk; });
    child.stderr.on('data', (chunk) => { stderr += chunk; });
    child.on('error', (error) => {
      activeChildren.delete(child);
      if (settled) return;
      settled = true;
      resolve({ code: 1, stdout, stderr: `${stderr}${error.message}\n`, seconds: (performance.now() - started) / 1000 });
    });
    child.on('close', (code, signal) => {
      activeChildren.delete(child);
      if (settled) return;
      settled = true;
      resolve({ code: signal ? 1 : (code ?? 1), stdout, stderr, seconds: (performance.now() - started) / 1000 });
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

const augDtsCache = new Map();
function isAugmentingDts(filePath) {
  const cached = augDtsCache.get(filePath);
  if (cached !== undefined) return cached;
  let result = false;
  if (!filePath.startsWith('bundled:///')) {
    try {
      result = AMBIENT_OR_AUGMENT_RE.test(fs.readFileSync(filePath, 'utf8'));
    } catch {
      result = false;
    }
  }
  augDtsCache.set(filePath, result);
  return result;
}

function setOverlap(a, b) {
  let overlap = 0;
  const [smaller, larger] = a.size < b.size ? [a, b] : [b, a];
  for (const item of smaller) if (larger.has(item)) overlap += 1;
  return overlap;
}

function isStrictSubset(smaller, larger) {
  if (smaller.size >= larger.size) return false;
  for (const item of smaller) if (!larger.has(item)) return false;
  return true;
}

// Inspect each suite's resolved options and file list to schedule cache-similar
// suites together and pick a sound `.tsbuildinfo` seed.
async function inspectSuite(tsconfig) {
  const [shown, listed] = await Promise.all([
    runTsc(['-p', tsconfig, '--showConfig'], { threads: 1 }),
    runTsc(['-p', tsconfig, '--noEmit', '--listFilesOnly'], { threads: 1 }),
  ]);
  if (shown.code !== 0 || listed.code !== 0) {
    return {
      tsconfig,
      canSeed: false,
      optsKey: tsconfig,
      augKey: '',
      augDtsSet: new Set(),
      dtsSet: new Set(),
      fileSet: new Set(),
      libBasenames: new Set(),
    };
  }

  let config;
  try { config = JSON.parse(shown.stdout); } catch {
    return {
      tsconfig,
      canSeed: false,
      optsKey: tsconfig,
      augKey: '',
      augDtsSet: new Set(),
      dtsSet: new Set(),
      fileSet: new Set(),
      libBasenames: new Set(),
    };
  }
  const compilerOptions = config.compilerOptions ?? {};
  const rawFiles = listed.stdout.trim().split(/\r?\n/u).filter(Boolean);
  const files = rawFiles.map(canonicalPath);
  if (
    compilerOptions.composite ||
    compilerOptions.noResolve ||
    !Array.isArray(config.files) ||
    config.files.length === 0 ||
    files.length === 0
  ) {
    return {
      tsconfig,
      canSeed: false,
      optsKey: tsconfig,
      augKey: '',
      augDtsSet: new Set(),
      dtsSet: new Set(),
      fileSet: new Set(),
      libBasenames: new Set(),
    };
  }

  const normalizedOpts = Object.fromEntries(
    Object.keys(compilerOptions)
      .filter((key) => key !== 'tsBuildInfoFile')
      .sort()
      .map((key) => [key, compilerOptions[key]]),
  );
  const optsKey = JSON.stringify(normalizedOpts);
  const fileSet = new Set(files);
  const dtsFiles = [];
  const augDtsFiles = [];
  for (let i = 0; i < rawFiles.length; i += 1) {
    const canon = files[i];
    if (!DECLARATION_FILE_RE.test(canon)) continue;
    dtsFiles.push(canon);
    if (isAugmentingDts(rawFiles[i])) augDtsFiles.push(canon);
  }
  dtsFiles.sort();
  augDtsFiles.sort();
  const libBasenames = new Set(
    dtsFiles.filter((file) => DEFAULT_LIB_FILE_RE.test(file)).map((file) => normalizeCase(path.basename(file))),
  );
  // Pure scheduling hint: prefer suites whose own root files do not contain
  // `declare global` as cluster seeds so their `.tsbuildinfo` can seed siblings.
  const suiteDir = path.dirname(tsconfig);
  const hasOwnGlobal = config.files.some((file) => {
    try { return fs.readFileSync(path.resolve(suiteDir, file), 'utf8').includes('declare global'); } catch { return false; }
  });
  return {
    tsconfig,
    canSeed: true,
    hasOwnGlobal,
    optsKey,
    augKey: JSON.stringify(augDtsFiles),
    augDtsSet: new Set(augDtsFiles),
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
  let bestAddedAug = Infinity;
  let bestRemovedAug = Infinity;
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

    const fileOverlap = setOverlap(suite.fileSet, candidate.fileSet);
    // Avoid seeding a large program from a tiny unrelated program (e.g. 300
    // files into 1250 files): invalidating and rewriting buildinfo on a near-
    // total miss is slower than running unseeded.
    if (fileOverlap * 2 < suite.fileSet.size) continue;

    let augOverlap = 0;
    for (const file of suite.augDtsSet) if (candidate.augDtsSet.has(file)) augOverlap += 1;
    // Adding a module/global-augmenting `.d.ts` invalidates all importers of
    // the augmented module, whereas removing a non-global `.d.ts` keeps cached
    // diagnostics valid; strongly prefer seeds with zero added augmentations.
    const addedAug = suite.augDtsSet.size - augOverlap;
    const removedAug = candidate.augDtsSet.size - augOverlap;
    const dtsDiff = suite.dtsSet.size + candidate.dtsSet.size - 2 * setOverlap(suite.dtsSet, candidate.dtsSet);

    const better =
      addedAug < bestAddedAug ||
      (addedAug === bestAddedAug && removedAug < bestRemovedAug) ||
      (addedAug === bestAddedAug && removedAug === bestRemovedAug && dtsDiff < bestDtsDiff) ||
      (addedAug === bestAddedAug && removedAug === bestRemovedAug && dtsDiff === bestDtsDiff && fileOverlap > bestFileOverlap);
    if (better) {
      bestAddedAug = addedAug;
      bestRemovedAug = removedAug;
      bestDtsDiff = dtsDiff;
      bestFileOverlap = fileOverlap;
      best = candidate;
    }
  }
  return best;
}

// Partition suites into cache-compatible clusters and build an acyclic seed
// dependency DAG so cluster seeds run concurrently up front and unlock their
// followers immediately without a global idle barrier.
function buildSchedule(inspectedSuites) {
  const clusterMap = new Map();
  for (const suite of inspectedSuites) {
    const key = suite.canSeed ? `${suite.optsKey}\0${suite.augKey}` : `isolated:${suite.tsconfig}`;
    if (!clusterMap.has(key)) clusterMap.set(key, []);
    clusterMap.get(key).push(suite);
  }

  const clusters = [];
  for (const members of clusterMap.values()) {
    members.sort((a, b) =>
      Number(Boolean(a.hasOwnGlobal)) - Number(Boolean(b.hasOwnGlobal)) ||
      a.fileSet.size - b.fileSet.size ||
      a.tsconfig.localeCompare(b.tsconfig),
    );
    const seed = members[0];
    const followers = members.slice(1).sort((a, b) => b.fileSet.size - a.fileSet.size || a.tsconfig.localeCompare(b.tsconfig));
    clusters.push({
      seed,
      followers,
      size: members.length,
      parent: null,
      children: [],
      downstreamCount: followers.length,
    });
  }

  const multiMemberClusters = clusters.filter((c) => c.seed.canSeed && c.size >= 2);

  // Rule A: attach cluster C to a multi-member cluster P with the same optsKey
  // whose augmentation set strictly contains C's by exactly one declaration
  // file and whose overall `.d.ts` set differs by only that file (zero added
  // augmentations when P seeds C, without pulling in an extra subsystem).
  // Strictly increasing |augDtsSet| among multi-member clusters guarantees
  // acyclicity.
  for (const cluster of clusters) {
    if (!cluster.seed.canSeed) continue;
    let bestParent = null;
    let bestOverlap = -1;
    for (const candidate of multiMemberClusters) {
      if (candidate === cluster || candidate.seed.optsKey !== cluster.seed.optsKey) continue;
      if (!isStrictSubset(cluster.seed.augDtsSet, candidate.seed.augDtsSet)) continue;
      const extraAug = candidate.seed.augDtsSet.size - cluster.seed.augDtsSet.size;
      if (extraAug !== 1) continue;
      const dtsDiff = cluster.seed.dtsSet.size + candidate.seed.dtsSet.size
        - 2 * setOverlap(cluster.seed.dtsSet, candidate.seed.dtsSet);
      if (dtsDiff !== 1) continue;
      const overlap = setOverlap(cluster.seed.fileSet, candidate.seed.fileSet);
      const extraFiles = candidate.seed.fileSet.size - overlap;
      if (extraFiles > 25 || overlap * 5 < cluster.seed.fileSet.size * 4) continue;
      if (
        overlap > bestOverlap ||
        (overlap === bestOverlap && candidate.seed.tsconfig < bestParent.seed.tsconfig)
      ) {
        bestParent = candidate;
        bestOverlap = overlap;
      }
    }
    if (bestParent) {
      cluster.parent = bestParent;
      bestParent.children.push(cluster);
    }
  }

  // Rule B: attach remaining singleton clusters to the closest multi-member
  // subset cluster so heavy singletons (e.g. suites adding one extra .d.ts)
  // reuse a warm buildinfo instead of racing cold. Singletons never have
  // dependents, preserving acyclicity.
  for (const cluster of clusters) {
    if (cluster.parent || !cluster.seed.canSeed || cluster.size !== 1) continue;
    let bestParent = null;
    let bestAugSize = -1;
    let bestOverlap = -1;
    for (const candidate of multiMemberClusters) {
      if (candidate.seed.optsKey !== cluster.seed.optsKey) continue;
      if (!isStrictSubset(candidate.seed.augDtsSet, cluster.seed.augDtsSet)) continue;
      const overlap = setOverlap(cluster.seed.fileSet, candidate.seed.fileSet);
      if (overlap * 2 < cluster.seed.fileSet.size) continue;
      const augSize = candidate.seed.augDtsSet.size;
      if (
        augSize > bestAugSize ||
        (augSize === bestAugSize && overlap > bestOverlap) ||
        (augSize === bestAugSize && overlap === bestOverlap && candidate.seed.tsconfig < bestParent.seed.tsconfig)
      ) {
        bestParent = candidate;
        bestAugSize = augSize;
        bestOverlap = overlap;
      }
    }
    if (bestParent) {
      cluster.parent = bestParent;
      bestParent.children.push(cluster);
    }
  }

  function countDownstream(cluster) {
    let total = cluster.followers.length;
    for (const child of cluster.children) total += 1 + countDownstream(child);
    cluster.downstreamCount = total;
    return total;
  }
  for (const cluster of clusters) {
    if (!cluster.parent) countDownstream(cluster);
  }

  return clusters;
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
const clusters = buildSchedule(inspected);

const completed = [];
const failures = [];
let runCounter = 0;

async function checkSuite(suite, threads, { isRootSeed = false } = {}) {
  let result;
  if (!suite.canSeed) {
    result = await runTsc(['-p', suite.tsconfig, '--noEmit'], { threads });
  } else {
    const infoPath = path.join(tmpDir, `suite-${runCounter++}.tsbuildinfo`);
    // Root cluster seeds own a distinct module-augmentation profile and have no
    // parent cluster; run them cold instead of invalidating an unrelated seed's
    // `.tsbuildinfo` (which is slower than checking cold in TS 7).
    const seed = isRootSeed ? null : pickBestSeed(suite, completed);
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
  failures.push({
    tsconfig: suite.tsconfig,
    seconds,
    stdout: result.stdout,
    stderr: result.stderr,
  });
  return false;
}

// Run the cluster DAG in one shared bounded worker pool: root cluster seeds
// execute immediately and unlock their followers and child clusters as soon as
// each seed finishes (even on failure, so every remaining suite still runs).
// Cold (unseeded) TS 7 checks each use ~1.3 GB RAM and 33M+ instantiations,
// so at most 2 cold checks run concurrently to prevent L3 cache/memory
// thrashing, while warm (seeded) followers fan out across all `maxWorkers`.
async function runClusterDag(allClusters, maxWorkers) {
  const ready = [];
  for (const cluster of allClusters) {
    if (!cluster.parent) {
      ready.push({ suite: cluster.seed, cluster, downstream: cluster.downstreamCount, isRootSeed: true });
    }
  }
  const sortReady = () => {
    ready.sort((a, b) =>
      Number(b.downstream > 0) - Number(a.downstream > 0) ||
      b.downstream - a.downstream ||
      b.suite.fileSet.size - a.suite.fileSet.size ||
      a.suite.tsconfig.localeCompare(b.suite.tsconfig),
    );
  };
  sortReady();

  const totalTasks = allClusters.reduce((sum, c) => sum + 1 + c.followers.length, 0);
  if (totalTasks === 0) return [];
  const workerCount = Math.min(maxWorkers, totalTasks);
  const maxColdWorkers = Math.min(2, workerCount);
  const coldThreads = maxColdWorkers > 1
    ? Math.max(1, Math.floor(TOTAL_THREAD_BUDGET / maxColdWorkers))
    : CALLER_GOMAXPROCS ?? undefined;
  const warmThreads = workerCount > 1
    ? Math.max(1, Math.floor(TOTAL_THREAD_BUDGET / workerCount))
    : CALLER_GOMAXPROCS ?? undefined;

  let finished = 0;
  let activeCold = 0;
  const results = [];
  const waiters = [];
  const wakeAll = () => {
    while (waiters.length) waiters.shift()();
  };

  const isHeavyTask = (task) => {
    if (task.isRootSeed || !task.suite.canSeed) return true;
    const seed = pickBestSeed(task.suite, completed);
    if (!seed) return true;
    const dtsDiff = task.suite.dtsSet.size + seed.dtsSet.size - 2 * setOverlap(task.suite.dtsSet, seed.dtsSet);
    return dtsDiff > 10;
  };

  await Promise.all(
    Array.from({ length: workerCount }, async () => {
      while (finished < totalTasks) {
        let taskIndex = -1;
        if (ready.length) {
          if (activeCold < maxColdWorkers) {
            taskIndex = 0;
          } else {
            taskIndex = ready.findIndex((candidate) => !isHeavyTask(candidate));
          }
        }
        if (taskIndex === -1) {
          await new Promise((resolve) => waiters.push(resolve));
          continue;
        }
        const [task] = ready.splice(taskIndex, 1);
        const heavy = isHeavyTask(task);
        if (heavy) activeCold += 1;
        let passed;
        try {
          passed = await checkSuite(task.suite, heavy ? coldThreads : warmThreads, { isRootSeed: Boolean(task.isRootSeed) });
        } finally {
          if (heavy) activeCold -= 1;
        }
        results.push(passed);
        finished += 1;
        if (task.cluster) {
          for (const follower of task.cluster.followers) {
            ready.push({ suite: follower, cluster: null, downstream: 0, isRootSeed: false });
          }
          for (const child of task.cluster.children) {
            ready.push({ suite: child.seed, cluster: child, downstream: child.downstreamCount, isRootSeed: false });
          }
          sortReady();
        }
        wakeAll();
      }
    }),
  );
  return results;
}

let results;
try {
  results = await runClusterDag(clusters, MAX_WORKERS);
} finally {
  cleanupTmpDir();
}

failures.sort((a, b) => label(a.tsconfig).localeCompare(label(b.tsconfig)));
for (const failure of failures) {
  console.error(`FAIL  ${label(failure.tsconfig)} (${failure.seconds} s)\n${failure.stdout}${failure.stderr}`);
}
for (const directory of missing) {
  console.error(`FAIL  ${label(directory)} has browser specs but no tsconfig.json, so nothing type-checks them`);
}
const failed = failures.length + missing.length;
if (suites.length + missing.length === 0) {
  console.error(`No e2e suite found under ${label(root)}`);
  process.exitCode = 1;
} else if (failed) {
  console.error(`${failed} of ${suites.length + missing.length} e2e suites failed their type check`);
  process.exitCode = 1;
} else if (results.length !== suites.length) {
  console.error(`Expected ${suites.length} e2e suite results, got ${results.length}`);
  process.exitCode = 1;
} else {
  console.log(`${suites.length} e2e suites type-check`);
}
