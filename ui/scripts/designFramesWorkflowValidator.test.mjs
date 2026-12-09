import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { load as loadYaml } from 'js-yaml';
import { describe, expect, it } from 'vitest';

const uiRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const repoRoot = path.resolve(uiRoot, '..');
const workflowPath = path.join(repoRoot, '.github/workflows/ios-optional-pr.yml');

function extractValidatorScript() {
  const wf = loadYaml(fs.readFileSync(workflowPath, 'utf8'));
  const buildStep = wf.jobs['design-frames'].steps.find((step) => step.id === 'build');
  const match = buildStep.run.match(/<<'JS'\n([\s\S]*?)\nJS(?:\n|$)/);
  if (!match) {
    throw new Error('Missing inline Node registry validator in ios-optional-pr.yml design-frames build step');
  }
  return match[1];
}

function runValidator(frameIds) {
  const script = extractValidatorScript();
  try {
    execFileSync(process.execPath, ['--input-type=module', '-'], {
      cwd: uiRoot,
      input: script,
      env: { ...process.env, DESIGN_FRAME_IDS: frameIds },
      stdio: ['pipe', 'pipe', 'pipe'],
      timeout: 30_000,
    });
    return { ok: true, status: 0, stderr: '' };
  } catch (err) {
    return {
      ok: false,
      status: err.status ?? null,
      signal: err.signal ?? null,
      stderr: err.stderr ? String(err.stderr).slice(0, 500) : String(err.message),
    };
  }
}

describe('ios-optional-pr design-frames registry validator', () => {
  it('accepts static frames declared in ui/design/registry.ts', () => {
    const res = runValidator('composer/hold-mobile/a-idle,composer/hold-mobile/f-locked-over-text');
    expect(res).toEqual({ ok: true, status: 0, stderr: '' });
  }, 60_000);

  it('rejects missing frame files and unknown frame names', () => {
    expect(runValidator('composer/hold-glass/before-rc10-webkit').ok).toBe(false);
    expect(runValidator('composer/hold-mobile/does-not-exist').ok).toBe(false);
  }, 60_000);

  it('rejects interaction-dependent frames that require click/hover/press/keyHold', () => {
    expect(runValidator('show-pages/ios-sharing/menu-zh').ok).toBe(false);
    expect(runValidator('show-pages/ios-sharing/confirm-zh').ok).toBe(false);
  }, 60_000);
});
