// @vitest-environment jsdom

import { webcrypto } from 'node:crypto';
import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const WRAP_META = JSON.stringify({
  v: 2,
  copies: [{ kind: 'passkey', cred_id: 'cred-1' }],
});

const api = vi.hoisted(() => ({
  getVaultVmk: vi.fn(),
}));

const sandbox = vi.hoisted(() => ({
  active: true,
  lock: vi.fn(async () => ({ ok: true, state: 'locked' })),
  status: vi.fn(async () => ({ ok: true, state: 'unlocked', expiresAt: Date.now() + 60_000 })),
  resetCount: 0,
}));

vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));
vi.mock('@/context/ApiContext', () => ({ useApi: () => api }));
vi.mock('./vaultSandboxClient', async (original) => ({
  ...await original<typeof import('./vaultSandboxClient')>(),
  getActiveVaultSandboxClient: () => (sandbox.active ? { lock: sandbox.lock } : null),
  getVaultSandboxClient: async () => ({ status: sandbox.status, lock: sandbox.lock }),
  resetVaultSandboxClient: () => {
    sandbox.active = false;
    sandbox.resetCount += 1;
  },
}));

class FakeBroadcastChannel {
  static instances: FakeBroadcastChannel[] = [];
  readonly name: string;
  onmessage: ((event: MessageEvent) => void) | null = null;
  posted: unknown[] = [];

  constructor(name: string) {
    this.name = name;
    FakeBroadcastChannel.instances.push(this);
  }

  postMessage(data: unknown): void {
    this.posted.push(data);
    for (const channel of FakeBroadcastChannel.instances) {
      if (channel !== this && channel.name === this.name) {
        channel.onmessage?.(new MessageEvent('message', { data }));
      }
    }
  }

  close(): void {
    FakeBroadcastChannel.instances = FakeBroadcastChannel.instances.filter((c) => c !== this);
  }
}

beforeEach(() => {
  vi.resetModules();
  FakeBroadcastChannel.instances = [];
  vi.stubGlobal('BroadcastChannel', FakeBroadcastChannel);
  vi.stubGlobal('location', new URL('http://127.0.0.1:5123'));
  vi.stubGlobal('isSecureContext', true);
  vi.stubGlobal('crypto', webcrypto);
  api.getVaultVmk.mockReset().mockResolvedValue({ ok: true, exists: true, wrap_meta: WRAP_META });
  sandbox.active = true;
  sandbox.resetCount = 0;
  sandbox.lock.mockClear();
  sandbox.status.mockReset().mockResolvedValue({ ok: true, state: 'unlocked', expiresAt: Date.now() + 60_000 });
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('useProtectedVault passkey reset state & cross-tab broadcast', () => {
  it('clears cached root, drops sandbox client, switches to needs-setup, and broadcasts passkey-reset', async () => {
    const { useProtectedVault, vaultUnlocked } = await import('./useProtectedVault');
    const sibling = new FakeBroadcastChannel('avibe-vault-lock');
    const received: unknown[] = [];
    sibling.onmessage = (event) => received.push(event.data);

    const { result } = renderHook(() => useProtectedVault());
    await act(async () => {
      await result.current.refresh();
    });
    expect(result.current.status).toBe('unlocked');
    expect(result.current.hasPasskey()).toBe(true);
    expect(vaultUnlocked()).toBe(true);

    act(() => {
      result.current.clearAfterPasskeyReset();
    });

    expect(result.current.status).toBe('needs-setup');
    expect(result.current.hasPasskey()).toBe(false);
    expect(vaultUnlocked()).toBe(false);
    expect(sandbox.lock).toHaveBeenCalledTimes(1);
    expect(sandbox.resetCount).toBeGreaterThanOrEqual(1);
    expect(received).toEqual(['passkey-reset']);
  });

  it('clears root and switches to needs-setup when another tab broadcasts passkey-reset', async () => {
    const { useProtectedVault, vaultUnlocked } = await import('./useProtectedVault');
    const { result } = renderHook(() => useProtectedVault());
    await act(async () => {
      await result.current.refresh();
    });
    expect(result.current.status).toBe('unlocked');
    expect(result.current.hasPasskey()).toBe(true);

    const otherTab = new FakeBroadcastChannel('avibe-vault-lock');
    act(() => {
      otherTab.postMessage('passkey-reset');
    });

    expect(result.current.status).toBe('needs-setup');
    expect(result.current.hasPasskey()).toBe(false);
    expect(vaultUnlocked()).toBe(false);
    expect(sandbox.lock).toHaveBeenCalledTimes(1);
    expect(sandbox.resetCount).toBeGreaterThanOrEqual(1);
  });
});
