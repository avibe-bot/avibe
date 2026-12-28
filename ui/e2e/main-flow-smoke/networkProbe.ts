import { spawnSync } from 'node:child_process';
import { mkdtempSync, rmSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import type { FullConfig } from '@playwright/test';

// A diagnostic for the hosted Linux container only. Even the default NetLog may
// include OAuth URLs: use a private memory-backed directory, never test output.
export default function networkProbe(config: FullConfig) {
  if (process.env.GITHUB_ACTIONS !== 'true' || process.platform !== 'linux'
    || !config.projects.some(project => project.name === 'chromium')) return;
  const dir = mkdtempSync('/dev/shm/avibe-net-');
  process.env.AVIBE_SMOKE_NETWORK_PROBE = dir;
  return () => {
    try {
      // Workers have exited: Chromium has flushed its log even on assertion failure.
      const script = fileURLToPath(new URL('../../../tests/e2e/drivers/main_flow_netlog.py', import.meta.url));
      const result = spawnSync(process.env.AVIBE_SMOKE_PYTHON || 'python3', [script, dir], {
        stdio: ['ignore', 'inherit', 'ignore'],
      });
      if (result.status !== 0) console.log('BSMOKE_NET summary unavailable');
    } finally {
      delete process.env.AVIBE_SMOKE_NETWORK_PROBE;
      rmSync(dir, { recursive: true, force: true });
    }
  };
}
