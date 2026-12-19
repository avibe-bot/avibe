import { spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import {
  cpSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  rmSync,
  symlinkSync,
} from 'node:fs';
import { basename, join, relative, resolve, sep } from 'node:path';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

const REPO_ROOT = resolve(fileURLToPath(new URL('../..', import.meta.url)));
const UI_ROOT = join(REPO_ROOT, 'ui');
const MOBILE_BUNDLE = join('ios', 'Avibe', 'Resources', 'MobileApp');
const TEST_FILE_RE = /(?:^|\/)[^/]+\.test\.[^/]+$/u;
const NPM = process.platform === 'win32' ? 'npm.cmd' : 'npm';

// Keep the external inputs within lint.yml's sparse UI checkout.
const BUILD_INPUTS = ['Dockerfile', 'vibe/message_types.json', 'vibe/data', 'assets/mascot/cloud-tuanzi-v2.png'];
const SKIP_DIRS = new Set(['node_modules', 'dist', '.vite', '_tmp']);

function copyCheckout(destination) {
  const ui = join(destination, 'ui');
  cpSync(UI_ROOT, ui, {
    recursive: true,
    filter(source) {
      const path = relative(UI_ROOT, source);
      return path !== join('e2e', '.artifacts') && !SKIP_DIRS.has(basename(source));
    },
  });
  for (const path of BUILD_INPUTS) {
    cpSync(join(REPO_ROOT, path), join(destination, path), { recursive: true });
  }
  mkdirSync(join(destination, 'ios', 'Avibe', 'Resources'), { recursive: true });
  // Oxide needs a repository boundary to honor ui/.gitignore and not scan node_modules.
  mkdirSync(join(destination, '.git'));
  const nodeModules = join(UI_ROOT, 'node_modules');
  if (!existsSync(join(nodeModules, 'vite', 'package.json'))) {
    throw new Error(`Expected installed UI dependencies at ${nodeModules}`);
  }
  // Share installed packages, not tsc build info or Vite's writable caches.
  const modules = join(ui, 'node_modules');
  mkdirSync(modules);
  for (const entry of readdirSync(nodeModules, { withFileTypes: true })) {
    if (['.tmp', '.vite', '.vite-temp', '.vitest-cache'].includes(entry.name)) continue;
    symlinkSync(join(nodeModules, entry.name), join(modules, entry.name), entry.isDirectory() ? 'dir' : 'file');
  }
}

function removeDesignAndTests(checkout) {
  const ui = join(checkout, 'ui');
  let removed = 0;
  const walk = (directory) => {
    for (const entry of readdirSync(directory, { withFileTypes: true })) {
      if (entry.name === 'node_modules') continue;
      const path = join(directory, entry.name);
      const relativePath = relative(ui, path).split(sep).join('/');
      if (entry.isDirectory()) {
        if (relativePath === 'design') {
          rmSync(path, { recursive: true, force: true });
          removed += 1;
        } else {
          walk(path);
        }
      } else if (entry.isFile() && TEST_FILE_RE.test(relativePath)) {
        rmSync(path);
        removed += 1;
      }
    }
  };
  walk(ui);
  return removed;
}

function runMobileBuild(checkout) {
  const result = spawnSync(NPM, ['run', 'build:mobile'], {
    cwd: join(checkout, 'ui'),
    env: { ...process.env, CI: '1', NODE_ENV: 'production' },
    stdio: 'inherit',
  });
  if (result.error) throw result.error;
  if (result.status !== 0) throw new Error(`npm run build:mobile exited with ${result.status}`);
}

function bundleManifest(bundle) {
  const files = {};
  const walk = (directory) => {
    for (const entry of readdirSync(directory, { withFileTypes: true }).sort((a, b) => a.name.localeCompare(b.name))) {
      const path = join(directory, entry.name);
      if (entry.isDirectory()) {
        walk(path);
      } else if (entry.isFile()) {
        const relativePath = relative(bundle, path).split(sep).join('/');
        files[relativePath] = createHash('sha256').update(readFileSync(path)).digest('hex');
      } else {
        throw new Error(`Mobile bundle contains non-regular entry: ${path}`);
      }
    }
  };
  if (!existsSync(bundle)) throw new Error(`Missing mobile bundle: ${bundle}`);
  walk(bundle);
  return files;
}

function bundleDigest(files) {
  const canonical = Object.entries(files)
    .sort(([left], [right]) => left.localeCompare(right))
    .map(([path, digest]) => `${path}\t${digest}\n`)
    .join('');
  return createHash('sha256').update(canonical).digest('hex');
}

describe('mobile build trigger exclusions', () => {
  it('keeps the npm run build:mobile bundle byte-identical without design and test files', () => {
    const scratchParent = process.env.CI && process.env.RUNNER_TEMP
      ? join(process.env.RUNNER_TEMP, 'mobile-bundle-proof')
      : join(REPO_ROOT, '_tmp', 'mobile-bundle-proof');
    mkdirSync(scratchParent, { recursive: true });
    const scratch = mkdtempSync(join(scratchParent, 'mobile-bundle-proof-'));
    try {
      const withInputs = join(scratch, 'with-inputs');
      const withoutInputs = join(scratch, 'without-inputs');
      copyCheckout(withInputs);
      copyCheckout(withoutInputs);
      const removed = removeDesignAndTests(withoutInputs);
      expect(removed).toBeGreaterThan(0);

      runMobileBuild(withInputs);
      runMobileBuild(withoutInputs);

      const withManifest = bundleManifest(join(withInputs, MOBILE_BUNDLE));
      const withoutManifest = bundleManifest(join(withoutInputs, MOBILE_BUNDLE));
      expect(Object.keys(withManifest).sort()).toEqual(Object.keys(withoutManifest).sort());
      expect(withManifest).toEqual(withoutManifest);

      const digest = bundleDigest(withManifest);
      console.log(`mobile bundle proof: files=${Object.keys(withManifest).length} sha256=${digest}`);
    } finally {
      rmSync(scratch, { recursive: true, force: true });
    }
  }, 180_000);
});
