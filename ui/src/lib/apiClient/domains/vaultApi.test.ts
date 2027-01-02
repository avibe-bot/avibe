import { expect, it, vi } from 'vitest';

import type { ApiTransport } from '../transport';
import { createVaultApi } from './vaultApi';

// With no line a press, a passkey or a sealing ends and says so (`lib/unansweredReads`): in the Vault
// a read waits for its answer only where it fills a list of the page.
const LISTS = new Set(['listVaultSecrets', 'getVaultGrants', 'getVaultAudit', 'getVaultRequests', 'getPendingDeviceRequests']);

it('waits for an answer only in its lists', async () => {
  const waited: string[] = [];
  let calling = '';
  const read = (opts?: { unanswered?: 'fail' }) => {
    if (opts?.unanswered !== 'fail') waited.push(calling);
    return Promise.resolve({});
  };
  const write = vi.fn(async () => ({}));
  const transport = {
    getJson: (_path: string, opts?: { unanswered?: 'fail' }) => read(opts),
    getCachedJson: (_path: string, _ttl?: number, opts?: { unanswered?: 'fail' }) => read(opts),
    postJson: write, deleteJson: write, patchJson: write, requestJson: write,
  } as unknown as ApiTransport;
  const fetched: string[] = [];
  vi.stubGlobal('fetch', vi.fn(async (input: string) => { fetched.push(input); return Response.json({}); }));
  const api = createVaultApi(transport) as unknown as Record<string, (...args: unknown[]) => unknown>;
  const reads = Object.keys(api).filter((name) => /^(get|list)/.test(name));
  for (const name of reads) {
    calling = name;
    await api[name](name.startsWith('getVaultGrants') || name === 'getVaultAudit' || name === 'getVaultRequests' ? {} : undefined);
  }
  vi.unstubAllGlobals();
  expect(waited.sort()).toEqual([...LISTS].sort());
  expect(reads).toContain('getVaultHdReconciliation');
  expect(reads).toContain('getVaultRequest');
});
