import { describe, expect, it, vi } from 'vitest';

import {
  cancelStandardKeyUpgrade,
  stageStandardKeyUpgrade,
  upgradeStandardSecret,
  verifyAndCommitStandardKeyUpgrade,
  type StandardUpgradeContext,
  type StandardUpgradeSealedItem,
  type StandardUpgradeSessionBegin,
} from './vaultStandardUpgrade';
import {
  parseStandardUpgradeAuthorizeResult,
  parseStandardUpgradeKeyCompleteResult,
  parseStandardUpgradeKeyVerifyResult,
  parseStandardUpgradeSessionBegin,
  type StandardUpgradeKeyVerifyContext,
} from './vaultStandardUpgradeWire';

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
          { field: 'password', name: 'ACME_PROD', blind_box: { scheme: 'hpke-x25519-hkdfsha256-aes256gcm-v1', enc: 'AA==', ct: 'BB==' } },
          { field: 'totp', name: 'ACME_PROD.totp', blind_box: { scheme: 'hpke-x25519-hkdfsha256-aes256gcm-v1', enc: 'AA==', ct: 'CC==' } },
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
        { field: 'password', name: 'ACME_PROD', blind_box: { scheme: 'hpke-x25519-hkdfsha256-aes256gcm-v1', enc: 'AA==', ct: 'BB==' } },
        { field: 'totp', name: 'ACME_PROD.totp', blind_box: { scheme: 'hpke-x25519-hkdfsha256-aes256gcm-v1', enc: 'AA==', ct: 'CC==' } },
      ],
    });
    sandbox.completeStandardUpgrade.mockRejectedValue(Object.assign(new Error('self verify failed'), { code: 'upgrade_self_verify_failed' }));

    const selfVerifyErr = await upgradeStandardSecret(api, async () => sandbox, 'ACME_PROD', 'win_2');
    expect(selfVerifyErr).toEqual({ ok: false, reason: 'self_verify_failed' });
    expect(api.commitVaultStandardUpgrade).not.toHaveBeenCalled();
    expect(sandbox.cancelStandardUpgrade).toHaveBeenCalledWith('up_session_abort');
  });

  it('maps the server totp_protected_unsupported refusal without a Passkey prompt', async () => {
    const sandbox = {
      beginStandardUpgrade: vi.fn().mockResolvedValue({
        upgradeSessionId: 'up_totp_1234',
        recipientPublicKey: PUBKEY,
        recipientPublicKeySha256: PUBKEY_SHA,
      }),
      authorizeStandardUpgrade: vi.fn(),
      completeStandardUpgrade: vi.fn(),
      cancelStandardUpgrade: vi.fn().mockResolvedValue(undefined),
    };
    const api = {
      createVaultStandardUpgradeChallenge: vi.fn().mockResolvedValue({
        ok: false,
        code: 'totp_protected_unsupported',
        message: 'Protected does not support totp',
      }),
      reboxVaultStandardUpgrade: vi.fn(),
      commitVaultStandardUpgrade: vi.fn(),
    };
    const res = await upgradeStandardSecret(api, async () => sandbox, 'ACME_PROD', 'win_totp');
    expect(res).toEqual({ ok: false, reason: 'totp_unsupported', message: 'Protected does not support totp' });
    expect(sandbox.authorizeStandardUpgrade).not.toHaveBeenCalled();
    expect(api.reboxVaultStandardUpgrade).not.toHaveBeenCalled();
    expect(sandbox.cancelStandardUpgrade).toHaveBeenCalledWith('up_totp_1234');

    api.createVaultStandardUpgradeChallenge.mockRejectedValue(
      Object.assign(new Error('refused'), { code: 'totp_protected_unsupported' }),
    );
    const thrown = await upgradeStandardSecret(api, async () => sandbox, 'ACME_PROD', 'win_totp2');
    expect(thrown).toEqual({ ok: false, reason: 'totp_unsupported', message: 'refused' });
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

  it('runs two-phase signing-key conversion with mandatory sandbox instance reset between Step 1 and Step 2', async () => {
    const resetSandbox = vi.fn();
    const sandbox1 = {
      beginStandardUpgradeKey: vi.fn().mockResolvedValue({
        upgradeSessionId: 'up_key_1234',
        recipientPublicKey: PUBKEY,
        recipientPublicKeySha256: PUBKEY_SHA,
      }),
      authorizeStandardUpgradeKey: vi.fn().mockResolvedValue({
        challengeId: 'vop_key_1',
        assertion: {
          id: 'Y3JlZF9h',
          rawId: 'Y3JlZF9h',
          type: 'public-key' as const,
          response: { clientDataJSON: 'AA==', authenticatorData: 'AA==', signature: 'AA==', userHandle: null },
        },
      }),
      completeStandardUpgradeKey: vi.fn().mockResolvedValue({
        name: 'SOL_WALLET',
        mode: 'keypair-ed25519' as const,
        envelope: { ciphertext: 'Q1Q=', nonce: 'Tk9OQ0U=', wrap_meta: '{"v":1}' },
      }),
      cancelStandardUpgradeKey: vi.fn().mockResolvedValue(undefined),
      verifyStandardUpgradeKey: vi.fn(),
    };
    const sandbox2 = {
      ...sandbox1,
      verifyStandardUpgradeKey: vi.fn().mockResolvedValue({
        verifyChallengeId: 'vfy_key_1',
        actualEnvelopeSha256: 'a'.repeat(64),
        signatures: { 'local:ed25519': { signature: 'b'.repeat(128) } },
      }),
    };
    let getCalls = 0;
    const getSandbox = vi.fn(async () => (getCalls++ === 0 ? sandbox1 : sandbox2));
    const api = {
      createVaultStandardUpgradeChallenge: vi.fn().mockResolvedValue({
        ok: true,
        upgrade_kind: 'keypair' as const,
        mode: 'keypair-ed25519' as const,
        wrap_meta: '{"v":1}',
        context: {
          v: 1 as const,
          purpose: 'vault-standard-upgrade-key' as const,
          challengeId: 'vop_key_1',
          nonce: 'AA==',
          expiresAt: '2026-12-15T12:00:00.000Z',
          rpId: 'sandbox.avibe.bot',
          origin: 'https://sandbox.avibe.bot',
          target: {
            secretId: 'vlt_sol',
            name: 'SOL_WALLET',
            mode: 'keypair-ed25519' as const,
            expectedPublicKey: 'c'.repeat(64),
            addresses: { solana: '11111111111111111111111111111111' },
          },
          recipientPublicKeySha256: PUBKEY_SHA,
          factors: [{ factorId: 'vaf_1', credentialId: 'Y3JlZF9h' }],
        },
      }),
      reboxVaultStandardUpgrade: vi.fn().mockResolvedValue({
        ok: true,
        upgrade_kind: 'keypair' as const,
        mode: 'keypair-ed25519' as const,
        request_id: 'vop_key_1',
        secret: 'SOL_WALLET',
        wrap_meta: '{"v":1}',
        commit_token: 'vuc_12345678.secret',
        blind_box: { scheme: 'hpke-x25519-hkdfsha256-aes256gcm-v1', enc: 'AA==', ct: 'BB==' },
      }),
      stageVaultStandardUpgrade: vi.fn().mockResolvedValue({
        ok: true,
        verify_context: {
          v: 1 as const,
          purpose: 'vault-standard-upgrade-key-verify' as const,
          verifyChallengeId: 'vfy_key_1',
          secretId: 'vlt_sol',
          name: 'SOL_WALLET',
          mode: 'keypair-ed25519' as const,
          proofNonce: 'd'.repeat(64),
          stagedEnvelopeSha256: 'a'.repeat(64),
          expiresAt: '2026-12-15T12:05:00.000Z',
          rpId: 'sandbox.avibe.bot',
          origin: 'https://sandbox.avibe.bot',
          slots: ['local:ed25519'],
          expectedPublicKey: 'c'.repeat(64),
        },
        staged_envelope: { ciphertext: 'Q1Q=', nonce: 'Tk9OQ0U=', wrap_meta: '{"v":1}' },
      }),
      cancelVaultStandardUpgrade: vi.fn().mockResolvedValue({ ok: true, cancelled: 1 }),
      commitVaultStandardUpgrade: vi.fn().mockResolvedValue({
        ok: true,
        verified_standard_removed: true,
        secret: { id: 'vlt_sol', name: 'SOL_WALLET', kind: 'keypair', protection: 'protected' } as never,
      }),
    };

    const staged = await stageStandardKeyUpgrade(api, getSandbox, resetSandbox, 'SOL_WALLET', 'win_step1');
    expect(staged.ok).toBe(true);
    expect(resetSandbox).toHaveBeenCalledTimes(1);
    if (!staged.ok) throw new Error('expected staged');

    const committed = await verifyAndCommitStandardKeyUpgrade(api, getSandbox, resetSandbox, staged.staged, 'win_step2');
    expect(committed.ok).toBe(true);
    expect(getSandbox).toHaveBeenCalledTimes(2);
    expect(sandbox2.verifyStandardUpgradeKey).toHaveBeenCalledTimes(1);
    expect(resetSandbox).toHaveBeenCalledTimes(2);

    await cancelStandardKeyUpgrade(api, 'SOL_WALLET', 'vfy_key_1');
    expect(api.cancelVaultStandardUpgrade).toHaveBeenCalledWith('SOL_WALLET', { verify_challenge_id: 'vfy_key_1' });
  });

  it('returns commit_uncertain on lost-response Step 2 commit and maps standard_upgrade_verify_failed cleanly', async () => {
    const sandbox2: StandardKeyUpgradeSandbox = {
      beginStandardUpgrade: vi.fn(),
      authorizeStandardUpgrade: vi.fn(),
      completeStandardUpgrade: vi.fn(),
      cancelStandardUpgrade: vi.fn(),
      beginStandardUpgradeKey: vi.fn(),
      authorizeStandardUpgradeKey: vi.fn(),
      completeStandardUpgradeKey: vi.fn(),
      verifyStandardUpgradeKey: vi.fn().mockResolvedValue({
        verifyChallengeId: 'vfy_key_2',
        actualEnvelopeSha256: 'a'.repeat(64),
        signatures: { 'local:ed25519': { signature: 'b'.repeat(128) } },
      }),
      cancelStandardUpgradeKey: vi.fn(),
    };
    const api: StandardUpgradeApi = {
      createVaultStandardUpgradeChallenge: vi.fn(),
      reboxVaultStandardUpgrade: vi.fn(),
      commitVaultStandardUpgrade: vi.fn().mockRejectedValue(new TypeError('Failed to fetch')),
    };
    const staged = {
      secretName: 'SOL_WALLET',
      verifyContext: {
        v: 1 as const,
        purpose: 'vault-standard-upgrade-key-verify' as const,
        verifyChallengeId: 'vfy_key_2',
        secretId: 'vlt_sol',
        name: 'SOL_WALLET',
        mode: 'keypair-ed25519' as const,
        proofNonce: 'd'.repeat(64),
        stagedEnvelopeSha256: 'a'.repeat(64),
        expiresAt: '2026-12-15T12:05:00.000Z',
        rpId: 'sandbox.avibe.bot',
        origin: 'https://sandbox.avibe.bot',
        slots: ['local:ed25519'],
        expectedPublicKey: 'c'.repeat(64),
      },
      stagedEnvelope: { ciphertext: 'Q1Q=', nonce: 'Tk9OQ0U=', wrap_meta: '{"v":1}' },
    };
    const outcome = await verifyAndCommitStandardKeyUpgrade(
      api,
      vi.fn().mockResolvedValue(sandbox2),
      vi.fn(),
      staged,
      'win_step2',
    );
    expect(outcome).toEqual({ ok: false, reason: 'commit_uncertain' });

    const sandboxVerifyErr: StandardKeyUpgradeSandbox = {
      ...sandbox2,
      verifyStandardUpgradeKey: vi.fn().mockRejectedValue({ code: 'standard_upgrade_verify_failed' }),
    };
    const verifyErrOutcome = await verifyAndCommitStandardKeyUpgrade(
      api,
      vi.fn().mockResolvedValue(sandboxVerifyErr),
      vi.fn(),
      staged,
      'win_step2',
    );
    expect(verifyErrOutcome).toEqual({ ok: false, reason: 'self_verify_failed' });
  });

  it('validates unmodified live vault-sandbox 7f90ab8f responses across all 4 key types and rejects invalid scheme/recovery_id', () => {
    // 1. Unmodified beginStandardUpgradeKey response
    const rawBegin = {
      upgradeSessionId: 'vuk_live_session_01',
      recipientPublicKey: PUBKEY,
      recipientPublicKeySha256: PUBKEY_SHA,
    };
    expect(parseStandardUpgradeSessionBegin(rawBegin)).toEqual(rawBegin);

    // 2. Unmodified authorizeStandardUpgradeKey response
    const rawAuth = {
      challengeId: 'vop_live_key_1',
      assertion: makeAssertion(),
    };
    expect(parseStandardUpgradeAuthorizeResult(rawAuth, { challengeId: 'vop_live_key_1' })).toEqual(rawAuth);

    // 3. Unmodified completeStandardUpgradeKey response
    const rawComplete = {
      name: 'WALLET_HD_V1',
      mode: 'hd-seed' as const,
      envelope: { ciphertext: 'Q1Q=', nonce: 'Tk9OQ0U=', wrap_meta: WRAP_META },
    };
    expect(parseStandardUpgradeKeyCompleteResult(rawComplete, 'WALLET_HD_V1', 'hd-seed')).toEqual(rawComplete);

    // 4. Unmodified verifyStandardUpgradeKey responses (exact 3-key SignatureResult objects from live 7f90ab8f)
    const baseCtx = {
      v: 1 as const,
      purpose: 'vault-standard-upgrade-key-verify' as const,
      secretId: 'vlt_live',
      proofNonce: 'd'.repeat(64),
      stagedEnvelopeSha256: 'e'.repeat(64),
      expiresAt: '2026-12-15T12:05:00.000Z',
      rpId: 'sandbox.avibe.bot',
      origin: 'https://sandbox.avibe.bot',
    };

    // 4a. Local secp256k1 (EVM recoverable + BTC Taproot recovery_id: null)
    const secpCtx: StandardUpgradeKeyVerifyContext = {
      ...baseCtx,
      verifyChallengeId: 'vfy_secp',
      name: 'KEY_LOCAL_SECP',
      mode: 'keypair-secp256k1',
      slots: ['local:secp256k1:ecdsa', 'local:secp256k1:taproot'],
      expectedPublicKey: '03' + '11'.repeat(32),
    };
    const rawSecpVerify = {
      verifyChallengeId: 'vfy_secp',
      actualEnvelopeSha256: 'e'.repeat(64),
      signatures: {
        'local:secp256k1:ecdsa': {
          scheme: 'ecdsa-secp256k1-recoverable',
          signature: '47'.repeat(64),
          recovery_id: 0,
        },
        'local:secp256k1:taproot': {
          scheme: 'schnorr-secp256k1-bip341-keypath',
          signature: '5e'.repeat(64),
          recovery_id: null,
        },
      },
    };
    expect(parseStandardUpgradeKeyVerifyResult(rawSecpVerify, secpCtx)).toEqual(rawSecpVerify);

    // 4b. Local ed25519 (Solana recovery_id: null)
    const edCtx: StandardUpgradeKeyVerifyContext = {
      ...baseCtx,
      verifyChallengeId: 'vfy_ed',
      name: 'KEY_LOCAL_ED',
      mode: 'keypair-ed25519',
      slots: ['local:ed25519'],
      expectedPublicKey: '9e'.repeat(32),
    };
    const rawEdVerify = {
      verifyChallengeId: 'vfy_ed',
      actualEnvelopeSha256: 'e'.repeat(64),
      signatures: {
        'local:ed25519': {
          scheme: 'ed25519',
          signature: '38'.repeat(64),
          recovery_id: null,
        },
      },
    };
    expect(parseStandardUpgradeKeyVerifyResult(rawEdVerify, edCtx)).toEqual(rawEdVerify);

    // 4c. HD v1 5-key 2-account (all 8 slots across all 4 schemes)
    const hdV1Ctx: StandardUpgradeKeyVerifyContext = {
      ...baseCtx,
      verifyChallengeId: 'vfy_hd_v1',
      name: 'WALLET_HD_V1',
      mode: 'hd-seed',
      slots: [
        'hd:0:evm',
        'hd:0:btc:p2pkh',
        'hd:0:btc:p2wpkh',
        'hd:0:btc:p2tr',
        'hd:0:solana',
        'hd:1:evm',
        'hd:1:btc:p2tr',
        'hd:1:solana',
      ],
      enabledAccountCount: 2,
    };
    const rawHdV1Verify = {
      verifyChallengeId: 'vfy_hd_v1',
      actualEnvelopeSha256: 'e'.repeat(64),
      signatures: {
        'hd:0:evm': { scheme: 'ecdsa-secp256k1-recoverable', signature: 'a1'.repeat(64), recovery_id: 1 },
        'hd:0:btc:p2pkh': { scheme: 'ecdsa-secp256k1-der', signature: '3045' + 'aa'.repeat(34), recovery_id: null },
        'hd:0:btc:p2wpkh': { scheme: 'ecdsa-secp256k1-der', signature: '3044' + 'bb'.repeat(33), recovery_id: null },
        'hd:0:btc:p2tr': { scheme: 'schnorr-secp256k1-bip341-keypath', signature: 'cc'.repeat(64), recovery_id: null },
        'hd:0:solana': { scheme: 'ed25519', signature: 'dd'.repeat(64), recovery_id: null },
        'hd:1:evm': { scheme: 'ecdsa-secp256k1-recoverable', signature: 'e1'.repeat(64), recovery_id: 0 },
        'hd:1:btc:p2tr': { scheme: 'schnorr-secp256k1-bip341-keypath', signature: 'f1'.repeat(64), recovery_id: null },
        'hd:1:solana': { scheme: 'ed25519', signature: 'f2'.repeat(64), recovery_id: null },
      },
    };
    expect(parseStandardUpgradeKeyVerifyResult(rawHdV1Verify, hdV1Ctx)).toEqual(rawHdV1Verify);

    // 4d. HD legacy 3-key -> v1 (5 Account #0 slots)
    const hdLegacyCtx: StandardUpgradeKeyVerifyContext = {
      ...baseCtx,
      verifyChallengeId: 'vfy_hd_legacy',
      name: 'WALLET_HD_LEGACY',
      mode: 'hd-seed',
      slots: ['hd:0:evm', 'hd:0:btc:p2pkh', 'hd:0:btc:p2wpkh', 'hd:0:btc:p2tr', 'hd:0:solana'],
      enabledAccountCount: 1,
    };
    const rawHdLegacyVerify = {
      verifyChallengeId: 'vfy_hd_legacy',
      actualEnvelopeSha256: 'e'.repeat(64),
      signatures: {
        'hd:0:evm': rawHdV1Verify.signatures['hd:0:evm'],
        'hd:0:btc:p2pkh': rawHdV1Verify.signatures['hd:0:btc:p2pkh'],
        'hd:0:btc:p2wpkh': rawHdV1Verify.signatures['hd:0:btc:p2wpkh'],
        'hd:0:btc:p2tr': rawHdV1Verify.signatures['hd:0:btc:p2tr'],
        'hd:0:solana': rawHdV1Verify.signatures['hd:0:solana'],
      },
    };
    expect(parseStandardUpgradeKeyVerifyResult(rawHdLegacyVerify, hdLegacyCtx)).toEqual(rawHdLegacyVerify);

    // Negative checks: wrong scheme, null scheme, recovery_id: null on recoverable, non-null recovery_id on non-recoverable, extra field
    expect(
      parseStandardUpgradeKeyVerifyResult(
        {
          ...rawSecpVerify,
          signatures: {
            ...rawSecpVerify.signatures,
            'local:secp256k1:taproot': {
              scheme: 'schnorr-secp256k1-bip340',
              signature: '5e'.repeat(64),
              recovery_id: null,
            },
          },
        },
        secpCtx,
      ),
    ).toBeNull();

    expect(
      parseStandardUpgradeKeyVerifyResult(
        {
          ...rawEdVerify,
          signatures: {
            'local:ed25519': { scheme: null, signature: '38'.repeat(64), recovery_id: null },
          },
        },
        edCtx,
      ),
    ).toBeNull();

    expect(
      parseStandardUpgradeKeyVerifyResult(
        {
          ...rawSecpVerify,
          signatures: {
            ...rawSecpVerify.signatures,
            'local:secp256k1:ecdsa': {
              scheme: 'ecdsa-secp256k1-recoverable',
              signature: '47'.repeat(64),
              recovery_id: null,
            },
          },
        },
        secpCtx,
      ),
    ).toBeNull();

    expect(
      parseStandardUpgradeKeyVerifyResult(
        {
          ...rawEdVerify,
          signatures: {
            'local:ed25519': { scheme: 'ed25519', signature: '38'.repeat(64), recovery_id: 0 },
          },
        },
        edCtx,
      ),
    ).toBeNull();

    expect(
      parseStandardUpgradeKeyVerifyResult(
        {
          ...rawEdVerify,
          signatures: {
            'local:ed25519': { scheme: 'ed25519', signature: '38'.repeat(64), recovery_id: null, extra: true },
          },
        },
        edCtx,
      ),
    ).toBeNull();
  });

  it('locks an unlocked sandbox and re-binds a fresh session + challenge when requires_root_attestation is true', async () => {
    const begin1 = {
      upgradeSessionId: 'upg-1',
      recipientPublicKey: 'pk-1',
      recipientPublicKeySha256: '1'.repeat(64),
    };
    const begin2 = {
      upgradeSessionId: 'upg-2',
      recipientPublicKey: 'pk-2',
      recipientPublicKeySha256: '2'.repeat(64),
    };
    const lock = vi.fn(async () => ({ ok: true, state: 'locked' }));
    const status = vi.fn(async () => ({ state: 'unlocked' }));
    const beginStandardUpgrade = vi.fn()
      .mockResolvedValueOnce(begin1)
      .mockResolvedValueOnce(begin2);
    const authorizeStandardUpgrade = vi.fn(async () => {
      throw Object.assign(new Error('cancelled'), { code: 'passkey_cancelled' });
    });
    const cancelStandardUpgrade = vi.fn(async () => {});
    const createVaultStandardUpgradeChallenge = vi.fn(async (_name: string, payload: { recipient_public_key: string }) => ({
      ok: true,
      requires_root_attestation: true,
      wrap_meta: '{"v":1}',
      context: {
        v: 1 as const,
        purpose: 'vault-standard-upgrade' as const,
        challengeId: payload.recipient_public_key === 'pk-1' ? 'vop_1' : 'vop_2',
        nonce: 'nonce',
        expiresAt: '2026-12-15T12:00:00Z',
        rpId: 'sandbox.avibe.bot',
        origin: 'https://sandbox.avibe.bot',
        target: { secretId: 'vlt_1', name: 'LEGACY_SECRET', fields: ['value'] },
        recipientPublicKeySha256: payload.recipient_public_key === 'pk-1' ? '1'.repeat(64) : '2'.repeat(64),
        factors: [{ factorId: 'vaf_1', credentialId: 'Y3JlZA' }],
      },
    }));

    const outcome = await upgradeStandardSecret(
      {
        createVaultStandardUpgradeChallenge,
        reboxVaultStandardUpgrade: vi.fn(),
        commitVaultStandardUpgrade: vi.fn(),
      },
      async () => ({
        status,
        lock,
        beginStandardUpgrade,
        authorizeStandardUpgrade,
        completeStandardUpgrade: vi.fn(),
        cancelStandardUpgrade,
      }),
      'LEGACY_SECRET',
      'win-1',
    );

    expect(outcome).toEqual({ ok: false, reason: 'cancelled' });
    expect(lock).toHaveBeenCalledTimes(1);
    expect(beginStandardUpgrade).toHaveBeenCalledTimes(2);
    expect(createVaultStandardUpgradeChallenge).toHaveBeenCalledTimes(2);
    expect(authorizeStandardUpgrade).toHaveBeenCalledWith(
      expect.objectContaining({
        upgradeSessionId: 'upg-2',
        context: expect.objectContaining({ challengeId: 'vop_2', recipientPublicKeySha256: '2'.repeat(64) }),
      }),
      'win-1',
    );
    expect(cancelStandardUpgrade).toHaveBeenCalledWith('upg-2');
  });

  it('skips sandbox.lock and extra challenge when requires_root_attestation is true and sandbox is already locked', async () => {
    const lock = vi.fn(async () => ({ ok: true, state: 'locked' }));
    const status = vi.fn(async () => ({ state: 'locked' }));
    const beginStandardUpgrade = vi.fn(async () => ({
      upgradeSessionId: 'upg-locked',
      recipientPublicKey: 'pk-locked',
      recipientPublicKeySha256: '3'.repeat(64),
    }));
    const authorizeStandardUpgrade = vi.fn(async () => {
      throw Object.assign(new Error('cancelled'), { code: 'passkey_cancelled' });
    });
    const createVaultStandardUpgradeChallenge = vi.fn(async () => ({
      ok: true,
      requires_root_attestation: true,
      wrap_meta: '{"v":1}',
      context: {
        v: 1 as const,
        purpose: 'vault-standard-upgrade' as const,
        challengeId: 'vop_locked',
        nonce: 'nonce',
        expiresAt: '2026-12-15T12:00:00Z',
        rpId: 'sandbox.avibe.bot',
        origin: 'https://sandbox.avibe.bot',
        target: { secretId: 'vlt_1', name: 'LEGACY_SECRET', fields: ['value'] },
        recipientPublicKeySha256: '3'.repeat(64),
        factors: [{ factorId: 'vaf_1', credentialId: 'Y3JlZA' }],
      },
    }));

    const outcome = await upgradeStandardSecret(
      {
        createVaultStandardUpgradeChallenge,
        reboxVaultStandardUpgrade: vi.fn(),
        commitVaultStandardUpgrade: vi.fn(),
      },
      async () => ({
        status,
        lock,
        beginStandardUpgrade,
        authorizeStandardUpgrade,
        completeStandardUpgrade: vi.fn(),
        cancelStandardUpgrade: vi.fn(async () => {}),
      }),
      'LEGACY_SECRET',
      'win-1',
    );

    expect(outcome).toEqual({ ok: false, reason: 'cancelled' });
    expect(lock).not.toHaveBeenCalled();
    expect(beginStandardUpgrade).toHaveBeenCalledTimes(1);
    expect(createVaultStandardUpgradeChallenge).toHaveBeenCalledTimes(1);
  });

  it('stageStandardKeyUpgrade locks an unlocked sandbox and re-binds a fresh session + challenge when requires_root_attestation is true', async () => {
    const begin1 = { upgradeSessionId: 'kupg-1', recipientPublicKey: 'kpk-1', recipientPublicKeySha256: '4'.repeat(64) };
    const begin2 = { upgradeSessionId: 'kupg-2', recipientPublicKey: 'kpk-2', recipientPublicKeySha256: '5'.repeat(64) };
    const lock = vi.fn(async () => ({ ok: true, state: 'locked' }));
    const status = vi.fn(async () => ({ state: 'unlocked' }));
    const beginStandardUpgradeKey = vi.fn().mockResolvedValueOnce(begin1).mockResolvedValueOnce(begin2);
    const authorizeStandardUpgradeKey = vi.fn(async () => {
      throw Object.assign(new Error('cancelled'), { code: 'passkey_cancelled' });
    });
    const cancelStandardUpgradeKey = vi.fn(async () => {});
    const createVaultStandardUpgradeChallenge = vi.fn(async (_name: string, payload: { recipient_public_key: string }) => ({
      ok: true,
      upgrade_kind: 'keypair' as const,
      mode: 'keypair-ed25519' as const,
      requires_root_attestation: true,
      wrap_meta: '{"v":1}',
      context: {
        v: 1 as const,
        purpose: 'vault-standard-upgrade-key' as const,
        challengeId: payload.recipient_public_key === 'kpk-1' ? 'vop_k1' : 'vop_k2',
        nonce: 'nonce',
        expiresAt: '2026-12-15T12:00:00Z',
        rpId: 'sandbox.avibe.bot',
        origin: 'https://sandbox.avibe.bot',
        target: { secretId: 'vlt_k', name: 'LEGACY_KEY', mode: 'keypair-ed25519' as const, publicKey: 'aa'.repeat(32) },
        recipientPublicKeySha256: payload.recipient_public_key === 'kpk-1' ? '4'.repeat(64) : '5'.repeat(64),
        factors: [{ factorId: 'vaf_1', credentialId: 'Y3JlZA' }],
      },
    }));

    const outcome = await stageStandardKeyUpgrade(
      {
        createVaultStandardUpgradeChallenge,
        reboxVaultStandardUpgrade: vi.fn(),
        stageVaultStandardUpgrade: vi.fn(),
        commitVaultStandardUpgrade: vi.fn(),
      },
      async () => ({
        status,
        lock,
        beginStandardUpgradeKey,
        authorizeStandardUpgradeKey,
        completeStandardUpgradeKey: vi.fn(),
        cancelStandardUpgradeKey,
        verifyStandardUpgradeKey: vi.fn(),
      }),
      vi.fn(),
      'LEGACY_KEY',
      'win-k1',
    );

    expect(outcome).toEqual({ ok: false, reason: 'cancelled' });
    expect(lock).toHaveBeenCalledTimes(1);
    expect(beginStandardUpgradeKey).toHaveBeenCalledTimes(2);
    expect(createVaultStandardUpgradeChallenge).toHaveBeenCalledTimes(2);
    expect(authorizeStandardUpgradeKey).toHaveBeenCalledWith(
      expect.objectContaining({
        upgradeSessionId: 'kupg-2',
        context: expect.objectContaining({ challengeId: 'vop_k2', recipientPublicKeySha256: '5'.repeat(64) }),
      }),
      'win-k1',
    );
    expect(cancelStandardUpgradeKey).toHaveBeenCalledWith('kupg-2');
  });

  it.each(['locked', 'needs-setup'] as const)(
    'stageStandardKeyUpgrade skips sandbox.lock when requires_root_attestation is true and sandbox is %s',
    async (sandboxState) => {
      const lock = vi.fn(async () => ({ ok: true, state: 'locked' }));
      const status = vi.fn(async () => ({ state: sandboxState }));
      const beginStandardUpgradeKey = vi.fn(async () => ({
        upgradeSessionId: 'kupg-cold',
        recipientPublicKey: 'kpk-cold',
        recipientPublicKeySha256: '6'.repeat(64),
      }));
      const authorizeStandardUpgradeKey = vi.fn(async () => {
        throw Object.assign(new Error('cancelled'), { code: 'passkey_cancelled' });
      });
      const createVaultStandardUpgradeChallenge = vi.fn(async () => ({
        ok: true,
        upgrade_kind: 'keypair' as const,
        mode: 'keypair-ed25519' as const,
        requires_root_attestation: true,
        wrap_meta: '{"v":1}',
        context: {
          v: 1 as const,
          purpose: 'vault-standard-upgrade-key' as const,
          challengeId: 'vop_kcold',
          nonce: 'nonce',
          expiresAt: '2026-12-15T12:00:00Z',
          rpId: 'sandbox.avibe.bot',
          origin: 'https://sandbox.avibe.bot',
          target: { secretId: 'vlt_k', name: 'LEGACY_KEY', mode: 'keypair-ed25519' as const, publicKey: 'aa'.repeat(32) },
          recipientPublicKeySha256: '6'.repeat(64),
          factors: [{ factorId: 'vaf_1', credentialId: 'Y3JlZA' }],
        },
      }));

      const outcome = await stageStandardKeyUpgrade(
        {
          createVaultStandardUpgradeChallenge,
          reboxVaultStandardUpgrade: vi.fn(),
          stageVaultStandardUpgrade: vi.fn(),
          commitVaultStandardUpgrade: vi.fn(),
        },
        async () => ({
          status,
          lock,
          beginStandardUpgradeKey,
          authorizeStandardUpgradeKey,
          completeStandardUpgradeKey: vi.fn(),
          cancelStandardUpgradeKey: vi.fn(async () => {}),
          verifyStandardUpgradeKey: vi.fn(),
        }),
        vi.fn(),
        'LEGACY_KEY',
        'win-k2',
      );

      expect(outcome).toEqual({ ok: false, reason: 'cancelled' });
      expect(lock).not.toHaveBeenCalled();
      expect(beginStandardUpgradeKey).toHaveBeenCalledTimes(1);
      expect(createVaultStandardUpgradeChallenge).toHaveBeenCalledTimes(1);
    },
  );
});
