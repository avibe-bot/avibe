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
  createVaultAuthzWebAuthnOptions: vi.fn(),
  getVaultSandboxRootMetadata: vi.fn(),
  completeVaultSetup: vi.fn(),
}));

const sandbox = vi.hoisted(() => ({
  active: true,
  lock: vi.fn(async () => ({ ok: true, state: 'locked' })),
  status: vi.fn(async () => ({ ok: true, state: 'unlocked', expiresAt: Date.now() + 60_000 })),
  setup: vi.fn(),
  unlock: vi.fn(),
  seal: vi.fn(),
  resetCount: 0,
}));

vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));
vi.mock('@/context/ApiContext', () => ({ useApi: () => api }));
vi.mock('./vaultSandboxClient', async (original) => ({
  ...await original<typeof import('./vaultSandboxClient')>(),
  getActiveVaultSandboxClient: () => (sandbox.active ? { lock: sandbox.lock } : null),
  getVaultSandboxClient: async () => ({
    status: sandbox.status,
    lock: sandbox.lock,
    setup: sandbox.setup,
    unlock: sandbox.unlock,
    seal: sandbox.seal,
  }),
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
  api.createVaultAuthzWebAuthnOptions.mockReset().mockResolvedValue({
    ok: true,
    challenge_id: 'ch-1',
    requires_existing_factor: false,
  });
  api.getVaultSandboxRootMetadata.mockReset().mockResolvedValue({
    ok: true,
    root_metadata: { daemon: { verificationKeys: [] } },
  });
  api.completeVaultSetup.mockReset();
  sandbox.active = true;
  sandbox.resetCount = 0;
  sandbox.lock.mockClear();
  sandbox.status.mockReset().mockResolvedValue({ ok: true, state: 'unlocked', expiresAt: Date.now() + 60_000 });
  sandbox.setup.mockReset();
  sandbox.unlock.mockReset();
  sandbox.seal.mockReset();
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

  it('recovers another mounted useProtectedVault stuck in error on clearAfterPasskeyReset or broadcast', async () => {
    const { useProtectedVault } = await import('./useProtectedVault');
    api.getVaultVmk.mockResolvedValueOnce({ ok: false, exists: false, wrap_meta: null });

    const first = renderHook(() => useProtectedVault());
    const second = renderHook(() => useProtectedVault());

    await act(async () => {
      await second.result.current.refresh();
    });
    expect(second.result.current.status).toBe('error');
    expect(second.result.current.error).toBe('vmk-discovery-failed');

    act(() => {
      first.result.current.clearAfterPasskeyReset();
    });

    expect(second.result.current.status).toBe('needs-setup');
    expect(second.result.current.error).toBeNull();

    // Also recover via cross-tab broadcast.
    api.getVaultVmk.mockResolvedValueOnce({ ok: false, exists: false, wrap_meta: null });
    await act(async () => {
      await second.result.current.refresh();
    });
    expect(second.result.current.status).toBe('error');

    const otherTab = new FakeBroadcastChannel('avibe-vault-lock');
    act(() => {
      otherTab.postMessage('passkey-reset');
    });
    expect(second.result.current.status).toBe('needs-setup');
    expect(second.result.current.error).toBeNull();
  });

  it('fences setupVaultDurably against a concurrent passkey-reset and rediscovers with cache:false', async () => {
    const { setupVaultDurably, useProtectedVault } = await import('./useProtectedVault');
    const hook = renderHook(() => useProtectedVault());

    sandbox.setup.mockResolvedValueOnce({
      wrapMeta: WRAP_META,
      expiresAt: Date.now() + 60_000,
      authzRegistration: {
        challenge_id: 'ch-1',
        credential: { id: 'c1', rawId: 'c1', type: 'public-key', response: {} },
      },
    });
    let resolveCommit!: (value: { ok: true; wrap_meta: string }) => void;
    api.completeVaultSetup.mockReturnValueOnce(
      new Promise<{ ok: true; wrap_meta: string }>((resolve) => {
        resolveCommit = resolve;
      }),
    );
    api.getVaultVmk.mockResolvedValueOnce({ ok: true, exists: false, wrap_meta: null });

    const setupPromise = setupVaultDurably(api as never);
    await vi.waitFor(() => expect(api.completeVaultSetup).toHaveBeenCalledOnce());

    const otherTab = new FakeBroadcastChannel('avibe-vault-lock');
    act(() => {
      otherTab.postMessage('passkey-reset');
    });

    resolveCommit({ ok: true, wrap_meta: WRAP_META });
    const outcome = await setupPromise;

    expect(outcome).toEqual({ ok: false, code: 'vault_passkey_reset' });
    expect(api.getVaultVmk).toHaveBeenCalledWith({ cache: false });
    expect(hook.result.current.status).toBe('needs-setup');
    expect(hook.result.current.hasPasskey()).toBe(false);
  });

  it('fences unlockPasskey against a concurrent passkey-reset and never resurrects the old root', async () => {
    const { useProtectedVault, vaultUnlocked } = await import('./useProtectedVault');
    const { VaultSandboxError } = await import('./vaultSandboxClient');

    sandbox.status.mockResolvedValueOnce({ ok: true, state: 'locked' });
    const { result } = renderHook(() => useProtectedVault());
    await act(async () => {
      await result.current.refresh();
    });
    expect(result.current.status).toBe('locked');

    let resolveUnlock!: (value: { wrapMeta: string; expiresAt: number }) => void;
    sandbox.unlock.mockReturnValueOnce(
      new Promise<{ wrapMeta: string; expiresAt: number }>((resolve) => {
        resolveUnlock = resolve;
      }),
    );

    let unlockPromise!: Promise<void>;
    act(() => {
      unlockPromise = result.current.unlockPasskey();
    });
    await vi.waitFor(() => expect(sandbox.unlock).toHaveBeenCalledOnce());

    const otherTab = new FakeBroadcastChannel('avibe-vault-lock');
    act(() => {
      otherTab.postMessage('passkey-reset');
    });

    resolveUnlock({ wrapMeta: WRAP_META, expiresAt: Date.now() + 60_000 });
    await expect(unlockPromise).rejects.toSatisfy(
      (err: unknown) => err instanceof VaultSandboxError && err.code === 'sandbox_reset' && err.retryable === true,
    );
    expect(result.current.status).toBe('needs-setup');
    expect(result.current.hasPasskey()).toBe(false);
    expect(vaultUnlocked()).toBe(false);
  });

  it('fences sealValue against a concurrent passkey-reset and rejects with sandbox_reset', async () => {
    const { useProtectedVault } = await import('./useProtectedVault');
    const { VaultSandboxError } = await import('./vaultSandboxClient');

    const { result } = renderHook(() => useProtectedVault());
    await act(async () => {
      await result.current.refresh();
    });
    expect(result.current.status).toBe('unlocked');

    let resolveSeal!: (value: { ciphertext: string; nonce: string; wrap_meta: string }) => void;
    sandbox.seal.mockReturnValueOnce(
      new Promise<{ ciphertext: string; nonce: string; wrap_meta: string }>((resolve) => {
        resolveSeal = resolve;
      }),
    );

    const valueRef = { current: 'secret-value' };
    const clear = vi.fn();
    let sealPromise!: Promise<unknown>;
    act(() => {
      sealPromise = result.current.sealValue('STRIPE_KEY', 'static', { valueRef, clear });
    });
    await vi.waitFor(() => expect(sandbox.seal).toHaveBeenCalledOnce());

    const otherTab = new FakeBroadcastChannel('avibe-vault-lock');
    act(() => {
      otherTab.postMessage('passkey-reset');
    });

    resolveSeal({ ciphertext: 'ct', nonce: 'nn', wrap_meta: WRAP_META });
    await expect(sealPromise).rejects.toSatisfy(
      (err: unknown) => err instanceof VaultSandboxError && err.code === 'sandbox_reset' && err.retryable === true,
    );
    expect(result.current.status).toBe('needs-setup');
    expect(result.current.hasPasskey()).toBe(false);
  });
});
