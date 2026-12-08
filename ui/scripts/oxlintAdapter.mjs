// Oxlint CLI adapter for the debt gate. Only public, pinned CLI interfaces are
// used: the package intentionally does not expose a general Node lint API.
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createRequire } from 'node:module';
import { spawn } from 'node:child_process';
import { parseSync } from 'oxc-parser';
import {
  CONFIG_FILE, EXPECTED_RULES, OXLINT_VERSION, coverageGaps, intendedFiles,
  inlineConfigViolations, ledgerRuleId, policyDifferences,
} from './lintPolicy.mjs';

const require = createRequire(import.meta.url);
const packageFile = require.resolve('oxlint/package.json');
const cli = path.join(path.dirname(packageFile), 'bin/oxlint');
const flags = ['--disable-nested-config', '--no-ignore'];
const MAX_BUFFER = 64 * 1024 * 1024;
const CONCURRENCY = Math.max(1, Math.min(4, os.availableParallelism()));

function execute(root, args, accepted = [0, 1]) {
  return new Promise((resolve, reject) => {
    const child = spawn(process.execPath, [cli, ...flags, ...args], {
      cwd: root,
      stdio: ['ignore', 'pipe', 'pipe'],
      // Never accept an inherited color setting in machine-readable output.
      env: { ...process.env, NO_COLOR: '1', FORCE_COLOR: '0' },
    });
    const stdoutChunks = [];
    const stderrChunks = [];
    let stdoutBytes = 0;
    let stderrBytes = 0;
    let settled = false;
    const fail = (error) => {
      if (settled) return;
      settled = true;
      reject(error);
    };
    const onChunk = (chunks, chunk, isStdout) => {
      if (settled) return;
      if (isStdout) stdoutBytes += chunk.length;
      else stderrBytes += chunk.length;
      if ((isStdout ? stdoutBytes : stderrBytes) > MAX_BUFFER) {
        child.kill();
        fail(new Error(`Oxlint output exceeded ${MAX_BUFFER} bytes`));
        return;
      }
      chunks.push(chunk);
    };
    child.stdout.on('data', (chunk) => onChunk(stdoutChunks, chunk, true));
    child.stderr.on('data', (chunk) => onChunk(stderrChunks, chunk, false));
    child.on('error', fail);
    child.on('close', (status, signal) => {
      if (settled) return;
      settled = true;
      const stdout = Buffer.concat(stdoutChunks).toString('utf8');
      const stderr = Buffer.concat(stderrChunks).toString('utf8');
      if (signal || !accepted.includes(status)) {
        reject(new Error(`Oxlint failed (${signal ?? status}): ${stderr || stdout}`));
        return;
      }
      resolve({ status, signal, stdout, stderr });
    });
  });
}

async function mapConcurrent(items, concurrency, worker, order = null) {
  if (!items.length) return [];
  const queue = order ? [...order] : items.map((_, index) => index);
  const results = new Array(items.length);
  let failed = false;
  await Promise.all(
    Array.from({ length: Math.min(concurrency, items.length) }, async () => {
      while (queue.length && !failed) {
        const index = queue.shift();
        try {
          results[index] = await worker(items[index], index);
        } catch (error) {
          failed = true;
          throw error;
        }
      }
    }),
  );
  return results;
}

function diagnostic(raw, root) {
  const match = /^([^()]+)\(([^()]+)\)$/u.exec(raw.code ?? '');
  const candidate = match ? ledgerRuleId(`${match[1]}/${match[2]}`) : null;
  // Parser/plugin/infrastructure errors are never debt, even when the engine
  // attaches a namespaced diagnostic code to them.
  const id = candidate && Object.hasOwn(EXPECTED_RULES, candidate) ? candidate : null;
  const label = raw.labels?.[0]?.span ?? {};
  return {
    filePath: path.resolve(root, raw.filename || '.'),
    ruleId: id,
    severity: raw.severity === 'error' ? 2 : 1,
    message: raw.message,
    line: label.line ?? 0,
    column: label.column ?? 0,
    offset: label.offset ?? 0,
    length: label.length ?? 0,
  };
}

// CreateProcess on Windows accepts at most 32767 UTF-16 code units. Bound
// commands on every platform so this path is exercised in Linux/macOS CI too.
// Twice each argument's length plus quotes is a conservative escaping bound.
const quotedLength = (argument) => argument.length * 2 + 3;
function* fileBatches(files, args) {
  const fixed = [process.execPath, cli, ...flags, ...args].reduce((sum, argument) => sum + quotedLength(argument), 0);
  const limit = 28000;
  let batch = [];
  let length = fixed;
  for (const file of files) {
    const size = quotedLength(file);
    if (fixed + size > limit) throw new Error(`Lint path exceeds the command-line budget: ${file}`);
    if (length + size > limit) {
      yield batch;
      batch = [];
      length = fixed;
    }
    batch.push(file);
    length += size;
  }
  if (batch.length) yield batch;
}

function buildLintTasks(root, files, configFile, { threadsPerWorker, fileSizes, shadow = false }) {
  const baseArgs = ['--config', configFile, '--format', 'json'];
  const args = threadsPerWorker ? [...baseArgs, '--threads', String(threadsPerWorker)] : baseArgs;
  return [...fileBatches(files, args)].map((batch) => ({
    root,
    args,
    batch,
    shadow,
    weight: fileSizes ? batch.reduce((sum, file) => sum + (fileSizes.get(file) ?? 0), 0) : 0,
  }));
}

async function runLintBatch({ root, args, batch }) {
  const result = await execute(root, [...args, ...batch]);
  let output;
  try { output = JSON.parse(result.stdout); }
  catch { throw new Error(`Oxlint did not return complete JSON: ${result.stderr || result.stdout}`); }
  if (!Array.isArray(output.diagnostics) || output.number_of_files !== batch.length) {
    throw new Error(`Oxlint measured ${output.number_of_files} files; expected ${batch.length}`);
  }
  const found = output.diagnostics.map((item) => diagnostic(item, root));
  if (result.status !== 0 && !found.some((item) => item.severity === 2)) {
    throw new Error(`Oxlint failed without an error diagnostic: ${result.stderr}`);
  }
  return found;
}

function suppressionFree(code, comments) {
  let next = code;
  for (const comment of [...comments].reverse()) {
    if (!/^\s*(?:eslint|oxlint)-(?:disable(?:-next-line|-line)?|enable)(?:\s|$)/u.test(comment.value)) continue;
    // Change only the directive keyword, keeping every byte/line offset. This
    // never touches a string, regex, template, or an actual application token.
    const original = next.slice(comment.start, comment.end);
    const replacement = original.replace(/\b(eslint|oxlint)(?=-(?:disable|enable))/u, (word) => `${word.slice(0, -1)}_`);
    next = next.slice(0, comment.start) + replacement + next.slice(comment.end);
  }
  return next;
}

const messageKey = (item) => JSON.stringify([item.ruleId, item.severity, item.offset, item.length]);
function suppressedMessages(normal, unsuppressed) {
  const remaining = new Map();
  for (const item of normal.filter((item) => item.ruleId)) {
    const key = messageKey(item);
    remaining.set(key, (remaining.get(key) ?? 0) + 1);
  }
  const suppressed = [];
  for (const item of unsuppressed.filter((item) => item.ruleId)) {
    const key = messageKey(item);
    const count = remaining.get(key) ?? 0;
    if (count) remaining.set(key, count - 1);
    else suppressed.push(item);
  }
  if ([...remaining.values()].some(Boolean)) {
    throw new Error('Removing disable directives changed an existing diagnostic; suppression measurement is not trustworthy');
  }
  return suppressed;
}

function absolutePlugins(config, root) {
  const resolve = createRequire(path.join(root, CONFIG_FILE));
  return {
    ...config,
    jsPlugins: config.jsPlugins.map((entry) => {
      const specifier = typeof entry === 'string' ? entry : entry.specifier;
      const absolute = specifier.startsWith('.') ? path.resolve(root, specifier) : resolve.resolve(specifier);
      return typeof entry === 'string' ? { name: specifier.replace(/^eslint-plugin-/u, ''), specifier: absolute }
        : { ...entry, specifier: absolute };
    }),
  };
}

/** Measure the real engine, its complete policy, and both visible/hidden debt. */
export async function measureLint(root) {
  const configFile = path.join(root, CONFIG_FILE);
  const config = JSON.parse(fs.readFileSync(configFile, 'utf8'));
  const intended = intendedFiles(root);
  const differences = policyDifferences(config);
  const version = JSON.parse(fs.readFileSync(packageFile, 'utf8')).version;
  if (version !== OXLINT_VERSION) differences.push(`oxlint version: expected ${OXLINT_VERSION}, resolved ${version}`);
  // A second suppression ledger is not part of this gate's contract.
  if (fs.existsSync(path.join(root, 'oxlint-suppressions.json'))) differences.push('an untracked Oxlint suppression ledger exists');
  const measurement = {
    intended, fatals: [], coverage: coverageGaps({ intended, lintedFiles: [] }),
    policyGroups: differences.length ? [{ files: intended, differences }] : [],
    inlineViolations: [],
  };
  if (differences.length || !intended.length) return { results: [], measurement };

  // Explicit file input plus --no-ignore prevents .gitignore/.eslintignore from
  // narrowing the domain. Verify the engine's own discovery, then its actual
  // parsed-file count; an unreadable/skipped file cannot masquerade as clean.
  const discoveryArgs = ['--config', configFile, '--debug', 'files'];
  const discoveryBatches = [...fileBatches(intended, discoveryArgs)];
  const discoveryOutputs = await mapConcurrent(discoveryBatches, CONCURRENCY, async (batch) => {
    const result = await execute(root, [...discoveryArgs, ...batch], [0]);
    return result.stdout.trim().split(/\r?\n/u).filter(Boolean);
  });
  const linted = discoveryOutputs.flat()
    .map((file) => path.relative(root, path.resolve(root, file)).split(path.sep).join('/'));
  measurement.coverage = coverageGaps({ intended, lintedFiles: linted });
  if (measurement.coverage.missing.length || measurement.coverage.unwalked.length) return { results: [], measurement };

  const shadows = new Map();
  const fileSizes = new Map();
  const intendedSet = new Set(intended);
  // The old gate also parsed JS/MJS/CJS without applying the TS rules. Keep
  // fatal syntax detection there, without widening the rule-bearing domain.
  const parsedFiles = intendedFiles(root, { extensions: ['.ts', '.tsx', '.js', '.mjs', '.cjs'] });
  for (const file of parsedFiles) {
    const code = fs.readFileSync(path.join(root, file), 'utf8');
    const parsed = parseSync(file, code);
    for (const error of parsed.errors) {
      const offset = error.labels?.[0]?.start;
      const line = typeof offset === 'number' ? code.slice(0, offset).split(/\r\n|[\n\r\u2028\u2029]/u).length : 0;
      measurement.fatals.push({ filePath: file, line, message: error.message });
    }
    if (!intendedSet.has(file)) continue;
    fileSizes.set(file, code.length);
    for (const violation of inlineConfigViolations(parsed.comments, code)) measurement.inlineViolations.push({ file, ...violation });
    const next = suppressionFree(code, parsed.comments);
    if (next !== code) shadows.set(file, next);
  }
  if (measurement.fatals.length || measurement.inlineViolations.length) return { results: [], measurement };

  // Run the main lint batches and suppression-audit shadow batches in the same
  // bounded worker pool so shadow files fill idle worker slots instead of
  // adding a serial tail pass. Shadow errors are held until main fatals are
  // checked so a main-run plugin/fatal failure is never masked.
  const shadowFiles = [...shadows.keys()];
  const probeMainCount = [...fileBatches(intended, ['--config', configFile, '--format', 'json'])].length;
  const totalEstimatedBatches = probeMainCount + (shadowFiles.length ? 1 : 0);
  const activeWorkers = Math.min(CONCURRENCY, totalEstimatedBatches);
  const threadsPerWorker = activeWorkers > 1
    ? Math.max(1, Math.floor(os.availableParallelism() / activeWorkers))
    : undefined;

  let shadowRoot = null;
  let tasks;
  let mainTaskCount;
  let taskOutputs;
  try {
    const mainTasks = buildLintTasks(root, intended, configFile, { threadsPerWorker, fileSizes, shadow: false });
    mainTaskCount = mainTasks.length;
    let shadowTasks = [];
    if (shadowFiles.length) {
      shadowRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'avibe-lint-suppressions-'));
      for (const [file, code] of shadows) {
        const dest = path.join(shadowRoot, file);
        fs.mkdirSync(path.dirname(dest), { recursive: true });
        fs.writeFileSync(dest, code);
      }
      const shadowConfig = path.join(shadowRoot, CONFIG_FILE);
      fs.writeFileSync(shadowConfig, JSON.stringify(absolutePlugins(config, root)));
      shadowTasks = buildLintTasks(shadowRoot, shadowFiles, shadowConfig, { threadsPerWorker, fileSizes, shadow: true });
    }

    tasks = [...mainTasks, ...shadowTasks];
    // Schedule heavier batches first (LPT) so large component batches start
    // immediately while outputs are still reassembled in deterministic order.
    const order = tasks.length > 1
      ? tasks.map((_, index) => index).sort((a, b) => tasks[b].weight - tasks[a].weight || a - b)
      : null;

    taskOutputs = await mapConcurrent(tasks, CONCURRENCY, async (task) => {
      if (!task.shadow) return { messages: await runLintBatch(task), error: null };
      try {
        return { messages: await runLintBatch(task), error: null };
      } catch (error) {
        return { messages: [], error };
      }
    }, order);
  } finally {
    if (shadowRoot) fs.rmSync(shadowRoot, { recursive: true, force: true });
  }

  const messages = taskOutputs.slice(0, mainTaskCount).flatMap((entry) => entry.messages);
  const byFile = new Map(intended.map((file) => [file, { filePath: path.join(root, file), messages: [], suppressedMessages: [] }]));
  for (const item of messages) {
    const relative = path.relative(root, item.filePath).split(path.sep).join('/');
    const entry = byFile.get(relative);
    if (!entry) throw new Error(`Oxlint reported a diagnostic outside the measured domain: ${relative}`);
    entry.messages.push(item);
    if (!item.ruleId && item.severity === 2) measurement.fatals.push({ ...item, filePath: relative });
  }

  if (shadowFiles.length && !measurement.fatals.length) {
    const shadowOutputs = taskOutputs.slice(mainTaskCount);
    const shadowError = shadowOutputs.find((entry) => entry.error)?.error;
    if (shadowError) throw shadowError;
    const raw = shadowOutputs.flatMap((entry) => entry.messages);
    for (const item of raw) {
      if (!item.ruleId && item.severity === 2) throw new Error(`Suppression audit failed: ${item.message}`);
    }
    for (const file of shadowFiles) {
      const entry = byFile.get(file);
      const unsuppressed = raw.filter((item) => path.relative(shadowRoot, item.filePath).split(path.sep).join('/') === file)
        .map((item) => ({ ...item, filePath: entry.filePath }));
      entry.suppressedMessages = suppressedMessages(entry.messages, unsuppressed);
    }
  }
  return { results: [...byFile.values()], measurement };
}
