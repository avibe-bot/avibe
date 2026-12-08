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
// Most suites share the same resolved compilerOptions and declaration set, and
// each would otherwise re-check the full ui/src/ dependency graph independently.
// Suites whose resolved compilerOptions, root `.d.ts` set, and module-resolution
// root match—and whose root files introduce no ambient declarations visible to
// any other suite—are checked in one shared `tsc` invocation. If a shared check
// fails for any reason, every suite in that group is re-checked individually so
// failure attribution and diagnostics remain 100% identical to running `tsc -p`
// per suite.
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import { createRequire } from 'node:module';
import os from 'node:os';
import path from 'node:path';
import { parseSync } from 'oxc-parser';

const require = createRequire(import.meta.url);
const TSC = path.join(path.dirname(require.resolve('typescript/package.json')), 'bin/tsc');
const CONFIG_CONCURRENCY = Math.max(1, Math.min(4, os.availableParallelism()));
// Native tsc (TS 7) is itself multi-threaded and uses ~1.5-2 GB RAM per full
// UI check; running two checks at a time avoids CPU/cache/memory thrashing on
// 4-vCPU CI runners while overlapping the remaining singletons with the main group.
const CHECK_CONCURRENCY = Math.max(1, Math.min(2, os.availableParallelism()));

const SINGLE_PATH_OPTIONS = [
  'baseUrl', 'declarationDir', 'mapRoot', 'outDir', 'outFile',
  'rootDir', 'sourceRoot', 'tsBuildInfoFile',
];
const ARRAY_PATH_OPTIONS = ['rootDirs', 'typeRoots'];
const PARSEABLE_SOURCE_RE = /\.[cm]?[jt]sx?$/i;
const DECLARATION_FILE_RE = /\.d\.[cm]?ts$/i;
const TRIPLE_SLASH_REF_RE = /^\/\s*<reference\b/u;

const root = path.resolve(process.argv[2] ?? 'e2e');
const label = (file) => path.relative(process.cwd(), file) || '.';
const escapeRegExp = (value) => value.replace(/[.*+?^${}()|[\]\\]/gu, '\\$&');

const activeTempConfigs = new Set();
function cleanupTempConfigs() {
  for (const file of activeTempConfigs) {
    try { fs.rmSync(file, { force: true }); } catch { /* best-effort cleanup */ }
  }
  activeTempConfigs.clear();
}
process.on('exit', cleanupTempConfigs);
for (const signal of ['SIGINT', 'SIGTERM']) {
  process.on(signal, () => {
    cleanupTempConfigs();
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

// Parse JSONC tsconfig safely without executing code, extracting `extends` and
// whether `compilerOptions.paths` is declared directly in this config file.
function readRawTsconfigMeta(configPath) {
  let text;
  try { text = fs.readFileSync(configPath, 'utf8'); } catch { return null; }
  if (text.includes('${configDir}')) return { hasConfigDirTemplate: true };
  const parsed = parseSync('tsconfig.js', `(${text})`, { preserveParens: false });
  if (parsed.errors.length > 0) return null;
  const expr = parsed.program.body[0]?.expression;
  if (expr?.type !== 'ObjectExpression') return null;

  let extendsValue = null;
  let hasPaths = false;
  for (const prop of expr.properties) {
    if (prop.type !== 'Property' || prop.computed) continue;
    const key = prop.key.type === 'Identifier' ? prop.key.name : prop.key.type === 'Literal' ? String(prop.key.value) : null;
    if (key === 'extends') {
      if (prop.value.type === 'Literal' && typeof prop.value.value === 'string') {
        extendsValue = prop.value.value;
      } else {
        // Array extends or non-literal: fail closed for path origin resolution.
        extendsValue = Symbol('complex-extends');
      }
    } else if (key === 'compilerOptions' && prop.value.type === 'ObjectExpression') {
      for (const opt of prop.value.properties) {
        if (opt.type !== 'Property' || opt.computed) continue;
        const optKey = opt.key.type === 'Identifier' ? opt.key.name : opt.key.type === 'Literal' ? String(opt.key.value) : null;
        if (optKey === 'paths') hasPaths = true;
      }
    }
  }
  return { extendsValue, hasPaths, hasConfigDirTemplate: false };
}

function resolveExtendsTarget(fromConfigPath, specifier) {
  if (typeof specifier !== 'string') return null;
  if (!specifier.startsWith('.') && !path.isAbsolute(specifier)) return null;
  const base = path.resolve(path.dirname(fromConfigPath), specifier);
  for (const candidate of [base, `${base}.json`, path.join(base, 'tsconfig.json')]) {
    try {
      if (fs.statSync(candidate).isFile()) return candidate;
    } catch { /* try next */ }
  }
  return null;
}

// Find the directory that anchors `compilerOptions.paths` along the `extends` chain.
// Returns `{ ok: true, pathsBaseDir, hasConfigDirTemplate: false }` or `{ ok: false }`.
function resolvePathsOrigin(configPath, compilerOptions) {
  const visited = new Set();
  let current = configPath;
  let pathsBaseDir = null;
  while (current && !visited.has(current)) {
    visited.add(current);
    const meta = readRawTsconfigMeta(current);
    if (!meta || meta.hasConfigDirTemplate) return { ok: false };
    if (!pathsBaseDir && meta.hasPaths) {
      pathsBaseDir = path.dirname(current);
    }
    if (!meta.extendsValue) break;
    const next = resolveExtendsTarget(current, meta.extendsValue);
    if (!next) return { ok: false };
    current = next;
  }
  if (compilerOptions.paths && !pathsBaseDir) return { ok: false };
  return { ok: true, pathsBaseDir };
}

function canonicalizeCompilerOptions(compilerOptions, suiteDir, pathsBaseDir) {
  const normalized = {};
  for (const key of Object.keys(compilerOptions).sort()) {
    const value = compilerOptions[key];
    if (SINGLE_PATH_OPTIONS.includes(key) && typeof value === 'string') {
      normalized[key] = path.resolve(suiteDir, value);
    } else if (ARRAY_PATH_OPTIONS.includes(key) && Array.isArray(value)) {
      normalized[key] = value.map((entry) => (typeof entry === 'string' ? path.resolve(suiteDir, entry) : entry));
    } else if (key === 'paths' && value && typeof value === 'object') {
      const anchor = typeof compilerOptions.baseUrl === 'string'
        ? path.resolve(suiteDir, compilerOptions.baseUrl)
        : pathsBaseDir;
      if (!anchor) return null;
      const resolvedPaths = {};
      for (const alias of Object.keys(value).sort()) {
        const targets = value[alias];
        resolvedPaths[alias] = Array.isArray(targets)
          ? targets.map((target) => (typeof target === 'string' ? path.resolve(anchor, target) : target))
          : targets;
      }
      normalized[key] = resolvedPaths;
    } else {
      normalized[key] = value;
    }
  }
  return normalized;
}

// Inspect a suite's non-.d.ts root files to verify they do not contribute ambient
// declarations that could mask errors in another suite. Only suite-private
// `declare global { interface Window { prop: ... } }` declarations are allowed
// to participate in the disjointness check; everything else stays isolated.
function analyzeSourceAmbient(filePath, compilerOptions) {
  if (!PARSEABLE_SOURCE_RE.test(filePath)) return { opaque: false, windowProps: [] };
  let code;
  try { code = fs.readFileSync(filePath, 'utf8'); } catch { return { opaque: true, windowProps: [] }; }
  const parsed = parseSync(filePath, code);
  if (parsed.errors.length > 0) return { opaque: true, windowProps: [] };

  for (const comment of parsed.comments) {
    if (comment.type === 'Line' && TRIPLE_SLASH_REF_RE.test(comment.value)) {
      return { opaque: true, windowProps: [] };
    }
  }

  // Without moduleDetection=force, a file with no import/export syntax is a
  // global script whose top-level bindings leak into the shared global scope.
  if (compilerOptions.moduleDetection !== 'force' && !parsed.module.hasModuleSyntax) {
    return { opaque: true, windowProps: [] };
  }

  const windowProps = [];
  for (const stmt of parsed.program.body) {
    if (stmt.type === 'TSNamespaceExportDeclaration') {
      return { opaque: true, windowProps: [] };
    }
    if (stmt.type !== 'TSModuleDeclaration') continue;
    if (stmt.kind === 'global') {
      const members = stmt.body?.body;
      if (!Array.isArray(members)) return { opaque: true, windowProps: [] };
      for (const decl of members) {
        if (
          decl.type !== 'TSInterfaceDeclaration' ||
          decl.id?.name !== 'Window' ||
          (decl.extends && decl.extends.length > 0) ||
          decl.typeParameters
        ) {
          return { opaque: true, windowProps: [] };
        }
        for (const member of decl.body?.body ?? []) {
          if (
            (member.type !== 'TSPropertySignature' && member.type !== 'TSMethodSignature') ||
            member.computed
          ) {
            return { opaque: true, windowProps: [] };
          }
          const name = member.key?.type === 'Identifier'
            ? member.key.name
            : member.key?.type === 'Literal' && typeof member.key.value === 'string'
              ? member.key.value
              : null;
          if (!name) return { opaque: true, windowProps: [] };
          windowProps.push(name);
        }
      }
      continue;
    }
    // `declare module '...'` or ambient namespace augmentation.
    if (stmt.declare || stmt.id?.type === 'Literal') {
      return { opaque: true, windowProps: [] };
    }
  }
  return { opaque: false, windowProps };
}

function collectRootSourceFiles(dir, out = []) {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    if (entry.name.startsWith('.') || entry.name === 'node_modules' || entry.name === 'dist') continue;
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) collectRootSourceFiles(full, out);
    else if (PARSEABLE_SOURCE_RE.test(entry.name)) out.push(full);
  }
  return out;
}

async function inspectSuite(tsconfig) {
  const suiteDir = path.dirname(tsconfig);
  const shown = await runTsc(['-p', tsconfig, '--showConfig']);
  if (shown.code !== 0) return { tsconfig, suiteDir, mergeable: false };

  let config;
  try { config = JSON.parse(shown.stdout); } catch { return { tsconfig, suiteDir, mergeable: false }; }
  const compilerOptions = config.compilerOptions ?? {};
  const files = config.files;

  if (
    !Array.isArray(files) ||
    files.length === 0 ||
    (Array.isArray(config.references) && config.references.length > 0) ||
    compilerOptions.composite ||
    compilerOptions.incremental ||
    fs.existsSync(path.join(suiteDir, 'node_modules'))
  ) {
    return { tsconfig, suiteDir, mergeable: false };
  }

  const origin = resolvePathsOrigin(tsconfig, compilerOptions);
  if (!origin.ok) return { tsconfig, suiteDir, mergeable: false };

  const canonicalOptions = canonicalizeCompilerOptions(compilerOptions, suiteDir, origin.pathsBaseDir);
  if (!canonicalOptions) return { tsconfig, suiteDir, mergeable: false };

  const resolvedFiles = files.map((file) => path.resolve(suiteDir, file));
  const dtsFiles = resolvedFiles.filter((file) => DECLARATION_FILE_RE.test(file)).sort();
  const dtsSet = new Set(dtsFiles);
  const filesToInspect = new Set(resolvedFiles.filter((file) => !dtsSet.has(file)));
  // Also inspect any non-root files inside `suiteDir` that could be transitively
  // imported by this suite without appearing in `config.files`.
  for (const localFile of collectRootSourceFiles(suiteDir)) {
    if (dtsSet.has(localFile)) continue;
    if (DECLARATION_FILE_RE.test(localFile)) return { tsconfig, suiteDir, mergeable: false };
    filesToInspect.add(localFile);
  }

  const windowProps = new Set();
  for (const file of filesToInspect) {
    const analysis = analyzeSourceAmbient(file, compilerOptions);
    if (analysis.opaque) return { tsconfig, suiteDir, mergeable: false };
    for (const prop of analysis.windowProps) windowProps.add(prop);
  }

  const groupKey = JSON.stringify({
    compilerOptions: canonicalOptions,
    dtsFiles,
    pathsBaseDir: origin.pathsBaseDir,
  });

  return {
    tsconfig,
    suiteDir,
    mergeable: true,
    groupKey,
    resolvedFiles,
    windowProps,
  };
}

function planGroups(inspected) {
  const buckets = new Map();
  const groups = [];

  for (const item of inspected) {
    if (!item.mergeable) {
      groups.push([item]);
      continue;
    }
    if (!buckets.has(item.groupKey)) buckets.set(item.groupKey, []);
    buckets.get(item.groupKey).push(item);
  }

  // Lazy-read source texts under `root` only if at least one candidate bucket
  // has multiple suites and at least one of those suites augments `Window`.
  let rootFileContents = null;
  const getRootFileContents = () => {
    if (rootFileContents) return rootFileContents;
    rootFileContents = new Map();
    for (const file of collectRootSourceFiles(root)) {
      try { rootFileContents.set(file, fs.readFileSync(file, 'utf8')); } catch { /* ignore unreadable */ }
    }
    return rootFileContents;
  };
  const extraFileContents = new Map();
  const readTextCached = (file) => {
    const rootMap = getRootFileContents();
    if (rootMap.has(file)) return rootMap.get(file);
    if (!extraFileContents.has(file)) {
      try { extraFileContents.set(file, fs.readFileSync(file, 'utf8')); } catch { extraFileContents.set(file, ''); }
    }
    return extraFileContents.get(file);
  };

  for (const bucket of buckets.values()) {
    if (bucket.length === 1) {
      groups.push(bucket);
      continue;
    }

    const merged = [];
    for (const candidate of bucket) {
      if (candidate.windowProps.size === 0) {
        merged.push(candidate);
        continue;
      }

      // A suite's `declare global { interface Window { prop } }` is safe to
      // merge only when no file outside this suite's directory (under `root` or
      // in any other candidate suite's root files) references `prop`.
      const suitePrefix = `${candidate.suiteDir}${path.sep}`;
      const props = [...candidate.windowProps];
      const pattern = new RegExp(`(?<![\\w$])(?:${props.map(escapeRegExp).join('|')})(?![\\w$])`, 'u');
      let leaked = false;

      for (const [file, content] of getRootFileContents()) {
        if (file.startsWith(suitePrefix)) continue;
        if (pattern.test(content)) {
          leaked = true;
          break;
        }
      }
      if (!leaked) {
        for (const other of bucket) {
          if (other === candidate) continue;
          for (const file of other.resolvedFiles) {
            if (file.startsWith(suitePrefix)) continue;
            if (pattern.test(readTextCached(file))) {
              leaked = true;
              break;
            }
          }
          if (leaked) break;
        }
      }

      if (leaked) groups.push([candidate]);
      else merged.push(candidate);
    }

    if (merged.length > 0) groups.push(merged);
  }

  // Schedule larger groups first so the main shared check starts immediately.
  groups.sort((a, b) => {
    const filesA = a.reduce((sum, item) => sum + (item.resolvedFiles?.length ?? 1), 0);
    const filesB = b.reduce((sum, item) => sum + (item.resolvedFiles?.length ?? 1), 0);
    return filesB - filesA || a[0].tsconfig.localeCompare(b[0].tsconfig);
  });
  return groups;
}

async function checkSingle(tsconfig, threads) {
  const result = await runTsc(['-p', tsconfig, '--noEmit'], { threads });
  const seconds = result.seconds.toFixed(1);
  if (result.code === 0) {
    console.log(`ok    ${label(tsconfig)} (${seconds} s)`);
    return true;
  }
  console.error(`FAIL  ${label(tsconfig)} (${seconds} s)\n${result.stdout}${result.stderr}`);
  return false;
}

async function checkGroup(group, groupIndex, threads) {
  if (group.length === 1) {
    return [await checkSingle(group[0].tsconfig, threads)];
  }

  const representative = group[0];
  const allFiles = [...new Set(group.flatMap((item) => item.resolvedFiles))];
  const relExtends = `./${path.relative(root, representative.tsconfig).split(path.sep).join('/')}`;
  const tempConfig = path.join(root, `.typecheck-e2e-${process.pid}-${groupIndex}.tsconfig.json`);

  let result;
  try {
    fs.writeFileSync(tempConfig, JSON.stringify({
      extends: relExtends,
      files: allFiles,
      include: [],
      exclude: [],
    }));
    activeTempConfigs.add(tempConfig);
    result = await runTsc(['-p', tempConfig, '--noEmit'], { threads });
  } catch {
    // If writing the temp config fails (e.g. read-only directory), fall back to individual runs.
    result = { code: 1 };
  } finally {
    activeTempConfigs.delete(tempConfig);
    try { fs.rmSync(tempConfig, { force: true }); } catch { /* ignore */ }
  }

  if (result.code === 0) {
    const seconds = result.seconds.toFixed(1);
    for (const item of group) {
      console.log(`ok    ${label(item.tsconfig)} (${seconds} s, shared x${group.length})`);
    }
    return group.map(() => true);
  }

  // Re-check every suite in a failing group individually for exact per-suite
  // diagnostics and zero cross-suite false positives.
  return runPool(group, CHECK_CONCURRENCY, (item) => checkSingle(item.tsconfig, threads));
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

const inspected = await runPool(suites, CONFIG_CONCURRENCY, inspectSuite);
const groups = planGroups(inspected);
const activeWorkers = Math.min(CHECK_CONCURRENCY, groups.length);
const threadsPerWorker = activeWorkers > 1
  ? Math.max(1, Math.floor(os.availableParallelism() / activeWorkers))
  : undefined;

const groupResults = await runPool(groups, CHECK_CONCURRENCY, (group, index) =>
  checkGroup(group, index, threadsPerWorker),
);
const results = groupResults.flat();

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
  console.log(`${suites.length} e2e suites type-check (${groups.length} tsc runs)`);
}
