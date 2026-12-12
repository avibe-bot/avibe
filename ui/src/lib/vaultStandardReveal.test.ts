import { describe, expect, it, vi } from 'vitest';
import {
  base64ToBytes,
  sealBlindBox,
  standardRevealBlindBoxContext,
} from './vaultCrypto';
import {
  revealStandardSecret,
  type StandardRevealContext,
} from './vaultStandardReveal';

function makeContext(): StandardRevealContext {
  return {
    v: 1,
    purpose: 'vault-standard-reveal',
    challengeId: 'stdrev_test_01',
    origin: 'https://sandbox.avibe.bot',
    rpId: 'sandbox.avibe.bot',
    nonce: 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=',
    expiresAt: '2026-12-12T06:00:00.000Z',
    recipientPublicKeySha256: '1'.repeat(64),
    target: {
      secretId: 'sec_demo',
      name: 'PHONE_PROXY_PASSWORD',
      fields: ['value'],
    },
    factors: [{ factorId: 'fac_owner', credentialId: 'Y3JlZF9vd25lcg==' }],
  };
}

const VALID_ASSERTION = {
  id: 'Y3JlZF9vd25lcg',
  rawId: 'Y3JlZF9vd25lcg==',
  type: 'public-key' as const,
  response: {
    clientDataJSON: 'Y2xpZW50',
    authenticatorData: 'YXV0aA==',
    signature: 'c2ln',
    userHandle: null,
  },
};

describe('revealStandardSecret', () => {
  it('completes challenge -> Passkey assertion -> HPKE decrypt in browser memory', async () => {
    let seenPubkey = '';
    const api = {
      createVaultStandardRevealChallenge: vi.fn(async (_name: string, payload: { recipient_public_key: string }) => {
        seenPubkey = payload.recipient_public_key;
        return { ok: true, context: makeContext() };
      }),
      completeVaultStandardReveal: vi.fn(async (_name: string, payload: { recipient_public_key: string }) => {
        const ctx = await standardRevealBlindBoxContext(
          'stdrev_test_01',
          'PHONE_PROXY_PASSWORD',
          base64ToBytes(payload.recipient_public_key),
        );
        const blind_box = await sealBlindBox('synthetic-proxy-pass', payload.recipient_public_key, ctx);
        return {
          ok: true,
          request_id: 'stdrev_test_01',
          secret: 'PHONE_PROXY_PASSWORD',
          default_field: 'value',
          items: [{ field: 'value', name: 'PHONE_PROXY_PASSWORD', blind_box }],
        };
      }),
    };
    const sandbox = {
      authorizeStandardReveal: vi.fn(async ({ context }: { context: StandardRevealContext }) => ({
        challengeId: context.challengeId,
        assertion: VALID_ASSERTION,
      })),
    };

    const outcome = await revealStandardSecret(api, async () => sandbox, 'PHONE_PROXY_PASSWORD', 'win_1');
    expect(outcome).toEqual({
      ok: true,
      secret: 'PHONE_PROXY_PASSWORD',
      defaultField: 'value',
      items: [{ field: 'value', name: 'PHONE_PROXY_PASSWORD', value: 'synthetic-proxy-pass' }],
    });
    expect(api.createVaultStandardRevealChallenge).toHaveBeenCalledWith('PHONE_PROXY_PASSWORD', {
      recipient_public_key: seenPubkey,
    });
    expect(sandbox.authorizeStandardReveal).toHaveBeenCalledWith(
      { context: makeContext() },
      'win_1',
    );
    expect(api.completeVaultStandardReveal).toHaveBeenCalledWith('PHONE_PROXY_PASSWORD', expect.objectContaining({
      recipient_public_key: seenPubkey,
      authorization: expect.objectContaining({
        kind: 'webauthn',
        challenge_id: 'stdrev_test_01',
        factor_id: 'fac_owner',
      }),
    }));
  });

  it('fails closed with popup_blocked before issuing a challenge when no window is available', async () => {
    const api = {
      createVaultStandardRevealChallenge: vi.fn(),
      completeVaultStandardReveal: vi.fn(),
    };
    const getSandbox = vi.fn();
    await expect(revealStandardSecret(api, getSandbox, 'PHONE_PROXY_PASSWORD', undefined)).resolves.toEqual({
      ok: false,
      reason: 'popup_blocked',
    });
    expect(api.createVaultStandardRevealChallenge).not.toHaveBeenCalled();
    expect(getSandbox).not.toHaveBeenCalled();
  });

  it('maps setup_required and avault_upgrade_required cleanly', async () => {
    const setupApi = {
      createVaultStandardRevealChallenge: vi.fn(async () => ({
        ok: false,
        code: 'vault_standard_reveal_setup_required',
      })),
      completeVaultStandardReveal: vi.fn(),
    };
    const getSandbox = vi.fn();
    await expect(revealStandardSecret(setupApi, getSandbox, 'PHONE_PROXY_PASSWORD', 'win_1')).resolves.toEqual({
      ok: false,
      reason: 'setup_required',
    });
    expect(getSandbox).not.toHaveBeenCalled();

    const upgradeApi = {
      createVaultStandardRevealChallenge: vi.fn(async () => ({
        ok: true,
        context: makeContext(),
      })),
      completeVaultStandardReveal: vi.fn(async () => ({
        ok: false,
        code: 'avault_upgrade_required',
      })),
    };
    const sandbox = {
      authorizeStandardReveal: vi.fn(async ({ context }: { context: StandardRevealContext }) => ({
        challengeId: context.challengeId,
        assertion: VALID_ASSERTION,
      })),
    };
    await expect(revealStandardSecret(upgradeApi, async () => sandbox, 'PHONE_PROXY_PASSWORD', 'win_1')).resolves.toEqual({
      ok: false,
      reason: 'rebox_unavailable',
    });
  });

  it('maps sandbox cancellation and unavailable build cleanly', async () => {
    const api = {
      createVaultStandardRevealChallenge: vi.fn(async () => ({
        ok: true,
        context: makeContext(),
      })),
      completeVaultStandardReveal: vi.fn(),
    };
    const cancelledSandbox = {
      authorizeStandardReveal: vi.fn(async () => {
        throw Object.assign(new Error('cancelled'), { code: 'passkey_cancelled' });
      }),
    };
    await expect(
      revealStandardSecret(api, async () => cancelledSandbox, 'PHONE_PROXY_PASSWORD', 'win_1'),
    ).resolves.toEqual({ ok: false, reason: 'cancelled' });
    expect(api.completeVaultStandardReveal).not.toHaveBeenCalled();

    const oldSandbox = {
      authorizeStandardReveal: vi.fn(async () => {
        throw Object.assign(new Error('old build'), { code: 'standard_reveal_unavailable' });
      }),
    };
    await expect(
      revealStandardSecret(api, async () => oldSandbox, 'PHONE_PROXY_PASSWORD', 'win_1'),
    ).resolves.toEqual({ ok: false, reason: 'sandbox_unavailable' });
  });
});
