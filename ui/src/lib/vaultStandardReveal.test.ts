import { describe, expect, it, vi } from 'vitest';
import {
  base64ToBytes,
  bytesToHexString,
  sealBlindBox,
  standardRevealBlindBoxContext,
} from './vaultCrypto';
import {
  revealStandardSecret,
  standardRevealFailureFromSandbox,
  type StandardRevealContext,
} from './vaultStandardReveal';

async function sha256OfPubkey(pubkeyB64: string): Promise<string> {
  const raw = base64ToBytes(pubkeyB64);
  const digest = await globalThis.crypto.subtle.digest(
    'SHA-256',
    raw.buffer.slice(raw.byteOffset, raw.byteOffset + raw.byteLength) as ArrayBuffer,
  );
  return bytesToHexString(new Uint8Array(digest));
}

async function makeContextFor(
  pubkeyB64: string,
  overrides: Partial<StandardRevealContext> = {},
): Promise<StandardRevealContext> {
  return {
    v: 1,
    purpose: 'vault-standard-reveal',
    challengeId: 'stdrev_test_01',
    origin: 'https://sandbox.avibe.bot',
    rpId: 'sandbox.avibe.bot',
    nonce: 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=',
    expiresAt: '2026-12-12T06:00:00.000Z',
    recipientPublicKeySha256: await sha256OfPubkey(pubkeyB64),
    target: {
      secretId: 'sec_demo',
      name: 'PHONE_PROXY_PASSWORD',
      fields: ['value'],
    },
    factors: [{ factorId: 'fac_owner', credentialId: 'Y3JlZF9vd25lcg==' }],
    ...overrides,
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
    let issuedContext: StandardRevealContext | undefined;
    const api = {
      createVaultStandardRevealChallenge: vi.fn(async (_name: string, payload: { recipient_public_key: string }) => {
        seenPubkey = payload.recipient_public_key;
        issuedContext = await makeContextFor(seenPubkey);
        return { ok: true, context: issuedContext };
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
      { context: issuedContext },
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

  it('refuses swapped recipientPublicKeySha256 or target.name BEFORE invoking the Passkey sandbox', async () => {
    const getSandbox = vi.fn();

    const swappedKeyApi = {
      createVaultStandardRevealChallenge: vi.fn(async (_name: string, payload: { recipient_public_key: string }) => ({
        ok: true,
        context: await makeContextFor(payload.recipient_public_key, {
          recipientPublicKeySha256: 'f'.repeat(64),
        }),
      })),
      completeVaultStandardReveal: vi.fn(),
    };
    await expect(
      revealStandardSecret(swappedKeyApi, getSandbox, 'PHONE_PROXY_PASSWORD', 'win_1'),
    ).resolves.toEqual({ ok: false, reason: 'failed' });
    expect(getSandbox).not.toHaveBeenCalled();

    const swappedTargetApi = {
      createVaultStandardRevealChallenge: vi.fn(async (_name: string, payload: { recipient_public_key: string }) => ({
        ok: true,
        context: await makeContextFor(payload.recipient_public_key, {
          target: { secretId: 'sec_other', name: 'OTHER_SECRET', fields: ['value'] },
        }),
      })),
      completeVaultStandardReveal: vi.fn(),
    };
    await expect(
      revealStandardSecret(swappedTargetApi, getSandbox, 'PHONE_PROXY_PASSWORD', 'win_1'),
    ).resolves.toEqual({ ok: false, reason: 'failed' });
    expect(getSandbox).not.toHaveBeenCalled();
  });

  it('refuses mismatched completion request_id, secret, field set, or canonical record name', async () => {
    const sandbox = {
      authorizeStandardReveal: vi.fn(async ({ context }: { context: StandardRevealContext }) => ({
        challengeId: context.challengeId,
        assertion: VALID_ASSERTION,
      })),
    };

    const runWithDone = async (
      makeDone: (pubkey: string) => Promise<{
        ok: true;
        request_id: string;
        secret: string;
        default_field: string;
        items: Array<{ field: string; name: string; blind_box: Awaited<ReturnType<typeof sealBlindBox>> }>;
      }>,
    ) => {
      const api = {
        createVaultStandardRevealChallenge: vi.fn(async (_name: string, payload: { recipient_public_key: string }) => ({
          ok: true,
          context: await makeContextFor(payload.recipient_public_key),
        })),
        completeVaultStandardReveal: vi.fn(async (_name: string, payload: { recipient_public_key: string }) =>
          makeDone(payload.recipient_public_key),
        ),
      };
      return revealStandardSecret(api, async () => sandbox, 'PHONE_PROXY_PASSWORD', 'win_1');
    };

    // Wrong request_id
    await expect(
      runWithDone(async (pubkey) => {
        const ctx = await standardRevealBlindBoxContext('stdrev_wrong', 'PHONE_PROXY_PASSWORD', base64ToBytes(pubkey));
        return {
          ok: true,
          request_id: 'stdrev_wrong',
          secret: 'PHONE_PROXY_PASSWORD',
          default_field: 'value',
          items: [{ field: 'value', name: 'PHONE_PROXY_PASSWORD', blind_box: await sealBlindBox('x', pubkey, ctx) }],
        };
      }),
    ).resolves.toEqual({ ok: false, reason: 'failed' });

    // Wrong item canonical record name
    await expect(
      runWithDone(async (pubkey) => {
        const ctx = await standardRevealBlindBoxContext('stdrev_test_01', 'OTHER_SECRET', base64ToBytes(pubkey));
        return {
          ok: true,
          request_id: 'stdrev_test_01',
          secret: 'PHONE_PROXY_PASSWORD',
          default_field: 'value',
          items: [{ field: 'value', name: 'OTHER_SECRET', blind_box: await sealBlindBox('x', pubkey, ctx) }],
        };
      }),
    ).resolves.toEqual({ ok: false, reason: 'failed' });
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
      createVaultStandardRevealChallenge: vi.fn(async (_name: string, payload: { recipient_public_key: string }) => ({
        ok: true,
        context: await makeContextFor(payload.recipient_public_key),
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

    const legacyApi = {
      createVaultStandardRevealChallenge: vi.fn(async () => ({
        ok: false,
        code: 'vault_standard_reveal_legacy_registration_missing',
        message: 'Register a passkey in Vault settings to continue.',
      })),
      completeVaultStandardReveal: vi.fn(),
    };
    await expect(revealStandardSecret(legacyApi, getSandbox, 'PHONE_PROXY_PASSWORD', 'win_1')).resolves.toEqual({
      ok: false,
      reason: 'legacy_registration',
      message: 'Register a passkey in Vault settings to continue.',
    });

    const factorUnavailableApi = {
      createVaultStandardRevealChallenge: vi.fn(async () => {
        throw Object.assign(new Error('The saved passkey is unavailable.'), {
          code: 'vault_standard_reveal_factor_unavailable',
        });
      }),
      completeVaultStandardReveal: vi.fn(),
    };
    await expect(revealStandardSecret(factorUnavailableApi, getSandbox, 'PHONE_PROXY_PASSWORD', 'win_1')).resolves.toEqual({
      ok: false,
      reason: 'factor_unavailable',
      message: 'The saved passkey is unavailable.',
    });

    const unknownErrorApi = {
      createVaultStandardRevealChallenge: vi.fn(async () => {
        throw new Error('HTTP 500 internal trace');
      }),
      completeVaultStandardReveal: vi.fn(),
    };
    await expect(revealStandardSecret(unknownErrorApi, getSandbox, 'PHONE_PROXY_PASSWORD', 'win_1')).resolves.toEqual({
      ok: false,
      reason: 'failed',
    });
  });

  it('maps sandbox cancellation and unavailable build cleanly', async () => {
    const api = {
      createVaultStandardRevealChallenge: vi.fn(async (_name: string, payload: { recipient_public_key: string }) => ({
        ok: true,
        context: await makeContextFor(payload.recipient_public_key),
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

  it('reports binary_value when a Standard secret contains non-UTF-8 bytes', async () => {
    const api = {
      createVaultStandardRevealChallenge: vi.fn(async (_name: string, payload: { recipient_public_key: string }) => ({
        ok: true,
        context: await makeContextFor(payload.recipient_public_key),
      })),
      completeVaultStandardReveal: vi.fn(async (_name: string, payload: { recipient_public_key: string }) => {
        const ctx = await standardRevealBlindBoxContext(
          'stdrev_test_01',
          'PHONE_PROXY_PASSWORD',
          base64ToBytes(payload.recipient_public_key),
        );
        const invalidUtf8 = new Uint8Array([0xff, 0xfe, 0x00, 0x80]);
        const blind_box = await sealBlindBox(invalidUtf8, payload.recipient_public_key, ctx);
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
    await expect(
      revealStandardSecret(api, async () => sandbox, 'PHONE_PROXY_PASSWORD', 'win_1'),
    ).resolves.toEqual({ ok: false, reason: 'binary_value' });
  });

  it.each([
    'passkey_wrong_credential',
    'passkey_uv_missing',
    'passkey_prf_mismatch',
  ] as const)('preserves %s from sandbox failure for verbatim UI copy', (code) => {
    expect(standardRevealFailureFromSandbox(Object.assign(new Error(code), { code }))).toBe(code);
  });
});
