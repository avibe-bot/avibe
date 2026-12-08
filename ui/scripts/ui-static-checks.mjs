// Runs all read-only UI static checks concurrently within a bounded CPU budget.
//
//   node scripts/ui-static-checks.mjs
//
// Every check invoked here is strictly read-only (`--noEmit`, no writes to
// `ui/dist/` or tracked source files; `lint` and `typecheck:e2e` write only
// into private temp directories that they clean up on exit/signal):
//   - validate:theme
//   - lint
//   - typecheck:tests
//   - typecheck:design
//   - typecheck:e2e
//   - test:dev-event-proxy
//
// Running them through one weight-bounded scheduler utilizes available vCPUs
// without oversubscribing native TypeScript 7 (`tsc`) and Oxlint worker pools:
// - `lint` (`oxlintAdapter.mjs`) spawns up to 4 workers (weight 4).
// - `typecheck:e2e` runs 2 multi-threaded `tsc` workers (weight 4).
// - `typecheck:design` and `typecheck:tests` each reserve 2 threads (weight 2).
// - `validate:theme` and `test:dev-event-proxy` are single-threaded (weight 1).
// On a 4-vCPU CI runner (`budget = 4`), `lint` and `typecheck:e2e` run without
// thrashing each other while `typecheck:design`, `typecheck:tests`,
// `validate:theme`, and `test:dev-event-proxy` overlap cleanly within 4 vCPUs;
// on >=8-core workstations (`budget = 8`), `lint` and `typecheck:e2e` also
// overlap concurrently.
// Output is buffered per check so concurrent runs never interleave, and any
// non-zero exit or terminating signal fails closed with deterministic reporting.
import { spawn } from 'node:child_process';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const UI_ROOT = fileURLToPath(new URL('../', import.meta.url));
const AVAILABLE_CPUS = Math.max(1, os.availableParallelism());

function parsePositiveInt(value) {
  if (!value) return null;
  const parsed = Number.parseInt(String(value), 10);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : null;
}

export const STATIC_CHECKS = Object.freeze([
  Object.freeze({
    name: 'typecheck:e2e',
    script: 'typecheck:e2e',
    weight: 4,
    buildEnv(budget) {
      const workers = budget >= 2 ? 2 : 1;
      return {
        AVIBE_E2E_TYPECHECK_CONCURRENCY: process.env.AVIBE_E2E_TYPECHECK_CONCURRENCY ?? String(workers),
      };
    },
  }),
  Object.freeze({
    name: 'lint',
    script: 'lint',
    weight: 4,
  }),
  Object.freeze({
    name: 'typecheck:design',
    script: 'typecheck:design',
    weight: 2,
    buildEnv(budget) {
      return {
        GOMAXPROCS: process.env.GOMAXPROCS ?? String(Math.max(1, Math.min(2, budget))),
      };
    },
  }),
  Object.freeze({
    name: 'typecheck:tests',
    script: 'typecheck:tests',
    weight: 2,
    buildEnv(budget) {
      return {
        GOMAXPROCS: process.env.GOMAXPROCS ?? String(Math.max(1, Math.min(2, budget))),
      };
    },
  }),
  Object.freeze({
    name: 'validate:theme',
    script: 'validate:theme',
    weight: 1,
  }),
  Object.freeze({
    name: 'test:dev-event-proxy',
    script: 'test:dev-event-proxy',
    weight: 1,
  }),
]);

function killChildTree(child, signal) {
  if (child.pid !== undefined && process.platform !== 'win32') {
    try {
      process.kill(-child.pid, signal);
      return;
    } catch {
      // Fall through to direct child kill when not a process group leader.
    }
  }
  try { child.kill(signal); } catch { /* ignore already exited child */ }
}

function defaultSpawnCheck(check, { cwd = UI_ROOT, budget, activeChildren }) {
  return new Promise((resolve) => {
    const started = performance.now();
    const extraEnv = check.buildEnv ? check.buildEnv(budget) : {};
    const env = { ...process.env, ...extraEnv };
    const npmExecPath = process.env.npm_execpath;
    const useNpmJs = Boolean(npmExecPath && /\.[cm]?js$/i.test(npmExecPath));
    const command = useNpmJs ? process.execPath : (process.platform === 'win32' ? 'npm.cmd' : 'npm');
    const args = useNpmJs ? [npmExecPath, 'run', check.script] : ['run', check.script];

    const child = spawn(command, args, {
      cwd,
      stdio: ['ignore', 'pipe', 'pipe'],
      env,
      detached: process.platform !== 'win32',
      shell: !useNpmJs && process.platform === 'win32',
    });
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
      resolve({
        name: check.name,
        code: 1,
        signal: null,
        stdout,
        stderr: `${stderr}${error.message}\n`,
        seconds: (performance.now() - started) / 1000,
      });
    });
    child.on('close', (code, signal) => {
      activeChildren.delete(child);
      if (settled) return;
      settled = true;
      resolve({
        name: check.name,
        code: signal ? 1 : (code ?? 1),
        signal: signal ?? null,
        stdout,
        stderr,
        seconds: (performance.now() - started) / 1000,
      });
    });
  });
}

/**
 * Execute all static checks concurrently within `budget`, preserving readable
 * non-interleaved output and failing closed on any failure or signal.
 */
export async function runStaticChecks({
  checks = STATIC_CHECKS,
  budget = parsePositiveInt(process.env.AVIBE_UI_STATIC_BUDGET) ?? Math.max(1, Math.min(8, AVAILABLE_CPUS)),
  cwd = UI_ROOT,
  runner = defaultSpawnCheck,
  onPass = null,
  signal = null,
} = {}) {
  const effectiveBudget = Math.max(1, budget);
  const activeChildren = new Set();
  const pending = checks.map((check, index) => ({
    check,
    index,
    weight: Math.min(effectiveBudget, Math.max(1, check.weight ?? 1)),
  }));
  const results = new Array(checks.length);

  let usedWeight = 0;
  let running = 0;
  let aborted = Boolean(signal?.aborted);

  const onAbort = () => {
    aborted = true;
    const killSignal = typeof signal?.reason === 'string' ? signal.reason : 'SIGTERM';
    for (const child of activeChildren) killChildTree(child, killSignal);
  };
  if (signal) {
    if (signal.aborted) onAbort();
    else signal.addEventListener('abort', onAbort, { once: true });
  }

  try {
    await new Promise((resolveDone) => {
      const launchEligible = () => {
        if (aborted) {
          if (running === 0) resolveDone();
          return;
        }
        for (let i = 0; i < pending.length;) {
          const entry = pending[i];
          if (usedWeight + entry.weight > effectiveBudget) {
            i += 1;
            continue;
          }
          pending.splice(i, 1);
          usedWeight += entry.weight;
          running += 1;
          Promise.resolve()
            .then(() => runner(entry.check, { cwd, budget: effectiveBudget, activeChildren }))
            .catch((error) => ({
              name: entry.check.name,
              code: 1,
              signal: null,
              stdout: '',
              stderr: `${error instanceof Error ? error.stack ?? error.message : String(error)}\n`,
              seconds: 0,
            }))
            .then((result) => {
              results[entry.index] = result;
              if (result.code === 0 && !result.signal && onPass) onPass(result);
            })
            .finally(() => {
              usedWeight -= entry.weight;
              running -= 1;
              if ((pending.length === 0 || aborted) && running === 0) {
                resolveDone();
              } else {
                launchEligible();
              }
            });
        }
        if (pending.length === 0 && running === 0) resolveDone();
      };
      launchEligible();
    });
  } finally {
    if (signal) signal.removeEventListener('abort', onAbort);
  }

  return { results: results.filter(Boolean), aborted };
}

function formatBlock(status, result) {
  const header = `=== ${status} ${result.name} (${result.seconds.toFixed(1)} s) ===`;
  const body = `${result.stdout}${result.stderr}`.trim();
  return body ? `${header}\n${body}` : header;
}

async function main() {
  const started = performance.now();
  const controller = new AbortController();
  let terminatedSignal = null;

  const onSignal = (signal) => {
    terminatedSignal = signal;
    controller.abort(signal);
    process.exit(128 + (signal === 'SIGINT' ? 2 : 15));
  };
  process.on('SIGINT', onSignal);
  process.on('SIGTERM', onSignal);

  const { results } = await runStaticChecks({
    signal: controller.signal,
    onPass: (result) => {
      console.log(formatBlock('PASS', result));
    },
  });

  process.off('SIGINT', onSignal);
  process.off('SIGTERM', onSignal);

  if (terminatedSignal) {
    process.exitCode = 128 + (terminatedSignal === 'SIGINT' ? 2 : 15);
    return;
  }

  const failures = results.filter((result) => result.code !== 0 || result.signal);
  const totalSeconds = ((performance.now() - started) / 1000).toFixed(1);
  if (failures.length > 0 || results.length !== STATIC_CHECKS.length) {
    for (const failure of failures) {
      console.error(formatBlock('FAIL', failure));
    }
    const failedNames = failures.map((f) => f.name).join(', ');
    console.error(
      `${failures.length} of ${STATIC_CHECKS.length} UI static checks failed in ${totalSeconds} s` +
        (failedNames ? `: ${failedNames}` : ''),
    );
    process.exitCode = 1;
    return;
  }

  console.log(`All ${STATIC_CHECKS.length} UI static checks passed in ${totalSeconds} s.`);
}

if (process.argv[1] && fileURLToPath(import.meta.url) === path.resolve(process.argv[1])) {
  await main();
}
