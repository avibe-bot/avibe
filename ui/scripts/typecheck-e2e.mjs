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
// Most suites share the same resolved compilerOptions and transitive ambient
// type graph, and each would otherwise re-check the full ui/src/ dependency
// graph independently. Before grouping any suites into a shared `tsc` run, we
// resolve each suite's full program file list (`tsc --listFilesOnly`) and
// require:
//   1. Identical canonicalized `compilerOptions` and `paths` origin.
//   2. Identical transitive set of files carrying any opaque ambient/global/
//      module declaration (`.d.ts` scripts, `declare module`, `export as
//      namespace`, non-interface `declare global`, etc., across both repo and
//      `node_modules`).
//   3. For any file present in suite A's transitive graph but not suite B's
//      whose only ambient contribution is static property/method signatures on
//      a global interface (`declare global { interface Window|Document { ... } }`),
//      none of those declared property names appears anywhere in suite B's
//      transitive program files.
// If a shared check fails for any reason, every suite in that group is
// re-checked individually so failure attribution and diagnostics remain 100%
// identical to running `tsc -p` per suite.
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
// 4-vCPU CI runners while overlapping smaller groups with the main groups.
const CHECK_CONCURRENCY = Math.max(1, Math.min(2, os.availableParallelism()));

const SINGLE_PATH_OPTIONS = [
  'baseUrl', 'declarationDir', 'mapRoot', 'outDir', 'outFile',
  'rootDir', 'sourceRoot', 'tsBuildInfoFile',
];
const ARRAY_PATH_OPTIONS = ['rootDirs', 'typeRoots'];
const PARSEABLE_SOURCE_RE = /\.[cm]?[jt]sx?$/i;
const DECLARATION_FILE_RE = /\.d\.[cm]?ts$/i;
const TRIPLE_SLASH_REF_RE = /^\/\s*<reference\b/u;
const TRIPLE_SLASH_NO_DEFAULT_LIB_RE = /^\/\s*<reference\b[^>]*\bno-default-lib\b/u;
const IDENTIFIER_KEY_RE = /^[A-Za-z_$][\w$]*$/u;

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

// Shared per-process caches across all inspected suites (each unique file in
// the transitive program graph is read and parsed at most once).
const fileTextCache = new Map();
function readFileCached(filePath) {
  if (!fileTextCache.has(filePath)) {
    try {
      fileTextCache.set(filePath, fs.readFileSync(filePath, 'utf8'));
    } catch {
      fileTextCache.set(filePath, null);
    }
  }
  return fileTextCache.get(filePath);
}

const ambientCache = new Map();
// Classify a single file in a suite's resolved program graph:
// - `opaque`: contributes any ambient/global/module type that cannot be proven
//   invisible by identifier disjointness (non-module `.d.ts`, `declare module`,
//   `export as namespace`, non-interface `declare global`, script without
//   module syntax, syntax error, or unreadable file).
// - `globalProps`: static property/method names declared inside pure
//   `declare global { interface Window|Document { ... } }` blocks.
function analyzeFileAmbient(filePath, moduleDetectionForce, hasDomLib) {
  const cacheKey = `${moduleDetectionForce ? 1 : 0}:${hasDomLib ? 1 : 0}:${filePath}`;
  if (ambientCache.has(cacheKey)) return ambientCache.get(cacheKey);

  if (!PARSEABLE_SOURCE_RE.test(filePath)) {
    const result = { opaque: false, globalProps: [] };
    ambientCache.set(cacheKey, result);
    return result;
  }

  const code = readFileCached(filePath);
  if (code === null) {
    const result = { opaque: true, globalProps: [] };
    ambientCache.set(cacheKey, result);
    return result;
  }

  const isDts = DECLARATION_FILE_RE.test(filePath);
  // Fast path: when moduleDetection=force, a non-.d.ts file with no `declare`,
  // `namespace`, or triple-slash directive cannot contribute any ambient
  // declaration to the global/module namespace.
  if (
    !isDts &&
    moduleDetectionForce &&
    !code.includes('declare') &&
    !code.includes('<reference') &&
    !code.includes('namespace')
  ) {
    const result = { opaque: false, globalProps: [] };
    ambientCache.set(cacheKey, result);
    return result;
  }

  const parsed = parseSync(filePath, code);
  if (parsed.errors.length > 0) {
    const result = { opaque: true, globalProps: [] };
    ambientCache.set(cacheKey, result);
    return result;
  }

  // Non-module `.d.ts` files (and non-module scripts when moduleDetection is
  // not `force`) declare top-level bindings in the shared global scope.
  if ((isDts || !moduleDetectionForce) && !parsed.module.hasModuleSyntax) {
    const result = { opaque: true, globalProps: [] };
    ambientCache.set(cacheKey, result);
    return result;
  }

  // Triple-slash references in non-.d.ts sources (or `no-default-lib` in any
  // file) can alter global lib/type visibility beyond explicit imports.
  for (const comment of parsed.comments) {
    if (comment.type !== 'Line') continue;
    if ((!isDts && TRIPLE_SLASH_REF_RE.test(comment.value)) || TRIPLE_SLASH_NO_DEFAULT_LIB_RE.test(comment.value)) {
      const result = { opaque: true, globalProps: [] };
      ambientCache.set(cacheKey, result);
      return result;
    }
  }

  const globalProps = [];
  let opaque = false;
  for (const stmt of parsed.program.body) {
    if (stmt.type === 'TSNamespaceExportDeclaration') {
      opaque = true;
      break;
    }
    if (stmt.type !== 'TSModuleDeclaration') continue;
    if (stmt.kind === 'global') {
      // Only allow Window/Document property augmentations into disjointness
      // checking when `lib.dom.d.ts` already defines those interfaces globally.
      const members = hasDomLib ? stmt.body?.body : null;
      if (!Array.isArray(members)) {
        opaque = true;
        break;
      }
      for (const decl of members) {
        if (
          decl.type !== 'TSInterfaceDeclaration' ||
          (decl.id?.name !== 'Window' && decl.id?.name !== 'Document') ||
          (decl.extends && decl.extends.length > 0) ||
          decl.typeParameters
        ) {
          opaque = true;
          break;
        }
        for (const member of decl.body?.body ?? []) {
          if (
            (member.type !== 'TSPropertySignature' && member.type !== 'TSMethodSignature') ||
            member.computed
          ) {
            opaque = true;
            break;
          }
          const name = member.key?.type === 'Identifier'
            ? member.key.name
            : member.key?.type === 'Literal' && typeof member.key.value === 'string'
              ? member.key.value
              : null;
          if (!name || !IDENTIFIER_KEY_RE.test(name)) {
            opaque = true;
            break;
          }
          globalProps.push(name);
        }
        if (opaque) break;
      }
      if (opaque) break;
      continue;
    }
    // `declare module '...'` or ambient namespace augmentation.
    if (stmt.declare || stmt.id?.type === 'Literal') {
      opaque = true;
      break;
    }
  }

  const result = opaque ? { opaque: true, globalProps: [] } : { opaque: false, globalProps };
  ambientCache.set(cacheKey, result);
  return result;
}

async function inspectSuite(tsconfig) {
  const suiteDir = path.dirname(tsconfig);
  const [shown, listed] = await Promise.all([
    runTsc(['-p', tsconfig, '--showConfig']),
    runTsc(['-p', tsconfig, '--noEmit', '--listFilesOnly']),
  ]);
  if (shown.code !== 0 || listed.code !== 0) return { tsconfig, suiteDir, mergeable: false };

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
    compilerOptions.noResolve ||
    fs.existsSync(path.join(suiteDir, 'node_modules'))
  ) {
    return { tsconfig, suiteDir, mergeable: false };
  }

  const origin = resolvePathsOrigin(tsconfig, compilerOptions);
  if (!origin.ok) return { tsconfig, suiteDir, mergeable: false };

  const canonicalOptions = canonicalizeCompilerOptions(compilerOptions, suiteDir, origin.pathsBaseDir);
  if (!canonicalOptions) return { tsconfig, suiteDir, mergeable: false };

  const resolvedFiles = files.map((file) => path.resolve(suiteDir, file));
  const programFiles = listed.stdout.trim().split(/\r?\n/u).filter(Boolean).map((file) => path.resolve(file));
  if (programFiles.length === 0) return { tsconfig, suiteDir, mergeable: false };
  const programFileSet = new Set(programFiles);

  const moduleDetectionForce = compilerOptions.moduleDetection === 'force';
  const hasDomLib = programFiles.some((file) => path.basename(file).toLowerCase() === 'lib.dom.d.ts');
  const opaqueAmbientFiles = [];
  // Map of filePath -> array of global interface property names declared by that file.
  const globalPropFiles = new Map();

  for (const file of programFiles) {
    const analysis = analyzeFileAmbient(file, moduleDetectionForce, hasDomLib);
    if (analysis.opaque) {
      opaqueAmbientFiles.push(file);
    } else if (analysis.globalProps.length > 0) {
      globalPropFiles.set(file, analysis.globalProps);
    }
  }
  opaqueAmbientFiles.sort();

  const groupKey = JSON.stringify({
    compilerOptions: canonicalOptions,
    pathsBaseDir: origin.pathsBaseDir,
    opaqueAmbientFiles,
  });

  return {
    tsconfig,
    suiteDir,
    mergeable: true,
    groupKey,
    resolvedFiles,
    programFiles,
    programFileSet,
    globalPropFiles,
  };
}

const decodedValuesCache = new Map();
// Collect decoded identifier names, string literals, and cooked template quasis
// from a source file containing backslashes so Unicode/hex/line-continuation
// escapes (e.g. `window['only\u0046romAlpha']`) cannot evade leak detection.
function readDecodedValuesCached(filePath, content) {
  if (decodedValuesCache.has(filePath)) return decodedValuesCache.get(filePath);
  if (!PARSEABLE_SOURCE_RE.test(filePath)) {
    decodedValuesCache.set(filePath, []);
    return [];
  }
  const parsed = parseSync(filePath, content);
  if (parsed.errors.length > 0) {
    decodedValuesCache.set(filePath, null);
    return null;
  }
  const values = [];
  const stack = [parsed.program];
  while (stack.length > 0) {
    const node = stack.pop();
    if (!node || typeof node !== 'object') continue;
    if (Array.isArray(node)) {
      for (const item of node) stack.push(item);
      continue;
    }
    if (node.type === 'Identifier' && typeof node.name === 'string') {
      values.push(node.name);
    } else if (node.type === 'Literal' && typeof node.value === 'string') {
      values.push(node.value);
    } else if (node.type === 'TemplateElement' && typeof node.value?.cooked === 'string') {
      values.push(node.value.cooked);
    }
    for (const child of Object.values(node)) {
      if (child && typeof child === 'object') stack.push(child);
    }
  }
  decodedValuesCache.set(filePath, values);
  return values;
}

// Verify whether any file in suite `provider` (absent from suite `consumer`'s
// transitive program graph) declares a global interface property whose name
// appears anywhere in `consumer`'s transitive program files (including escaped
// identifiers, string literals, or template literals).
function hasAmbientLeak(provider, consumer) {
  const extraProps = new Set();
  for (const [file, props] of provider.globalPropFiles) {
    if (consumer.programFileSet.has(file)) continue;
    for (const prop of props) extraProps.add(prop);
  }
  if (extraProps.size === 0) return false;

  const pattern = new RegExp(`(?<![\\w$])(?:${[...extraProps].map(escapeRegExp).join('|')})(?![\\w$])`, 'u');
  for (const file of consumer.programFiles) {
    const content = readFileCached(file);
    if (content === null || pattern.test(content)) return true;
    if (content.includes('\\')) {
      const decoded = readDecodedValuesCached(file, content);
      if (decoded === null) return true;
      for (const value of decoded) {
        if (pattern.test(value)) return true;
      }
    }
  }
  return false;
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

  for (const bucket of buckets.values()) {
    if (bucket.length === 1) {
      groups.push(bucket);
      continue;
    }

    // Greedily pack suites into mutually non-leaking groups: two suites share
    // a group only when neither leaks any transitive global interface property
    // into any file of the other's resolved program graph.
    const packed = [];
    for (const candidate of bucket) {
      let placed = false;
      for (const group of packed) {
        if (group.every((member) => !hasAmbientLeak(candidate, member) && !hasAmbientLeak(member, candidate))) {
          group.push(candidate);
          placed = true;
          break;
        }
      }
      if (!placed) packed.push([candidate]);
    }
    groups.push(...packed);
  }

  // Schedule heavier groups (larger transitive program graphs) first so long
  // checks start immediately and tiny suites fill tail slots.
  groups.sort((a, b) => {
    const weightA = Math.max(...a.map((item) => item.programFiles?.length ?? 1)) + a.length;
    const weightB = Math.max(...b.map((item) => item.programFiles?.length ?? 1)) + b.length;
    return weightB - weightA || a[0].tsconfig.localeCompare(b[0].tsconfig);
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
