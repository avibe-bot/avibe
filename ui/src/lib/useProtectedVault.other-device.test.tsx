// @vitest-environment jsdom

import { webcrypto } from 'node:crypto';
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react';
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
  getVaultSettings: vi.fn(),
  recordVaultPasskeyVerified: vi.fn(),
  listDependencies: vi.fn(),
  listVaultSecrets: vi.fn(),
  listSkills: vi.fn(),
  createVaultSecret: vi.fn(),
  connectWorkbenchEvents: vi.fn(),
}));

const sandbox = vi.hoisted(() => ({
  active: true,
  lock: vi.fn(async () => ({ ok: true, state: 'locked' })),
  status: vi.fn(async () => ({ ok: true, state: 'unlocked', expiresAt: Date.now() + 60_000 })),
  supports: vi.fn(async () => false),
  setup: vi.fn(),
  unlock: vi.fn(),
  seal: vi.fn(),
  approveRelease: vi.fn(),
  sign: vi.fn(),
  reveal: vi.fn(),
  resetCount: 0,
}));

vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));
vi.mock('@/context/ApiContext', async (original) => ({
  ...await original<typeof import('@/context/ApiContext')>(),
  useApi: () => api,
}));
vi.mock('./vaultSandboxClient', async (original) => ({
  ...await original<typeof import('./vaultSandboxClient')>(),
  getActiveVaultSandboxClient: () => (sandbox.active ? { lock: sandbox.lock } : null),
  getVaultSandboxClient: async () => ({
    status: sandbox.status,
    supports: sandbox.supports,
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

const settingsResponse = (pending: boolean) => ({
  ok: true,
  passkey: {
    configured: true,
    protected_count: 1,
    key_count: 1,
    is_owner: true,
    can_reset: false,
    revoke_rollback_pending: pending,
    keys: [
      {
        id: 'vaf_new',
        provider_id: 'apple_passwords',
        created_at: '2026-12-27T06:00:00.000Z',
        status: 'active',
        is_legacy: false,
      },
    ],
  },
});

const revealItem = (wrap_meta: string) => [
  {
    material: { name: 'KEY', envelope: { ciphertext: 'ct', nonce: 'n', wrap_meta } },
    context: {} as never,
  },
];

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
  api.getVaultSettings.mockReset();
  api.recordVaultPasskeyVerified.mockReset();
  api.listDependencies.mockReset().mockResolvedValue({ ok: true, deps: [{ id: 'avault', status: 'ready', version: '0.1.6' }] });
  api.listVaultSecrets.mockReset().mockResolvedValue({ secrets: [] });
  api.listSkills.mockReset().mockResolvedValue({ skills: [] });
  api.createVaultSecret.mockReset();
  api.connectWorkbenchEvents.mockReset().mockReturnValue(() => {});
  sandbox.active = true;
  sandbox.resetCount = 0;
  sandbox.lock.mockClear();
  sandbox.status.mockReset().mockResolvedValue({ ok: true, state: 'unlocked', expiresAt: Date.now() + 60_000 });
  sandbox.supports.mockReset().mockResolvedValue(false);
  sandbox.setup.mockReset();
  sandbox.unlock.mockReset();
  sandbox.seal.mockReset();
  sandbox.approveRelease.mockReset();
  sandbox.sign.mockReset();
  sandbox.reveal.mockReset();
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

// The key was changed on ANOTHER device (so no BroadcastChannel reaches this page).
// This page still holds the old root in memory when it opens a record of the new root.
describe('a page that stayed open while the key was changed elsewhere', () => {
  it('ends up on the root it has just opened, sends rollback_clear_proof, and seals the next secret under that root', async () => {
    const { useProtectedVault } = await import('./useProtectedVault');
    const proof = 'd'.repeat(64);
    const rootSha = 'e'.repeat(64);
    api.getVaultSettings.mockResolvedValue(settingsResponse(true));
    api.recordVaultPasskeyVerified.mockResolvedValue({ ok: true });
    const { result } = renderHook(() => useProtectedVault());
    await act(async () => {
      await result.current.refresh();
    });

    // Another device rotated/revoked the vault root to NEW_WRAP_META; no broadcast reached this tab.
    api.getVaultVmk.mockResolvedValue({ ok: true, exists: true, wrap_meta: NEW_WRAP_META });
    sandbox.reveal.mockResolvedValue({
      completed: true,
      copyIndex: 0,
      rootUnlockProof: proof,
      rootSha256: rootSha,
    });
    sandbox.seal.mockResolvedValue({ ciphertext: 'c', nonce: 'n', wrap_meta: NEW_WRAP_META });

    for (let i = 0; i < 3; i += 1) {
      await act(async () => {
        await result.current.revealProtectedSecret(revealItem(NEW_WRAP_META), 'Secret');
        await new Promise((r) => setTimeout(r, 30));
      });
    }

    expect(api.recordVaultPasskeyVerified).toHaveBeenCalledTimes(3);
    expect(api.recordVaultPasskeyVerified).toHaveBeenCalledWith(
      expect.objectContaining({
        factor_id: 'vaf_new',
        rollback_clear_proof: proof,
        root_sha256: rootSha,
      }),
    );

    await act(async () => {
      await result.current.sealValue('NEW_KEY', 'static', { valueRef: { current: 'v' }, clear: () => {} });
    });
    expect(sandbox.seal).toHaveBeenCalledTimes(1);
    expect(sandbox.seal).toHaveBeenCalledWith(expect.objectContaining({ wrapMeta: NEW_WRAP_META }));
  });

  it('already open: a record of the changed root that needs no new touch still moves the page to the new root', async () => {
    const { useProtectedVault } = await import('./useProtectedVault');
    api.getVaultSettings.mockResolvedValue(settingsResponse(false));
    const { result } = renderHook(() => useProtectedVault());
    await act(async () => {
      await result.current.refresh();
    });

    sandbox.reveal.mockResolvedValue({ completed: true });
    sandbox.seal.mockResolvedValue({ ciphertext: 'c', nonce: 'n', wrap_meta: TWO_COPY_WRAP_META });

    await act(async () => {
      await result.current.revealProtectedSecret(revealItem(TWO_COPY_WRAP_META), 'Secret');
      await new Promise((r) => setTimeout(r, 30));
    });

    await act(async () => {
      await result.current.sealValue('NEW_KEY', 'static', { valueRef: { current: 'v' }, clear: () => {} });
    });
    expect(sandbox.seal).toHaveBeenCalledTimes(1);
    expect(sandbox.seal).toHaveBeenCalledWith(expect.objectContaining({ wrapMeta: TWO_COPY_WRAP_META }));
  });

  it('control: a root learned WHILE the operation runs is newer, stays, and suppresses stale verified proof', async () => {
    const { useProtectedVault } = await import('./useProtectedVault');
    api.getVaultSettings.mockResolvedValue(settingsResponse(true));
    api.recordVaultPasskeyVerified.mockResolvedValue({ ok: true });
    const { result } = renderHook(() => useProtectedVault());
    await act(async () => {
      await result.current.refresh();
    });

    let finish: (v: unknown) => void = () => undefined;
    sandbox.reveal.mockImplementation(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    sandbox.seal.mockResolvedValue({ ciphertext: 'c', nonce: 'n', wrap_meta: NEW_WRAP_META });

    let done: Promise<unknown> = Promise.resolve();
    await act(async () => {
      done = result.current.revealProtectedSecret(revealItem(WRAP_META), 'Secret');
      await new Promise((r) => setTimeout(r, 10));
    });

    api.getVaultVmk.mockResolvedValue({ ok: true, exists: true, wrap_meta: NEW_WRAP_META });
    await act(async () => {
      await result.current.discardAndRefresh();
    });

    await act(async () => {
      finish({ completed: true, copyIndex: 0, rootUnlockProof: 'd'.repeat(64), rootSha256: 'e'.repeat(64) });
      await done;
      await new Promise((r) => setTimeout(r, 30));
    });

    expect(api.recordVaultPasskeyVerified).not.toHaveBeenCalled();

    await act(async () => {
      await result.current.sealValue('NEW_KEY', 'static', { valueRef: { current: 'v' }, clear: () => {} });
    });
    expect(sandbox.seal).toHaveBeenCalledTimes(1);
    expect(sandbox.seal).toHaveBeenCalledWith(expect.objectContaining({ wrapMeta: NEW_WRAP_META }));
  });

  it('re-binds the live sandbox via lock() + status(newRoot) before cross-device reveal, approve, and sign without resetting the client', async () => {
    const proof = 'a'.repeat(64);
    const rootSha = 'b'.repeat(64);

    const runOp = async (kind: 'reveal' | 'approve' | 'sign') => {
      vi.resetModules();
      sandbox.resetCount = 0;
      sandbox.lock.mockClear();
      sandbox.status.mockReset();
      sandbox.reveal.mockReset();
      sandbox.approveRelease.mockReset();
      sandbox.sign.mockReset();
      api.getVaultVmk.mockReset().mockResolvedValue({ ok: true, exists: true, wrap_meta: WRAP_META });
      api.getVaultSettings.mockReset().mockResolvedValue(settingsResponse(true));
      api.recordVaultPasskeyVerified.mockReset().mockResolvedValue({ ok: true });

      const { useProtectedVault } = await import('./useProtectedVault');
      const { result } = renderHook(() => useProtectedVault());
      sandbox.status.mockResolvedValue({ ok: true, state: 'unlocked', expiresAt: Date.now() + 60_000 });
      await act(async () => {
        await result.current.refresh();
      });

      // Now track the exact RPC sequence once Device B has rotated to NEW_WRAP_META.
      const order: string[] = [];
      api.getVaultVmk.mockResolvedValue({ ok: true, exists: true, wrap_meta: NEW_WRAP_META });
      sandbox.lock.mockImplementation(async () => {
        order.push('lock');
        return { ok: true, state: 'locked' };
      });
      sandbox.status.mockImplementation(async (meta: string) => {
        order.push(`status:${meta === NEW_WRAP_META ? 'new' : 'other'}`);
        return { ok: true, state: 'locked' };
      });

      if (kind === 'reveal') {
        sandbox.reveal.mockImplementation(async () => {
          order.push('reveal');
          return { completed: true, copyIndex: 0, rootUnlockProof: proof, rootSha256: rootSha };
        });
        await act(async () => {
          await result.current.revealProtectedSecret(revealItem(NEW_WRAP_META), 'Secret', 'auth-win');
        });
      } else if (kind === 'approve') {
        sandbox.approveRelease.mockImplementation(async () => {
          order.push('approve');
          return {
            blindBoxes: [{ ciphertext: 'bb', nonce: 'n', ephemeralPublicKey: 'pk' }],
            copyIndex: 0,
            rootUnlockProof: proof,
            rootSha256: rootSha,
          };
        });
        await act(async () => {
          await result.current.approveProtectedRelease(revealItem(NEW_WRAP_META), 'auth-win');
        });
      } else {
        sandbox.sign.mockImplementation(async () => {
          order.push('sign');
          return { signature: '0xsig', recovery_id: 1, copyIndex: 0, rootUnlockProof: proof, rootSha256: rootSha };
        });
        await act(async () => {
          await result.current.signProtectedRequest(
            { name: 'SIGN_KEY', envelope: { ciphertext: 'ct', nonce: 'n', wrap_meta: NEW_WRAP_META } },
            {},
            'secp256k1',
            {} as never,
            'auth-win',
          );
        });
      }

      // lock() -> status(NEW_WRAP_META) MUST precede the op, and resetVaultSandboxClient MUST NOT run
      // (so any pre-opened authorizationWindow stays alive).
      expect(order.slice(0, 3)).toEqual(['lock', 'status:new', kind]);
      expect(sandbox.resetCount).toBe(0);
      expect(api.recordVaultPasskeyVerified).toHaveBeenCalledTimes(1);
    };

    await runOp('reveal');
    await runOp('approve');
    await runOp('sign');
  });

  it('does not call sandbox.lock() on same-root reveal so a cached unlocked VMK stays intact', async () => {
    const { useProtectedVault } = await import('./useProtectedVault');
    api.getVaultSettings.mockResolvedValue(settingsResponse(false));
    const { result } = renderHook(() => useProtectedVault());
    await act(async () => {
      await result.current.refresh();
    });
    sandbox.lock.mockClear();
    sandbox.reveal.mockResolvedValueOnce({ completed: true });

    await act(async () => {
      await result.current.revealProtectedSecret(revealItem(WRAP_META), 'Secret');
    });

    expect(sandbox.lock).not.toHaveBeenCalled();
    expect(sandbox.resetCount).toBe(0);
  });

  it('forced refresh rediscovers uncached root even while unlocked so Open it now unlocks the cross-device root and clears rollback', async () => {
    const { useProtectedVault } = await import('./useProtectedVault');
    const proof = 'c'.repeat(64);
    const rootSha = 'd'.repeat(64);
    api.getVaultSettings.mockResolvedValue(settingsResponse(true));
    api.recordVaultPasskeyVerified.mockResolvedValue({ ok: true });

    const { result } = renderHook(() => useProtectedVault());
    // Tab starts already unlocked on the old root (WRAP_META).
    await act(async () => {
      await result.current.refresh();
    });
    expect(result.current.status).toBe('unlocked');

    // Another device revokes to NEW_WRAP_META; forced refresh bypasses the unlocked short-circuit
    // and fetches getVaultVmk({ cache: false }), drops the stale sandbox client, and adopts NEW_WRAP_META.
    api.getVaultVmk.mockResolvedValue({ ok: true, exists: true, wrap_meta: NEW_WRAP_META });
    sandbox.status.mockResolvedValueOnce({ ok: true, state: 'locked' });
    sandbox.unlock.mockResolvedValueOnce({
      state: 'unlocked',
      wrapMeta: NEW_WRAP_META,
      expiresAt: Date.now() + 60_000,
      copyIndex: 0,
      rootUnlockProof: proof,
      rootSha256: rootSha,
    });

    await act(async () => {
      await result.current.refresh({ force: true, throwOnError: true });
      await result.current.unlockPasskey();
    });

    expect(api.getVaultVmk).toHaveBeenCalledWith({ cache: false });
    expect(sandbox.resetCount).toBe(1);
    expect(sandbox.unlock).toHaveBeenCalledWith(expect.objectContaining({ wrapMeta: NEW_WRAP_META }));
    expect(api.recordVaultPasskeyVerified).toHaveBeenCalledTimes(1);
    expect(api.recordVaultPasskeyVerified).toHaveBeenCalledWith(
      expect.objectContaining({
        factor_id: 'vaf_new',
        rollback_clear_proof: proof,
        root_sha256: rootSha,
      }),
    );

    // If forced refresh fails even when a root was previously cached, throwOnError rejects instead
    // of silently letting unlockPasskey run against a stale cached root.
    api.getVaultVmk.mockRejectedValueOnce(new Error('offline'));
    await expect(
      result.current.refresh({ force: true, throwOnError: true }),
    ).rejects.toThrow('offline');
  });

  it('recovers cleanly through VaultSecretForm when an already-open stale card reverts the tab to an old root and the next save hits 409 vault_already_initialized', async () => {
    const { getProtectedVaultWrapMeta, useProtectedVault } = await import('./useProtectedVault');
    const { VaultSecretForm } = await import('@/components/ui/vault-secret-form');

    api.getVaultVmk.mockResolvedValue({ ok: true, exists: true, wrap_meta: NEW_WRAP_META });
    api.getVaultSettings.mockResolvedValue(settingsResponse(false));
    api.recordVaultPasskeyVerified.mockResolvedValue({ ok: true });

    const { result } = renderHook(() => useProtectedVault());
    // 1. Tab starts on the current durable root (NEW_WRAP_META).
    await act(async () => {
      await result.current.refresh();
    });
    expect(getProtectedVaultWrapMeta()).toBe(NEW_WRAP_META);

    // 2. A stale card that was already open before rotation still carries WRAP_META (old root) and runs.
    sandbox.reveal.mockResolvedValueOnce({
      completed: true,
      copyIndex: 0,
      rootUnlockProof: 'f'.repeat(64),
      rootSha256: 'e'.repeat(64),
    });
    await act(async () => {
      await result.current.revealProtectedSecret(revealItem(WRAP_META), 'Secret');
      await new Promise((r) => setTimeout(r, 30));
    });
    // Server live VMK is still NEW_WRAP_META, so stale verification proof is NOT sent.
    expect(api.recordVaultPasskeyVerified).not.toHaveBeenCalled();
    expect(getProtectedVaultWrapMeta()).toBe(WRAP_META);

    // 3. Render the REAL production VaultSecretForm wired to the real useProtectedVault hook.
    //    First POST returns 409 vault_already_initialized; second POST succeeds.
    api.createVaultSecret
      .mockResolvedValueOnce({ ok: false, code: 'vault_already_initialized' })
      .mockResolvedValueOnce({ ok: true });
    sandbox.seal.mockImplementation(async (req: { wrapMeta: string }) => ({
      envelope: { ciphertext: 'ct', nonce: 'n', wrap_meta: req.wrapMeta },
      establishingVmk: false,
    }));
    // When VaultSecretForm's 409 handler invokes discardAndRefresh, discovery queries status on NEW_WRAP_META.
    sandbox.status.mockResolvedValueOnce({ ok: true, state: 'locked' });

    const onCreated = vi.fn();
    render(
      <VaultSecretForm
        fixedName="RECOVERED_KEY"
        defaultProtection="protected"
        onCancel={vi.fn()}
        onCreated={onCreated}
      />,
    );

    const valueInput = screen.getByPlaceholderText('vaults.dialog.valuePlaceholder');
    fireEvent.change(valueInput, { target: { value: 'secret-1' } });
    fireEvent.click(screen.getByRole('button', { name: 'vaults.request.saveAndWake' }));

    // 4. Production VaultSecretForm seals under WRAP_META, receives vault_already_initialized,
    //    runs discardAndRefresh(sealed.wrap_meta), adopts live NEW_WRAP_META (locked), and surfaces alreadyInitialized.
    await waitFor(() => {
      expect(api.createVaultSecret).toHaveBeenCalledTimes(1);
      expect(getProtectedVaultWrapMeta()).toBe(NEW_WRAP_META);
      expect(result.current.status).toBe('locked');
    });
    expect(api.createVaultSecret).toHaveBeenNthCalledWith(
      1,
      expect.objectContaining({
        name: 'RECOVERED_KEY',
        sealed: expect.objectContaining({ wrap_meta: WRAP_META }),
      }),
      { handleError: false },
    );
    expect(screen.getByText('vaults.protectedUnlock.errors.alreadyInitialized')).toBeTruthy();
    expect(onCreated).not.toHaveBeenCalled();

    // 5. User unlocks under NEW_WRAP_META and retries submit -> seals under NEW_WRAP_META and succeeds.
    sandbox.unlock.mockResolvedValueOnce({
      state: 'unlocked',
      wrapMeta: NEW_WRAP_META,
      expiresAt: Date.now() + 60_000,
      copyIndex: 0,
    });
    await act(async () => {
      await result.current.unlockPasskey();
    });
    expect(sandbox.unlock).toHaveBeenCalledWith(expect.objectContaining({ wrapMeta: NEW_WRAP_META }));

    const retryInput = screen.getByPlaceholderText('vaults.dialog.valuePlaceholder');
    fireEvent.change(retryInput, { target: { value: 'secret-1' } });
    fireEvent.click(screen.getByRole('button', { name: 'vaults.request.saveAndWake' }));

    await waitFor(() => {
      expect(api.createVaultSecret).toHaveBeenCalledTimes(2);
      expect(onCreated).toHaveBeenCalledWith('RECOVERED_KEY', 'created');
    });
    expect(api.createVaultSecret).toHaveBeenNthCalledWith(
      2,
      expect.objectContaining({
        name: 'RECOVERED_KEY',
        sealed: expect.objectContaining({ wrap_meta: NEW_WRAP_META }),
      }),
      { handleError: false },
    );
  });
});
