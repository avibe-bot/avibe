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
import { join, relative, resolve, sep } from 'node:path';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

const REPO_ROOT = resolve(fileURLToPath(new URL('../..', import.meta.url)));
const UI_ROOT = join(REPO_ROOT, 'ui');
const MOBILE_BUNDLE = join('ios', 'Avibe', 'Resources', 'MobileApp');
const TEST_FILE_RE = /\.test\.[^/]+$/u;
const NPM = process.platform === 'win32' ? 'npm.cmd' : 'npm';

const ignoredRelativePaths = new Set([
  '.git',
  '.pytest_cache',
  '.venv',
  '_tmp',
  'android/app/build',
  'ios/Avibe/Resources/MobileApp',
  'ui/dist',
  'ui/node_modules',
]);

function isIgnored(relativePath) {
  return [...ignoredRelativePaths].some(
    (ignored) => relativePath === ignored || relativePath.startsWith(`${ignored}/`),
  );
}

function copyCheckout(destination) {
  cpSync(REPO_ROOT, destination, {
    recursive: true,
    filter(source) {
      const relativePath = relative(REPO_ROOT, source).split(sep).join('/');
      return relativePath === '' || !isIgnored(relativePath);
    },
  });
  const nodeModules = join(UI_ROOT, 'node_modules');
  if (!existsSync(join(nodeModules, 'vite', 'package.json'))) {
    throw new Error(`Expected installed UI dependencies at ${nodeModules}`);
  }
  symlinkSync(nodeModules, join(destination, 'ui', 'node_modules'), 'dir');
}

function removeDesignAndTests(checkout) {
  const ui = join(checkout, 'ui');
  let removed = 0;
  const walk = (directory) => {
    for (const entry of readdirSync(directory, { withFileTypes: true })) {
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
    const scratchParent = process.env.AVIBE_MOBILE_BUNDLE_PROOF_SCRATCH
      ?? join(REPO_ROOT, '_tmp', 'mobile-bundle-proof');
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
