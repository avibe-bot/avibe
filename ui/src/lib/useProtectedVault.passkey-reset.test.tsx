// @vitest-environment jsdom

import { webcrypto } from 'node:crypto';
import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const WRAP_META = JSON.stringify({
  v: 2,
  copies: [{ kind: 'passkey', cred_id: 'cred-1' }],
});

const NEW_WRAP_META = JSON.stringify({
  v: 2,
  copies: [{ kind: 'passkey', cred_id: 'cred-2' }],
});

const TWO_COPY_WRAP_META = JSON.stringify({
  v: 2,
  copies: [
    { kind: 'passkey', credential_id: 'cred-0' },
    { kind: 'passkey', credential_id: 'cred-1' },
  ],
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
  approveRelease: vi.fn(),
  sign: vi.fn(),
  reveal: vi.fn(),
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
    approveRelease: sandbox.approveRelease,
    sign: sandbox.sign,
    reveal: sandbox.reveal,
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

describe('useProtectedVault passkey changed state & cross-tab broadcast', () => {
  it('updates cached root, drops sandbox client, switches to locked, and broadcasts passkey-changed', async () => {
    const { applyPasskeyChangedState, useProtectedVault, vaultUnlocked } = await import('./useProtectedVault');
    const sibling = new FakeBroadcastChannel('avibe-vault-lock');
    const received: unknown[] = [];
    sibling.onmessage = (event) => received.push(event.data);

    const { result } = renderHook(() => useProtectedVault());
    await act(async () => {
      await result.current.refresh();
    });
    expect(result.current.status).toBe('unlocked');
    expect(vaultUnlocked()).toBe(true);

    act(() => {
      applyPasskeyChangedState(NEW_WRAP_META);
    });

    expect(result.current.status).toBe('locked');
    expect(result.current.hasPasskey()).toBe(true);
    expect(vaultUnlocked()).toBe(false);
    expect(sandbox.lock).toHaveBeenCalledTimes(1);
    expect(sandbox.resetCount).toBeGreaterThanOrEqual(1);
    expect(received).toEqual([{ type: 'passkey-changed', wrapMeta: NEW_WRAP_META }]);

    // Next unlock must use the new root, never the replaced one.
    sandbox.unlock.mockResolvedValueOnce({ wrapMeta: NEW_WRAP_META, expiresAt: Date.now() + 60_000 });
    await act(async () => {
      await result.current.unlockPasskey();
    });
    expect(sandbox.unlock).toHaveBeenCalledWith({ wrapMeta: NEW_WRAP_META });
    expect(result.current.status).toBe('unlocked');
  });

  it('drops old root, syncs to new root, recovers error hooks, and fences in-flight unlock on cross-tab passkey-changed', async () => {
    const { useProtectedVault, vaultUnlocked } = await import('./useProtectedVault');
    const { VaultSandboxError } = await import('./vaultSandboxClient');

    sandbox.status.mockResolvedValueOnce({ ok: true, state: 'locked' });
    const primary = renderHook(() => useProtectedVault());
    await act(async () => {
      await primary.result.current.refresh();
    });
    expect(primary.result.current.status).toBe('locked');

    api.getVaultVmk.mockResolvedValueOnce({ ok: false, exists: false, wrap_meta: null });
    const errored = renderHook(() => useProtectedVault());
    await act(async () => {
      await errored.result.current.refresh();
    });
    expect(errored.result.current.status).toBe('error');

    let resolveUnlock!: (value: { wrapMeta: string; expiresAt: number }) => void;
    sandbox.unlock.mockReturnValueOnce(
      new Promise<{ wrapMeta: string; expiresAt: number }>((resolve) => {
        resolveUnlock = resolve;
      }),
    );

    let unlockPromise!: Promise<void>;
    act(() => {
      unlockPromise = primary.result.current.unlockPasskey();
    });
    await vi.waitFor(() => expect(sandbox.unlock).toHaveBeenCalledOnce());

    const otherTab = new FakeBroadcastChannel('avibe-vault-lock');
    act(() => {
      otherTab.postMessage({ type: 'passkey-changed', wrapMeta: NEW_WRAP_META });
    });

    resolveUnlock({ wrapMeta: WRAP_META, expiresAt: Date.now() + 60_000 });
    await expect(unlockPromise).rejects.toSatisfy(
      (err: unknown) => err instanceof VaultSandboxError && err.code === 'sandbox_reset' && err.retryable === true,
    );
    expect(primary.result.current.status).toBe('locked');
    expect(primary.result.current.hasPasskey()).toBe(true);
    expect(errored.result.current.status).toBe('locked');
    expect(errored.result.current.error).toBeNull();
    expect(vaultUnlocked()).toBe(false);
    expect(sandbox.resetCount).toBeGreaterThanOrEqual(1);
  });

  it('forwards preferredCredentialId on unlockPasskey and reports /passkey/verified with probe_fp and rollback_clear_proof for Owner', async () => {
    const { useProtectedVault } = await import('./useProtectedVault');
    const recordVaultPasskeyVerified = vi.fn().mockResolvedValue({ ok: true });
    const getVaultSettings = vi.fn().mockResolvedValue({
      ok: true,
      passkey: {
        configured: true,
        protected_count: 2,
        key_count: 2,
        is_owner: true,
        can_reset: false,
        keys: [
          {
            id: 'vaf_key_0',
            provider_id: 'apple_passwords',
            independence: 'verified',
            created_at: '2026-12-27T06:00:00.000Z',
            last_verified_at: '2026-12-28T06:00:00.000Z',
            status: 'active',
            verified_browser_count: 1,
            verified_device_count: 1,
            is_legacy: false,
          },
          {
            id: 'vaf_key_1',
            provider_id: '1password',
            independence: 'verified',
            created_at: '2026-12-28T06:00:00.000Z',
            last_verified_at: '2026-12-28T06:00:00.000Z',
            status: 'active',
            verified_browser_count: 1,
            verified_device_count: 1,
            is_legacy: false,
          },
        ],
      },
    });
    Object.assign(api, { getVaultSettings, recordVaultPasskeyVerified });
    api.getVaultVmk.mockResolvedValue({ ok: true, exists: true, wrap_meta: TWO_COPY_WRAP_META });

    const { result } = renderHook(() => useProtectedVault());
    await act(async () => {
      await result.current.refresh();
    });

    const proof = 'a'.repeat(64);
    const rootSha = 'b'.repeat(64);
    const probeFp = 'c'.repeat(64);
    sandbox.unlock.mockResolvedValueOnce({
      state: 'unlocked',
      wrapMeta: TWO_COPY_WRAP_META,
      expiresAt: Date.now() + 60_000,
      copyIndex: 1,
      credentialId: 'cred-1',
      otherCopyCorrupt: false,
      probeFp,
      rootUnlockProof: proof,
      rootSha256: rootSha,
    });

    await act(async () => {
      await result.current.unlockPasskey({ preferredCredentialId: 'cred-1' });
    });

    expect(sandbox.unlock).toHaveBeenCalledWith({ wrapMeta: TWO_COPY_WRAP_META, preferredCredentialId: 'cred-1' });
    await vi.waitFor(() => expect(recordVaultPasskeyVerified).toHaveBeenCalledTimes(1));
    expect(recordVaultPasskeyVerified).toHaveBeenCalledWith(
      expect.objectContaining({
        factor_id: 'vaf_key_1',
        probe_fp: probeFp,
        rollback_clear_proof: proof,
        root_sha256: rootSha,
        device_class: expect.any(String),
        source_surface: expect.any(String),
        browser_family: expect.any(String),
      }),
    );

    delete (api as Record<string, unknown>).getVaultSettings;
    delete (api as Record<string, unknown>).recordVaultPasskeyVerified;
  });

  it('reports /passkey/drifted when approveProtectedRelease fails with passkey_prf_mismatch in the security window', async () => {
    const { useProtectedVault } = await import('./useProtectedVault');
    const recordVaultPasskeyDrifted = vi.fn().mockResolvedValue({ ok: true });
    const recordVaultPasskeyVerified = vi.fn().mockResolvedValue({ ok: true });
    const getVaultSettings = vi.fn().mockResolvedValue({
      ok: true,
      passkey: {
        configured: true,
        protected_count: 2,
        key_count: 2,
        is_owner: true,
        can_reset: false,
        keys: [
          {
            id: 'vaf_key_0',
            provider_id: null,
            independence: 'unverified',
            created_at: '2026-12-27T06:00:00.000Z',
            last_verified_at: '2026-12-28T06:00:00.000Z',
            status: 'active',
            verified_browser_count: 1,
            verified_device_count: 1,
            is_legacy: true,
          },
          {
            id: 'vaf_key_1',
            provider_id: '1password',
            independence: 'verified',
            created_at: '2026-12-28T08:00:00.000Z',
            last_verified_at: '2026-12-28T08:00:00.000Z',
            status: 'active',
            verified_browser_count: 1,
            verified_device_count: 1,
            is_legacy: false,
          },
        ],
      },
    });
    Object.assign(api, { getVaultSettings, recordVaultPasskeyDrifted, recordVaultPasskeyVerified });
    api.getVaultVmk.mockResolvedValue({ ok: true, exists: true, wrap_meta: TWO_COPY_WRAP_META });

    const { result } = renderHook(() => useProtectedVault());
    await act(async () => {
      await result.current.refresh();
    });

    sandbox.approveRelease.mockRejectedValueOnce(
      Object.assign(new Error('prf mismatch'), {
        code: 'passkey_prf_mismatch',
        diagnostics: { factor_match: 'matched', copy_index: 0 },
      }),
    );

    await expect(
      result.current.approveProtectedRelease([
        {
          material: {
            name: 'STRIPE_LIVE_KEY',
            envelope: { ciphertext: 'ct', nonce: 'n', wrap_meta: TWO_COPY_WRAP_META },
          },
          context: {} as never,
        },
      ]),
    ).rejects.toMatchObject({ code: 'passkey_prf_mismatch' });

    await vi.waitFor(() => expect(recordVaultPasskeyDrifted).toHaveBeenCalledWith({ factor_id: 'vaf_key_0' }));

    // If the live server root rotated before getVaultSettings resolved, MUST discard the stale drift report!
    recordVaultPasskeyDrifted.mockClear();
    api.getVaultVmk.mockResolvedValueOnce({ ok: true, exists: true, wrap_meta: NEW_WRAP_META });
    sandbox.approveRelease.mockRejectedValueOnce(
      Object.assign(new Error('prf mismatch stale'), {
        code: 'passkey_prf_mismatch',
        diagnostics: { factor_match: 'matched', copy_index: 0 },
      }),
    );
    await expect(
      result.current.approveProtectedRelease([
        {
          material: {
            name: 'STRIPE_LIVE_KEY',
            envelope: { ciphertext: 'ct', nonce: 'n', wrap_meta: TWO_COPY_WRAP_META },
          },
          context: {} as never,
        },
      ]),
    ).rejects.toMatchObject({ code: 'passkey_prf_mismatch' });
    await new Promise((r) => setTimeout(r, 20));
    expect(recordVaultPasskeyDrifted).not.toHaveBeenCalled();

    // When in-window failover succeeds and returns `driftedCopyIndices: [0, 1]` with `copyIndex: 1`
    // + `driftedDiagnostics`, Avibe filters out `copyIndex: 1` (the key that just opened!) before
    // calling `POST /api/vault/passkey/drifted`, calls `POST /api/vault/passkey/verified` for
    // `vaf_key_1` to clear any stale drifted badge, AND logs ALL entries of `driftedDiagnostics`
    // into `vault_audit`.
    const diagMod = await import('./vaultPasskeyDiagnostics');
    const reportFailureSpy = vi.spyOn(diagMod, 'reportVaultPasskeyUnlockFailure').mockImplementation(() => {});
    recordVaultPasskeyDrifted.mockClear();
    recordVaultPasskeyVerified.mockClear();
    api.getVaultVmk.mockResolvedValue({ ok: true, exists: true, wrap_meta: TWO_COPY_WRAP_META });
    sandbox.approveRelease.mockResolvedValueOnce({
      blindBoxes: [{ ciphertext: 'bb', nonce: 'n', ephemeralPublicKey: 'pk' } as never],
      copyIndex: 1,
      driftedCopyIndices: [0, 1],
      driftedDiagnostics: [
        {
          factor_match: 'matched',
          copy_index: 0,
          auth_flags: { up: true, uv: true, be: true, bs: true },
        },
      ],
    });
    try {
      await expect(
        result.current.approveProtectedRelease([
          {
            material: {
              name: 'STRIPE_LIVE_KEY',
              envelope: { ciphertext: 'ct', nonce: 'n', wrap_meta: TWO_COPY_WRAP_META },
            },
            context: {} as never,
          },
        ]),
      ).resolves.toHaveLength(1);
      await vi.waitFor(() => expect(recordVaultPasskeyDrifted).toHaveBeenCalledWith({ factor_id: 'vaf_key_0' }));
      await vi.waitFor(() =>
        expect(recordVaultPasskeyVerified).toHaveBeenCalledWith(expect.objectContaining({ factor_id: 'vaf_key_1' })),
      );
      expect(recordVaultPasskeyDrifted).toHaveBeenCalledTimes(1);
      expect(recordVaultPasskeyDrifted).not.toHaveBeenCalledWith({ factor_id: 'vaf_key_1' });
      expect(reportFailureSpy).toHaveBeenCalledWith('passkey_prf_mismatch', {
        flow: 'approve_release',
        diagnostics: {
          factor_match: 'matched',
          copy_index: 0,
          auth_flags: { up: true, uv: true, be: true, bs: true },
        },
      });

      // Multi-failed error (`driftedCopyIndices: [0, 1]`): reports BOTH copies to `/drifted`!
      recordVaultPasskeyDrifted.mockClear();
      sandbox.approveRelease.mockRejectedValueOnce(
        Object.assign(new Error('both failed'), {
          code: 'passkey_prf_mismatch',
          driftedCopyIndices: [0, 1],
        }),
      );
      await expect(
        result.current.approveProtectedRelease([
          {
            material: {
              name: 'STRIPE_LIVE_KEY',
              envelope: { ciphertext: 'ct', nonce: 'n', wrap_meta: TWO_COPY_WRAP_META },
            },
            context: {} as never,
          },
        ]),
      ).rejects.toMatchObject({ code: 'passkey_prf_mismatch' });
      await vi.waitFor(() => expect(recordVaultPasskeyDrifted).toHaveBeenCalledTimes(2));
      expect(recordVaultPasskeyDrifted).toHaveBeenCalledWith({ factor_id: 'vaf_key_0' });
      expect(recordVaultPasskeyDrifted).toHaveBeenCalledWith({ factor_id: 'vaf_key_1' });

      // Length guard (Gate Deputy): 2-copy root + only 1 server key (shifted index) MUST NOT mark
      // `keys[0]` (which is actually copy 1!) as drifted when copy 0 fails!
      recordVaultPasskeyDrifted.mockClear();
      getVaultSettings.mockResolvedValueOnce({
        ok: true,
        passkey: {
          configured: true,
          protected_count: 2,
          key_count: 1,
          is_owner: true,
          can_reset: false,
          keys: [
            {
              id: 'vaf_key_1',
              provider_id: '1password',
              independence: 'verified',
              created_at: '2026-12-28T08:00:00.000Z',
              last_verified_at: '2026-12-28T08:00:00.000Z',
              status: 'active',
              verified_browser_count: 1,
              verified_device_count: 1,
              is_legacy: false,
            },
          ],
        },
      });
      sandbox.approveRelease.mockRejectedValueOnce(
        Object.assign(new Error('copy 0 drifted with shifted server list'), {
          code: 'passkey_prf_mismatch',
          diagnostics: { factor_match: 'matched', copy_index: 0 },
        }),
      );
      await expect(
        result.current.approveProtectedRelease([
          {
            material: {
              name: 'STRIPE_LIVE_KEY',
              envelope: { ciphertext: 'ct', nonce: 'n', wrap_meta: TWO_COPY_WRAP_META },
            },
            context: {} as never,
          },
        ]),
      ).rejects.toMatchObject({ code: 'passkey_prf_mismatch' });
      await new Promise((r) => setTimeout(r, 25));
      expect(recordVaultPasskeyDrifted).not.toHaveBeenCalled();
    } finally {
      reportFailureSpy.mockRestore();
    }

    delete (api as Record<string, unknown>).getVaultSettings;
    delete (api as Record<string, unknown>).recordVaultPasskeyDrifted;
    delete (api as Record<string, unknown>).recordVaultPasskeyVerified;
  });

  it('notifies passkey status subscribers when durable first-time setup finishes via afterCreated', async () => {
    const { useProtectedVault } = await import('./useProtectedVault');
    const { subscribeVaultPasskeyStatusChanged } = await import('./vaultPasskeys');
    const listener = vi.fn();
    const unsub = subscribeVaultPasskeyStatusChanged(listener);
    try {
      sandbox.setup.mockResolvedValueOnce({
        wrapMeta: WRAP_META,
        expiresAt: Date.now() + 60_000,
        authzRegistration: {
          challenge_id: 'ch-first',
          credential: { id: 'cred', rawId: 'cred', type: 'public-key', response: {} },
        },
      });
      api.completeVaultSetup.mockResolvedValueOnce({ ok: true, wrap_meta: WRAP_META });
      const { result } = renderHook(() => useProtectedVault());
      await act(async () => {
        await result.current.setupPasskey();
      });
      expect(listener).toHaveBeenCalled();
      listener.mockClear();
      act(() => result.current.afterCreated());
      expect(listener).toHaveBeenCalledTimes(1);

      // Cross-tab passkey-changed and passkey-reset broadcasts also refresh passkey notices in sibling tabs.
      const otherTab = new FakeBroadcastChannel('avibe-vault-lock');
      listener.mockClear();
      act(() => {
        otherTab.postMessage({ type: 'passkey-changed', wrapMeta: NEW_WRAP_META });
      });
      expect(listener).toHaveBeenCalled();

      listener.mockClear();
      act(() => {
        otherTab.postMessage('passkey-reset');
      });
      expect(listener).toHaveBeenCalled();
      otherTab.close();
    } finally {
      unsub();
    }
  });

  it('keeps cached failover key names when initial root discovery moves null -> root, and clears them when root actually changes', async () => {
    const { useProtectedVault, applyPasskeyChangedState } = await import('./useProtectedVault');
    const {
      clearCachedProtectedPasskeyKeys,
      getCachedProtectedPasskeyKeys,
      setCachedProtectedPasskeyKeys,
    } = await import('./vaultPasskeys');
    clearCachedProtectedPasskeyKeys();
    // Simulate a freshly opened chat where VaultApprovalCard caches key names BEFORE initial
    // root discovery (`null -> TWO_COPY_WRAP_META`) completes.
    setCachedProtectedPasskeyKeys([
      {
        id: 'vaf_0',
        provider_id: 'apple_passwords',
        created_at: '2026-12-27T06:00:00.000Z',
        last_verified_at: null,
        status: 'active',
        verified_browser_count: 1,
        verified_device_count: 1,
        is_legacy: false,
      },
      {
        id: 'vaf_1',
        provider_id: '1password',
        created_at: '2026-12-28T08:00:00.000Z',
        last_verified_at: null,
        status: 'active',
        verified_browser_count: 1,
        verified_device_count: 1,
        is_legacy: false,
      },
    ]);
    api.getVaultVmk.mockResolvedValue({ ok: true, exists: true, wrap_meta: TWO_COPY_WRAP_META });
    const { result } = renderHook(() => useProtectedVault());
    await act(async () => {
      await result.current.refresh();
    });
    // Cached names MUST survive initial `null -> root` discovery!
    expect(getCachedProtectedPasskeyKeys(2)).toHaveLength(2);

    // Changing from an already-known root to a different root MUST clear the old cached names!
    act(() => applyPasskeyChangedState(NEW_WRAP_META));
    expect(getCachedProtectedPasskeyKeys(2)).toBeUndefined();
  });

  it('strips rootUnlockProof, rootSha256, copyIndex, probeFp, and drifted metadata from sign/reveal return values', async () => {
    const { useProtectedVault } = await import('./useProtectedVault');
    api.getVaultVmk.mockResolvedValue({ ok: true, exists: true, wrap_meta: TWO_COPY_WRAP_META });
    const { result } = renderHook(() => useProtectedVault());
    await act(async () => {
      await result.current.refresh();
    });

    const telemetry = {
      copyIndex: 1,
      probeFp: 'fp_1',
      rootUnlockProof: 'proof_secret',
      rootSha256: 'a'.repeat(64),
      driftedCopyIndices: [0],
      driftedDiagnostics: [{ factor_match: 'matched', copy_index: 0 }],
    };

    sandbox.sign.mockResolvedValueOnce({
      signature: '0xsig',
      recovery_id: 1,
      ...telemetry,
    });
    const signed = await result.current.signProtectedRequest(
      { name: 'SIGN_KEY', envelope: { ciphertext: 'ct', nonce: 'n', wrap_meta: TWO_COPY_WRAP_META } },
      {},
      'secp256k1',
      {} as never,
    );
    expect(signed).toEqual({ signature: '0xsig', recovery_id: 1 });
    expect(signed).not.toHaveProperty('rootUnlockProof');
    expect(signed).not.toHaveProperty('rootSha256');
    expect(signed).not.toHaveProperty('copyIndex');

    sandbox.reveal.mockResolvedValueOnce({
      completed: true,
      ...telemetry,
    });
    const revealed = await result.current.revealProtectedSecret(
      [
        {
          material: { name: 'STRIPE_LIVE_KEY', envelope: { ciphertext: 'ct', nonce: 'n', wrap_meta: TWO_COPY_WRAP_META } },
          context: {} as never,
        },
      ],
      'Secret',
    );
    expect(revealed).toEqual({ completed: true });
    expect(revealed).not.toHaveProperty('rootUnlockProof');
    expect(revealed).not.toHaveProperty('rootSha256');
    expect(revealed).not.toHaveProperty('copyIndex');
  });

  it('sends and settles rollback_clear_proof on reveal, approveRelease, sign, and unlock even from a fresh page without prior refresh', async () => {
    const { useProtectedVault } = await import('./useProtectedVault');
    const proof = 'd'.repeat(64);
    const rootSha = 'e'.repeat(64);
    const singleKeySettings = {
      ok: true,
      passkey: {
        configured: true,
        protected_count: 1,
        key_count: 1,
        is_owner: true,
        can_reset: false,
        revoke_rollback_pending: true,
        keys: [
          {
            id: 'vaf_remaining',
            provider_id: 'apple_passwords',
            independence: 'verified',
            created_at: '2026-12-27T06:00:00.000Z',
            last_verified_at: '2026-12-28T06:00:00.000Z',
            status: 'active',
            verified_browser_count: 1,
            verified_device_count: 1,
            is_legacy: false,
          },
        ],
      },
    };
    const recordWrapMeta = JSON.stringify({
      v: 2,
      scheme: 'passkey-prf-v1',
      dek_nonce: 'nonce-1',
      wrapped_dek: 'dek-1',
      record_meta: { kind: 'static' },
      copies: [{ kind: 'passkey', cred_id: 'cred-1' }],
    });

    const runFreshPath = async (kind: 'reveal' | 'approve' | 'sign' | 'unlock') => {
      vi.resetModules();
      const { useProtectedVault: freshHook } = await import('./useProtectedVault');
      let verifiedSettled = false;
      const getVaultSettings = vi.fn().mockResolvedValue(singleKeySettings);
      const recordVaultPasskeyVerified = vi.fn().mockImplementation(async () => {
        await new Promise((r) => setTimeout(r, 15));
        verifiedSettled = true;
        return { ok: true };
      });
      Object.assign(api, { getVaultSettings, recordVaultPasskeyVerified });
      api.getVaultVmk.mockResolvedValue({ ok: true, exists: true, wrap_meta: WRAP_META });
      sandbox.status.mockResolvedValue({ ok: true, state: 'unlocked', expiresAt: Date.now() + 60_000 });

      const { result } = renderHook(() => freshHook());
      if (kind === 'reveal') {
        sandbox.reveal.mockResolvedValueOnce({
          completed: true,
          copyIndex: 0,
          rootUnlockProof: proof,
          rootSha256: rootSha,
        });
        await act(async () => {
          await result.current.revealProtectedSecret(
            [
              {
                material: { name: 'STRIPE_LIVE_KEY', envelope: { ciphertext: 'ct', nonce: 'n', wrap_meta: recordWrapMeta } },
                context: {} as never,
              },
            ],
            'Secret',
          );
        });
      } else if (kind === 'approve') {
        sandbox.approveRelease.mockResolvedValueOnce({
          blindBoxes: [{ ciphertext: 'bb', nonce: 'n', ephemeralPublicKey: 'pk' } as never],
          copyIndex: 0,
          rootUnlockProof: proof,
          rootSha256: rootSha,
        });
        await act(async () => {
          await result.current.approveProtectedRelease([
            {
              material: { name: 'STRIPE_LIVE_KEY', envelope: { ciphertext: 'ct', nonce: 'n', wrap_meta: recordWrapMeta } },
              context: {} as never,
            },
          ]);
        });
      } else if (kind === 'sign') {
        sandbox.sign.mockResolvedValueOnce({
          signature: '0xsig',
          recovery_id: 1,
          copyIndex: 0,
          rootUnlockProof: proof,
          rootSha256: rootSha,
        });
        await act(async () => {
          await result.current.signProtectedRequest(
            { name: 'SIGN_KEY', envelope: { ciphertext: 'ct', nonce: 'n', wrap_meta: recordWrapMeta } },
            {},
            'secp256k1',
            {} as never,
          );
        });
      } else {
        // unlockPasskey requires a known root first (as done by Settings `openNow` -> `refresh()`).
        await act(async () => {
          await result.current.refresh();
        });
        sandbox.unlock.mockResolvedValueOnce({
          state: 'unlocked',
          wrapMeta: WRAP_META,
          expiresAt: Date.now() + 60_000,
          copyIndex: 0,
          rootUnlockProof: proof,
          rootSha256: rootSha,
        });
        await act(async () => {
          await result.current.unlockPasskey();
        });
      }

      // Must ALREADY have settled BEFORE the op promise resolved (no background race).
      expect(verifiedSettled).toBe(true);
      expect(recordVaultPasskeyVerified).toHaveBeenCalledTimes(1);
      expect(recordVaultPasskeyVerified).toHaveBeenCalledWith(
        expect.objectContaining({
          factor_id: 'vaf_remaining',
          rollback_clear_proof: proof,
          root_sha256: rootSha,
        }),
      );
      delete (api as Record<string, unknown>).getVaultSettings;
      delete (api as Record<string, unknown>).recordVaultPasskeyVerified;
    };

    expect(useProtectedVault).toBeTypeOf('function');
    await runFreshPath('reveal');
    await runFreshPath('approve');
    await runFreshPath('sign');
    await runFreshPath('unlock');
  });

  it('keeps rootEpoch and activeProtectedRootEpoch synced across duplicate applyPasskeyChangedState calls', async () => {
    const { applyPasskeyChangedState, useProtectedVault } = await import('./useProtectedVault');
    const proof = 'f'.repeat(64);
    const rootSha = '1'.repeat(64);
    const getVaultSettings = vi.fn().mockResolvedValue({
      ok: true,
      passkey: {
        configured: true,
        protected_count: 1,
        key_count: 1,
        is_owner: true,
        can_reset: false,
        revoke_rollback_pending: true,
        keys: [
          {
            id: 'vaf_after_revoke',
            provider_id: '1password',
            independence: 'verified',
            created_at: '2026-12-28T06:00:00.000Z',
            last_verified_at: null,
            status: 'active',
            verified_browser_count: 1,
            verified_device_count: 1,
            is_legacy: false,
          },
        ],
      },
    });
    const recordVaultPasskeyVerified = vi.fn().mockResolvedValue({ ok: true });
    Object.assign(api, { getVaultSettings, recordVaultPasskeyVerified });
    api.getVaultVmk.mockResolvedValue({ ok: true, exists: true, wrap_meta: NEW_WRAP_META });

    const { result } = renderHook(() => useProtectedVault());
    // Applying the same committed root twice (e.g. VaultsPage banner + Settings handoff) must NOT desync epochs.
    act(() => {
      applyPasskeyChangedState(NEW_WRAP_META);
      applyPasskeyChangedState(NEW_WRAP_META);
    });

    sandbox.reveal.mockResolvedValueOnce({
      completed: true,
      copyIndex: 0,
      rootUnlockProof: proof,
      rootSha256: rootSha,
    });
    await act(async () => {
      await result.current.revealProtectedSecret(
        [
          {
            material: { name: 'STRIPE_LIVE_KEY', envelope: { ciphertext: 'ct', nonce: 'n', wrap_meta: NEW_WRAP_META } },
            context: {} as never,
          },
        ],
        'Secret',
      );
    });

    expect(recordVaultPasskeyVerified).toHaveBeenCalledTimes(1);
    expect(recordVaultPasskeyVerified).toHaveBeenCalledWith(
      expect.objectContaining({
        factor_id: 'vaf_after_revoke',
        rollback_clear_proof: proof,
        root_sha256: rootSha,
      }),
    );

    delete (api as Record<string, unknown>).getVaultSettings;
    delete (api as Record<string, unknown>).recordVaultPasskeyVerified;
  });

  it('still discards stale rollback_clear_proof when a concurrent root rotation happens during reveal, approve, or sign', async () => {
    const proof = '2'.repeat(64);
    const rootSha = '3'.repeat(64);
    const runConcurrentRotation = async (kind: 'reveal' | 'approve' | 'sign') => {
      vi.resetModules();
      const { applyPasskeyChangedState, getProtectedVaultWrapMeta, useProtectedVault } = await import('./useProtectedVault');
      const getVaultSettings = vi.fn().mockResolvedValue({
        ok: true,
        passkey: {
          configured: true,
          protected_count: 1,
          key_count: 1,
          is_owner: true,
          can_reset: false,
          keys: [
            {
              id: 'vaf_rotated',
              provider_id: '1password',
              independence: 'verified',
              created_at: '2026-12-28T06:00:00.000Z',
              last_verified_at: null,
              status: 'active',
              verified_browser_count: 1,
              verified_device_count: 1,
              is_legacy: false,
            },
          ],
        },
      });
      const recordVaultPasskeyVerified = vi.fn().mockResolvedValue({ ok: true });
      Object.assign(api, { getVaultSettings, recordVaultPasskeyVerified });
      api.getVaultVmk.mockResolvedValue({ ok: true, exists: true, wrap_meta: WRAP_META });

      let resolveOp!: (value: unknown) => void;
      const opPromise = new Promise((resolve) => {
        resolveOp = resolve;
      });
      const { result } = renderHook(() => useProtectedVault());

      let pending!: Promise<unknown>;
      if (kind === 'reveal') {
        sandbox.reveal.mockReturnValueOnce(opPromise);
        pending = result.current.revealProtectedSecret(
          [
            {
              material: { name: 'STRIPE_LIVE_KEY', envelope: { ciphertext: 'ct', nonce: 'n', wrap_meta: WRAP_META } },
              context: {} as never,
            },
          ],
          'Secret',
        );
      } else if (kind === 'approve') {
        sandbox.approveRelease.mockReturnValueOnce(opPromise);
        pending = result.current.approveProtectedRelease([
          {
            material: { name: 'STRIPE_LIVE_KEY', envelope: { ciphertext: 'ct', nonce: 'n', wrap_meta: WRAP_META } },
            context: {} as never,
          },
        ]);
      } else {
        sandbox.sign.mockReturnValueOnce(opPromise);
        pending = result.current.signProtectedRequest(
          { name: 'SIGN_KEY', envelope: { ciphertext: 'ct', nonce: 'n', wrap_meta: WRAP_META } },
          {},
          'secp256k1',
          {} as never,
        );
      }

      // Concurrent root rotation while the op is still in flight.
      act(() => applyPasskeyChangedState(NEW_WRAP_META));

      resolveOp(
        kind === 'reveal'
          ? { completed: true, copyIndex: 0, rootUnlockProof: proof, rootSha256: rootSha }
          : kind === 'approve'
            ? {
                blindBoxes: [{ ciphertext: 'bb', nonce: 'n', ephemeralPublicKey: 'pk' }],
                copyIndex: 0,
                rootUnlockProof: proof,
                rootSha256: rootSha,
              }
            : { signature: '0xsig', recovery_id: 1, copyIndex: 0, rootUnlockProof: proof, rootSha256: rootSha },
      );

      await act(async () => {
        await pending;
      });
      await new Promise((r) => setTimeout(r, 15));

      expect(recordVaultPasskeyVerified).not.toHaveBeenCalled();
      // The concurrent rotated root must NOT be clobbered back to WRAP_META by finally -> syncProtectedOperationStatus.
      expect(getProtectedVaultWrapMeta()).toBe(NEW_WRAP_META);

      delete (api as Record<string, unknown>).getVaultSettings;
      delete (api as Record<string, unknown>).recordVaultPasskeyVerified;
    };

    await runConcurrentRotation('reveal');
    await runConcurrentRotation('approve');
    await runConcurrentRotation('sign');
  });

  it('never rejects reveal, unlock, approveRelease, or sign when recordVaultPasskeyVerified fails', async () => {
    const { useProtectedVault } = await import('./useProtectedVault');
    const proof = '4'.repeat(64);
    const rootSha = '5'.repeat(64);
    const getVaultSettings = vi.fn().mockResolvedValue({
      ok: true,
      passkey: {
        configured: true,
        protected_count: 1,
        key_count: 1,
        is_owner: true,
        can_reset: false,
        keys: [
          {
            id: 'vaf_only',
            provider_id: 'apple_passwords',
            independence: 'verified',
            created_at: '2026-12-27T06:00:00.000Z',
            last_verified_at: null,
            status: 'active',
            verified_browser_count: 1,
            verified_device_count: 1,
            is_legacy: false,
          },
        ],
      },
    });
    const recordVaultPasskeyVerified = vi.fn().mockRejectedValue(new Error('network_down'));
    Object.assign(api, { getVaultSettings, recordVaultPasskeyVerified });
    api.getVaultVmk.mockResolvedValue({ ok: true, exists: true, wrap_meta: WRAP_META });

    const { result } = renderHook(() => useProtectedVault());

    sandbox.reveal.mockResolvedValueOnce({ completed: true, copyIndex: 0, rootUnlockProof: proof, rootSha256: rootSha });
    await expect(
      result.current.revealProtectedSecret(
        [
          {
            material: { name: 'STRIPE_LIVE_KEY', envelope: { ciphertext: 'ct', nonce: 'n', wrap_meta: WRAP_META } },
            context: {} as never,
          },
        ],
        'Secret',
      ),
    ).resolves.toEqual({ completed: true });

    sandbox.approveRelease.mockResolvedValueOnce({
      blindBoxes: [{ ciphertext: 'bb', nonce: 'n', ephemeralPublicKey: 'pk' } as never],
      copyIndex: 0,
      rootUnlockProof: proof,
      rootSha256: rootSha,
    });
    await expect(
      result.current.approveProtectedRelease([
        {
          material: { name: 'STRIPE_LIVE_KEY', envelope: { ciphertext: 'ct', nonce: 'n', wrap_meta: WRAP_META } },
          context: {} as never,
        },
      ]),
    ).resolves.toHaveLength(1);

    sandbox.sign.mockResolvedValueOnce({
      signature: '0xsig',
      recovery_id: 1,
      copyIndex: 0,
      rootUnlockProof: proof,
      rootSha256: rootSha,
    });
    await expect(
      result.current.signProtectedRequest(
        { name: 'SIGN_KEY', envelope: { ciphertext: 'ct', nonce: 'n', wrap_meta: WRAP_META } },
        {},
        'secp256k1',
        {} as never,
      ),
    ).resolves.toEqual({ signature: '0xsig', recovery_id: 1 });

    sandbox.unlock.mockResolvedValueOnce({
      state: 'unlocked',
      wrapMeta: WRAP_META,
      expiresAt: Date.now() + 60_000,
      copyIndex: 0,
      rootUnlockProof: proof,
      rootSha256: rootSha,
    });
    await expect(result.current.unlockPasskey()).resolves.toBeUndefined();
    expect(recordVaultPasskeyVerified).toHaveBeenCalledTimes(4);

    delete (api as Record<string, unknown>).getVaultSettings;
    delete (api as Record<string, unknown>).recordVaultPasskeyVerified;
  });

  it('bounds the rollback_clear_proof telemetry wait so a stalled HTTP request never blocks delivery', async () => {
    vi.useFakeTimers();
    try {
      const { useProtectedVault } = await import('./useProtectedVault');
      const proof = '6'.repeat(64);
      const rootSha = '7'.repeat(64);
      const getVaultSettings = vi.fn().mockResolvedValue({
        ok: true,
        passkey: {
          configured: true,
          protected_count: 1,
          key_count: 1,
          is_owner: true,
          can_reset: false,
          keys: [
            {
              id: 'vaf_only',
              provider_id: 'apple_passwords',
              independence: 'verified',
              created_at: '2026-12-27T06:00:00.000Z',
              last_verified_at: null,
              status: 'active',
              verified_browser_count: 1,
              verified_device_count: 1,
              is_legacy: false,
            },
          ],
        },
      });
      // Stalled verification POST that never resolves.
      const recordVaultPasskeyVerified = vi.fn(() => new Promise(() => {}));
      Object.assign(api, { getVaultSettings, recordVaultPasskeyVerified });
      api.getVaultVmk.mockResolvedValue({ ok: true, exists: true, wrap_meta: WRAP_META });

      const { result } = renderHook(() => useProtectedVault());

      sandbox.approveRelease.mockResolvedValueOnce({
        blindBoxes: [{ ciphertext: 'bb', nonce: 'n', ephemeralPublicKey: 'pk' } as never],
        copyIndex: 0,
        rootUnlockProof: proof,
        rootSha256: rootSha,
      });
      const approvePromise = result.current.approveProtectedRelease([
        {
          material: { name: 'STRIPE_LIVE_KEY', envelope: { ciphertext: 'ct', nonce: 'n', wrap_meta: WRAP_META } },
          context: {} as never,
        },
      ]);
      await vi.advanceTimersByTimeAsync(2600);
      await expect(approvePromise).resolves.toHaveLength(1);

      sandbox.unlock.mockResolvedValueOnce({
        state: 'unlocked',
        wrapMeta: WRAP_META,
        expiresAt: Date.now() + 60_000,
        copyIndex: 0,
        rootUnlockProof: proof,
        rootSha256: rootSha,
      });
      const unlockPromise = result.current.unlockPasskey();
      await vi.advanceTimersByTimeAsync(2600);
      await expect(unlockPromise).resolves.toBeUndefined();

      expect(recordVaultPasskeyVerified).toHaveBeenCalledTimes(2);
      delete (api as Record<string, unknown>).getVaultSettings;
      delete (api as Record<string, unknown>).recordVaultPasskeyVerified;
    } finally {
      vi.useRealTimers();
    }
  });
});
