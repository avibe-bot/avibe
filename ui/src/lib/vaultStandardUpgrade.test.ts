import { describe, expect, it, vi } from 'vitest';

import {
  upgradeStandardSecret,
  type StandardUpgradeContext,
  type StandardUpgradeSealedItem,
  type StandardUpgradeSessionBegin,
} from './vaultStandardUpgrade';

const PUBKEY = '2J47rXlDfb7Z+ENBgwT0YP8Fx/6B/kqVd6gEy5Nn/2Y=';
const PUBKEY_SHA = 'a'.repeat(64);
const CRED_B64 = 'AQIDBAUGBwg=';
const WRAP_META = JSON.stringify({ v: 1, copies: [{ kind: 'passkey' }] });

function makeContext(overrides: Partial<StandardUpgradeContext> = {}): StandardUpgradeContext {
  return {
    v: 1,
    purpose: 'vault-standard-upgrade',
    challengeId: 'vop_up_1',
    nonce: 'BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB=',
    expiresAt: '2026-12-14T12:02:00.000Z',
    rpId: 'sandbox.avibe.bot',
    origin: 'https://sandbox.avibe.bot',
    target: {
      secretId: 'vlt_1',
      name: 'ACME_PROD',
      fields: ['password', 'totp'],
    },
    recipientPublicKeySha256: PUBKEY_SHA,
    factors: [{ factorId: 'vf_owner', credentialId: CRED_B64 }],
    ...overrides,
  };
}

function makeAssertion() {
  return {
    id: 'AQIDBAUGBwg',
    rawId: CRED_B64,
    type: 'public-key' as const,
    response: {
      clientDataJSON: 'eyJ0eXBlIjoid2ViYXV0aG4uZ2V0In0=',
      authenticatorData: 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA==',
      signature: 'AA==',
      userHandle: null,
    },
  };
}

describe('upgradeStandardSecret orchestrator', () => {
  it('completes end-to-end without plaintext ever entering parent API payloads', async () => {
    const session: StandardUpgradeSessionBegin = {
      upgradeSessionId: 'up_session_123456',
      recipientPublicKey: PUBKEY,
      recipientPublicKeySha256: PUBKEY_SHA,
    };
    const context = makeContext();
    const envelopes: StandardUpgradeSealedItem[] = [
      { field: 'password', name: 'ACME_PROD', envelope: { ciphertext: 'cDE=', nonce: 'bjE=', wrap_meta: WRAP_META } },
      { field: 'totp', name: 'ACME_PROD.totp', envelope: { ciphertext: 'cDI=', nonce: 'bjI=', wrap_meta: WRAP_META } },
    ];

    const sandbox = {
      beginStandardUpgrade: vi.fn().mockResolvedValue(session),
      authorizeStandardUpgrade: vi.fn().mockResolvedValue({ challengeId: context.challengeId, assertion: makeAssertion() }),
      completeStandardUpgrade: vi.fn().mockResolvedValue({ envelopes }),
      cancelStandardUpgrade: vi.fn().mockResolvedValue(undefined),
    };
    const api = {
      createVaultStandardUpgradeChallenge: vi.fn().mockResolvedValue({ ok: true, context, wrap_meta: WRAP_META }),
      reboxVaultStandardUpgrade: vi.fn().mockResolvedValue({
        ok: true,
        request_id: context.challengeId,
        secret: 'ACME_PROD',
        default_field: 'password',
        wrap_meta: WRAP_META,
        commit_token: 'vuc_tok.secret',
        items: [
          { field: 'password', name: 'ACME_PROD', blind_box: { scheme: 'hpke-x25519-sha256-aes256gcm-v1', enc: 'AA==', ciphertext: 'BB==' } },
          { field: 'totp', name: 'ACME_PROD.totp', blind_box: { scheme: 'hpke-x25519-sha256-aes256gcm-v1', enc: 'AA==', ciphertext: 'CC==' } },
        ],
      }),
      commitVaultStandardUpgrade: vi.fn().mockResolvedValue({
        ok: true,
        verified_standard_removed: true,
        secret: { name: 'ACME_PROD', protection: 'protected', kind: 'static', tags: ['prod'], fields: ['password', 'totp'], field_types: { totp: 'totp' } },
      }),
    };

    const outcome = await upgradeStandardSecret(api, async () => sandbox, 'ACME_PROD', 'win_1');
    expect(outcome.ok).toBe(true);
    if (outcome.ok) {
      expect(outcome.secret.protection).toBe('protected');
      expect(outcome.verifiedStandardRemoved).toBe(true);
    }
    expect(sandbox.authorizeStandardUpgrade).toHaveBeenCalledWith(
      { upgradeSessionId: session.upgradeSessionId, context, wrapMeta: WRAP_META },
      'win_1',
    );
    expect(api.commitVaultStandardUpgrade).toHaveBeenCalledWith('ACME_PROD', {
      commit_token: 'vuc_tok.secret',
      recipient_public_key_sha256: PUBKEY_SHA,
      envelopes,
    });
    expect(sandbox.cancelStandardUpgrade).not.toHaveBeenCalled();
  });

  it('cancels sandbox session on recipientPublicKeySha256 mismatch, cancellation, or self-verify failure', async () => {
    const session: StandardUpgradeSessionBegin = {
      upgradeSessionId: 'up_session_abort',
      recipientPublicKey: PUBKEY,
      recipientPublicKeySha256: PUBKEY_SHA,
    };
    const sandbox = {
      beginStandardUpgrade: vi.fn().mockResolvedValue(session),
      authorizeStandardUpgrade: vi.fn(),
      completeStandardUpgrade: vi.fn(),
      cancelStandardUpgrade: vi.fn().mockResolvedValue(undefined),
    };
    const api = {
      createVaultStandardUpgradeChallenge: vi.fn().mockResolvedValue({
        ok: true,
        context: makeContext({ recipientPublicKeySha256: 'b'.repeat(64) }),
        wrap_meta: WRAP_META,
      }),
      reboxVaultStandardUpgrade: vi.fn(),
      commitVaultStandardUpgrade: vi.fn(),
    };

    const mismatch = await upgradeStandardSecret(api, async () => sandbox, 'ACME_PROD', 'win_1');
    expect(mismatch).toEqual({ ok: false, reason: 'failed' });
    expect(sandbox.authorizeStandardUpgrade).not.toHaveBeenCalled();
    expect(sandbox.cancelStandardUpgrade).toHaveBeenCalledWith('up_session_abort');

    // Sandbox self-verify failure returns self_verify_failed and cancels cleanly without committing.
    sandbox.cancelStandardUpgrade.mockClear();
    api.createVaultStandardUpgradeChallenge.mockResolvedValue({ ok: true, context: makeContext(), wrap_meta: WRAP_META });
    sandbox.authorizeStandardUpgrade.mockResolvedValue({ challengeId: 'vop_up_1', assertion: makeAssertion() });
    api.reboxVaultStandardUpgrade.mockResolvedValue({
      ok: true,
      request_id: 'vop_up_1',
      secret: 'ACME_PROD',
      default_field: 'password',
      wrap_meta: WRAP_META,
      commit_token: 'vuc_tok.secret',
      items: [
        { field: 'password', name: 'ACME_PROD', blind_box: { scheme: 'hpke-x25519-sha256-aes256gcm-v1', enc: 'AA==', ciphertext: 'BB==' } },
        { field: 'totp', name: 'ACME_PROD.totp', blind_box: { scheme: 'hpke-x25519-sha256-aes256gcm-v1', enc: 'AA==', ciphertext: 'CC==' } },
      ],
    });
    sandbox.completeStandardUpgrade.mockRejectedValue(Object.assign(new Error('self verify failed'), { code: 'upgrade_self_verify_failed' }));

    const selfVerifyErr = await upgradeStandardSecret(api, async () => sandbox, 'ACME_PROD', 'win_2');
    expect(selfVerifyErr).toEqual({ ok: false, reason: 'self_verify_failed' });
    expect(api.commitVaultStandardUpgrade).not.toHaveBeenCalled();
    expect(sandbox.cancelStandardUpgrade).toHaveBeenCalledWith('up_session_abort');
  });

  it('surfaces setup_required and sandbox_unavailable cleanly', async () => {
    const unavailableSandbox = {
      beginStandardUpgrade: vi.fn().mockRejectedValue(Object.assign(new Error('old sandbox'), { code: 'standard_upgrade_unavailable' })),
      authorizeStandardUpgrade: vi.fn(),
      completeStandardUpgrade: vi.fn(),
      cancelStandardUpgrade: vi.fn(),
    };
    const api = {
      createVaultStandardUpgradeChallenge: vi.fn(),
      reboxVaultStandardUpgrade: vi.fn(),
      commitVaultStandardUpgrade: vi.fn(),
    };
    const res = await upgradeStandardSecret(api, async () => unavailableSandbox, 'ACME_PROD', 'win_1');
    expect(res).toEqual({ ok: false, reason: 'sandbox_unavailable' });

    const setupSandbox = {
      beginStandardUpgrade: vi.fn().mockResolvedValue({
        upgradeSessionId: 'up_setup_1234',
        recipientPublicKey: PUBKEY,
        recipientPublicKeySha256: PUBKEY_SHA,
      }),
      authorizeStandardUpgrade: vi.fn(),
      completeStandardUpgrade: vi.fn(),
      cancelStandardUpgrade: vi.fn().mockResolvedValue(undefined),
    };
    api.createVaultStandardUpgradeChallenge.mockResolvedValue({
      ok: false,
      code: 'vault_standard_upgrade_setup_required',
      message: 'Set up Passkey first',
    });
    const setupRes = await upgradeStandardSecret(api, async () => setupSandbox, 'ACME_PROD', 'win_2');
    expect(setupRes).toEqual({ ok: false, reason: 'setup_required', message: 'Set up Passkey first' });
    expect(setupSandbox.cancelStandardUpgrade).toHaveBeenCalledWith('up_setup_1234');
  });
});
