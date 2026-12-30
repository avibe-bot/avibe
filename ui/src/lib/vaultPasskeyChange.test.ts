// @vitest-environment jsdom

import { afterEach, describe, expect, it, vi } from 'vitest';

import type { VaultPasskeyStatus } from '@/context/ApiContext';
import {
  passkeyChangeFailureMessage,
  reconcilePasskeyChangeCommit,
  resolvePasskeyRotateExpiry,
  runPasskeyChangeStep1,
  runPasskeyChangeStep2,
  runTwoPasskeysSingleWindowFlow,
  type PasskeyChangeApi,
  type PasskeyChangeSandbox,
  type StagedPasskeyChange,
} from './vaultPasskeyChange';
import {
  PASSKEY_ROTATE_REVOKE_OP,
  parsePasskeyRotateAuthorizeResult,
  parsePasskeyRotateCreateOrRevokeResult,
  parsePasskeyRotateCreateResult,
  parsePasskeyRotateRevokeResult,
  parsePasskeyRotateVerifyResult,
  samePasskeyRootWrapMeta,
  type PasskeyRotateAuthorizeContext,
  type PasskeyRotateSampleRecord,
  type PasskeyRotateVerifyContext,
} from './vaultPasskeyChangeWire';

const OLD_WRAP_META = JSON.stringify({
  v: 2,
  rp_id: 'sandbox.avibe.bot',
  vault_user_handle: 'old-handle',
  copies: [
    {
      kind: 'passkey',
      kdf: 'webauthn-prf-hkdf-sha256',
      credential_id: 'b2xkLWNyZWQ=',
      prf_salt: 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=',
      nonce: 'AAAAAAAAAAAAAAAA',
      wrapped: 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA',
    },
  ],
});

const NEW_WRAP_META = JSON.stringify({
  v: 2,
  rp_id: 'sandbox.avibe.bot',
  vault_user_handle: 'bmV3LWhhbmRsZQ==',
  copies: [
    {
      kind: 'passkey',
      kdf: 'webauthn-prf-hkdf-sha256',
      credential_id: 'bmV3LWNyZWQ=',
      prf_salt: 'BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB=',
      nonce: 'BBBBBBBBBBBBBBBB',
      wrapped: 'BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB',
    },
  ],
});

const TAG1 = 'a'.repeat(64);
const TAG2 = 'a'.repeat(64);

const AUTHZ_CONTEXT: PasskeyRotateAuthorizeContext = {
  v: 1,
  purpose: 'vault-passkey-rotate-authorize',
  rotationId: 'rot_1234567890abcdef',
  challengeId: 'vop_authz_1',
  nonce: 'nonce_1234567890abcdef',
  expiresAt: '2026-12-17T21:00:00.000Z',
  rpId: 'sandbox.avibe.bot',
  origin: 'https://sandbox.avibe.bot',
  vaultHost: 'max-app.avibe.bot',
  protectedCount: 5,
  oldRootSha256: '1'.repeat(64),
  factors: [{ factorId: 'vaf_old', credentialId: 'b2xkLWNyZWQ=' }],
};

const VERIFY_CONTEXT: PasskeyRotateVerifyContext = {
  v: 1,
  purpose: 'vault-passkey-rotate-verify',
  rotationId: 'rot_1234567890abcdef',
  challengeId: 'vop_verify_1',
  nonce: 'nonce_verify_123456789',
  expiresAt: '2026-12-17T21:05:00.000Z',
  rpId: 'sandbox.avibe.bot',
  origin: 'https://sandbox.avibe.bot',
  vaultHost: 'max-app.avibe.bot',
  protectedCount: 5,
  oldRootSha256: '1'.repeat(64),
  serverNonce: 'srv_nonce_1234567890ab',
  newRootSha256: '2'.repeat(64),
  factor: { factorId: 'vaf_new', credentialId: 'bmV3LWNyZWQ=' },
};

const SAMPLE_RECORD: PasskeyRotateSampleRecord = {
  name: 'STRIPE_LIVE_KEY',
  ciphertext: 'Y2lwaGVydGV4dA==',
  nonce: 'AAAAAAAAAAAAAAAA',
  wrap_meta: OLD_WRAP_META,
};

const ASSERTION = {
  id: 'b2xkLWNyZWQ',
  rawId: 'b2xkLWNyZWQ=',
  type: 'public-key' as const,
  response: {
    clientDataJSON: 'e30=',
    authenticatorData: 'AAAA',
    signature: 'BBBB',
    userHandle: 'b2xk',
  },
};

const REGISTRATION = {
  challenge_id: 'vop_reg_1',
  credential: {
    id: 'bmV3LWNyZWQ',
    rawId: 'bmV3LWNyZWQ=',
    type: 'public-key' as const,
    response: {
      clientDataJSON: 'e30=',
      attestationObject: 'AAAA',
      transports: ['internal'],
    },
  },
};

const AUTHZ_REG_OPTIONS = {
  ok: true,
  challenge_id: 'vop_reg_1',
  expires_at: '2026-12-17T21:00:00.000Z',
  rp_id: 'sandbox.avibe.bot',
  origin: 'https://sandbox.avibe.bot',
  webauthn: {
    rp: { name: 'Avibe Vault', id: 'sandbox.avibe.bot' },
    user: { id: 'bmV3LWhhbmRsZQ==', name: 'avibe-vault', displayName: 'Avibe Vault' },
    challenge: 'Y2hhbGxlbmdl',
    pubKeyCredParams: [{ type: 'public-key' as const, alg: -7 }],
    authenticatorSelection: { userVerification: 'required' as const },
  },
};

const PASSKEY_AFTER: VaultPasskeyStatus = {
  configured: true,
  protected_count: 5,
  can_reset: false,
  reset_blocked_reason: 'protected_items_exist',
  can_change: true,
  change_blocked_reason: null,
  staged_change_state: null,
  is_owner: true,
  legacy: false,
};

function makeApi(): PasskeyChangeApi {
  return {
    beginVaultPasskeyChange: vi.fn(),
    authorizeVaultPasskeyChange: vi.fn(),
    stageVaultPasskeyChange: vi.fn(),
    commitVaultPasskeyChange: vi.fn(),
    cancelVaultPasskeyChange: vi.fn().mockResolvedValue({ ok: true, cancelled: true }),
    getVaultVmk: vi.fn(),
    getVaultSettings: vi.fn(),
  };
}

function makeSandbox(): PasskeyChangeSandbox {
  return {
    authorizePasskeyRotate: vi.fn(),
    createReplacementPasskey: vi.fn(),
    verifyReplacementPasskey: vi.fn(),
    cancelPasskeyRotate: vi.fn().mockResolvedValue(undefined),
  };
}

describe('vaultPasskeyChange Step 1 orchestrator', () => {
  it('preopens window synchronously, runs begin -> Tap1 -> authorize -> Tap2 (no rootMetadata) -> stage, and immediately destroys Sandbox #1', async () => {
    const events: string[] = [];
    const api = makeApi();
    const sandbox1 = makeSandbox();
    const close = vi.fn(() => events.push('window.close'));
    const resetSandbox = vi.fn(() => events.push('resetSandbox'));

    let resolveBegin!: (value: unknown) => void;
    vi.mocked(api.beginVaultPasskeyChange).mockImplementation(() => {
      events.push('api.begin');
      return new Promise((resolve) => {
        resolveBegin = resolve;
      }) as never;
    });
    vi.mocked(sandbox1.authorizePasskeyRotate).mockImplementation(async () => {
      events.push('sandbox1.authorizePasskeyRotate');
      return { rotationId: AUTHZ_CONTEXT.rotationId, challengeId: AUTHZ_CONTEXT.challengeId, assertion: ASSERTION };
    });
    vi.mocked(api.authorizeVaultPasskeyChange).mockImplementation(async () => {
      events.push('api.authorize');
      return {
        ok: true,
        rotation_id: AUTHZ_CONTEXT.rotationId,
        server_nonce: VERIFY_CONTEXT.serverNonce,
        vault_user_handle: 'bmV3LWhhbmRsZQ==',
        authz_registration_options: AUTHZ_REG_OPTIONS,
      };
    });
    vi.mocked(sandbox1.createReplacementPasskey).mockImplementation(async (payload) => {
      events.push('sandbox1.createReplacementPasskey');
      expect(payload).not.toHaveProperty('rootMetadata');
      expect(payload.authzRegistrationOptions).toBe(AUTHZ_REG_OPTIONS);
      return {
        rotationId: AUTHZ_CONTEXT.rotationId,
        newWrapMeta: NEW_WRAP_META,
        registration: REGISTRATION,
        tag1: TAG1,
      };
    });
    vi.mocked(api.stageVaultPasskeyChange).mockImplementation(async () => {
      events.push('api.stage');
      return {
        ok: true,
        rotation_id: AUTHZ_CONTEXT.rotationId,
        verify_context: VERIFY_CONTEXT,
        staged_new_wrap_meta: NEW_WRAP_META,
        sample_record: SAMPLE_RECORD,
      };
    });

    const openAuthWindow = vi.fn(() => {
      events.push('openAuthWindow');
      return { id: 'win-step1', close };
    });

    const promise = runPasskeyChangeStep1({
      api,
      getSandbox: async () => sandbox1,
      resetSandbox,
      openAuthWindow,
    });

    // Synchronous preopen MUST happen before /begin resolves.
    expect(events[0]).toBe('openAuthWindow');
    expect(openAuthWindow).toHaveBeenCalledTimes(1);
    expect(openAuthWindow).toHaveBeenCalledWith('passkey_change');

    resolveBegin({
      ok: true,
      rotation_id: AUTHZ_CONTEXT.rotationId,
      context: AUTHZ_CONTEXT,
      wrap_meta: OLD_WRAP_META,
    });

    const outcome = await promise;
    expect(outcome).toEqual({
      ok: true,
      staged: {
        rotationId: AUTHZ_CONTEXT.rotationId,
        verifyContext: VERIFY_CONTEXT,
        stagedNewWrapMeta: NEW_WRAP_META,
        sampleRecord: SAMPLE_RECORD,
        oldWrapMeta: OLD_WRAP_META,
      },
    });
    expect(events).toEqual([
      'openAuthWindow',
      'api.begin',
      'sandbox1.authorizePasskeyRotate',
      'api.authorize',
      'sandbox1.createReplacementPasskey',
      'api.stage',
      'resetSandbox',
      'window.close',
    ]);
    expect(sandbox1.authorizePasskeyRotate).toHaveBeenCalledWith(
      { context: AUTHZ_CONTEXT, wrapMeta: OLD_WRAP_META },
      'win-step1',
    );
    expect(api.stageVaultPasskeyChange).toHaveBeenCalledWith({
      rotation_id: AUTHZ_CONTEXT.rotationId,
      new_wrap_meta: NEW_WRAP_META,
      registration: REGISTRATION,
      tag1: TAG1,
    });
    expect(api.cancelVaultPasskeyChange).not.toHaveBeenCalled();
    expect(sandbox1.cancelPasskeyRotate).not.toHaveBeenCalled();
  });

  it('cancels sandbox + scoped server slot on Tap 1 abort and reports stage=before-create', async () => {
    const api = makeApi();
    const sandbox1 = makeSandbox();
    const close = vi.fn();
    const resetSandbox = vi.fn();

    vi.mocked(api.beginVaultPasskeyChange).mockResolvedValue({
      ok: true,
      rotation_id: AUTHZ_CONTEXT.rotationId,
      context: AUTHZ_CONTEXT,
      wrap_meta: OLD_WRAP_META,
    });
    vi.mocked(sandbox1.authorizePasskeyRotate).mockRejectedValue(
      Object.assign(new Error('cancelled'), { code: 'authorization_cancelled' }),
    );

    const outcome = await runPasskeyChangeStep1({
      api,
      getSandbox: async () => sandbox1,
      resetSandbox,
      openAuthWindow: () => ({ id: 'win-1', close }),
    });

    expect(outcome).toMatchObject({
      ok: false,
      stage: 'before-create',
      reason: 'cancelled',
      code: 'authorization_cancelled',
    });
    expect(close).toHaveBeenCalledOnce();
    expect(sandbox1.cancelPasskeyRotate).toHaveBeenCalledOnce();
    expect(api.cancelVaultPasskeyChange).toHaveBeenCalledWith({ rotation_id: AUTHZ_CONTEXT.rotationId });
    expect(resetSandbox).not.toHaveBeenCalled();
  });

  it('reports stage=after-create and cleans up when /stage fails after Tap 2 created a passkey', async () => {
    const api = makeApi();
    const sandbox1 = makeSandbox();
    const close = vi.fn();

    vi.mocked(api.beginVaultPasskeyChange).mockResolvedValue({
      ok: true,
      rotation_id: AUTHZ_CONTEXT.rotationId,
      context: AUTHZ_CONTEXT,
      wrap_meta: OLD_WRAP_META,
    });
    vi.mocked(sandbox1.authorizePasskeyRotate).mockResolvedValue({
      rotationId: AUTHZ_CONTEXT.rotationId,
      challengeId: AUTHZ_CONTEXT.challengeId,
      assertion: ASSERTION,
    });
    vi.mocked(api.authorizeVaultPasskeyChange).mockResolvedValue({
      ok: true,
      rotation_id: AUTHZ_CONTEXT.rotationId,
      server_nonce: VERIFY_CONTEXT.serverNonce,
      vault_user_handle: 'bmV3LWhhbmRsZQ==',
      authz_registration_options: AUTHZ_REG_OPTIONS,
    });
    vi.mocked(sandbox1.createReplacementPasskey).mockResolvedValue({
      rotationId: AUTHZ_CONTEXT.rotationId,
      newWrapMeta: NEW_WRAP_META,
      registration: REGISTRATION,
      tag1: TAG1,
    });
    vi.mocked(api.stageVaultPasskeyChange).mockResolvedValue({
      ok: false,
      code: 'root_mismatch',
    });

    const outcome = await runPasskeyChangeStep1({
      api,
      getSandbox: async () => sandbox1,
      resetSandbox: vi.fn(),
      openAuthWindow: () => ({ id: 'win-1', close }),
    });

    expect(outcome).toMatchObject({
      ok: false,
      stage: 'after-create',
      reason: 'root_mismatch',
      code: 'root_mismatch',
    });
    expect(api.cancelVaultPasskeyChange).toHaveBeenCalledWith({ rotation_id: AUTHZ_CONTEXT.rotationId });
  });

  it('returns popup_blocked immediately when authorization window cannot open', async () => {
    const api = makeApi();
    const outcome = await runPasskeyChangeStep1({
      api,
      openAuthWindow: () => null,
    });
    expect(outcome).toMatchObject({ ok: false, stage: 'before-create', reason: 'popup_blocked' });
    expect(api.beginVaultPasskeyChange).not.toHaveBeenCalled();
  });
});

describe('vaultPasskeyChange Step 2 orchestrator', () => {
  const STAGED: StagedPasskeyChange = {
    rotationId: AUTHZ_CONTEXT.rotationId,
    verifyContext: VERIFY_CONTEXT,
    stagedNewWrapMeta: NEW_WRAP_META,
    sampleRecord: SAMPLE_RECORD,
    oldWrapMeta: OLD_WRAP_META,
  };

  it('preopens fresh window synchronously, runs Tap 3 on Sandbox #2, and commits atomically', async () => {
    const events: string[] = [];
    const api = makeApi();
    const sandbox2 = makeSandbox();
    const close = vi.fn(() => events.push('window.close'));
    const onConfirming = vi.fn();

    vi.mocked(sandbox2.verifyReplacementPasskey).mockImplementation(async (payload, winId) => {
      events.push(`sandbox2.verify:${winId}`);
      expect(payload).toEqual({
        context: VERIFY_CONTEXT,
        stagedNewWrapMeta: NEW_WRAP_META,
        sampleRecord: SAMPLE_RECORD,
      });
      return {
        rotationId: VERIFY_CONTEXT.rotationId,
        challengeId: VERIFY_CONTEXT.challengeId,
        assertion: ASSERTION,
        tag2: TAG2,
      };
    });
    vi.mocked(api.commitVaultPasskeyChange).mockImplementation(async () => {
      events.push('api.commit');
      return { ok: true, changed: true, wrap_meta: NEW_WRAP_META, passkey: PASSKEY_AFTER };
    });

    const openAuthWindow = vi.fn(() => {
      events.push('openAuthWindow');
      return { id: 'win-step2', close };
    });
    const outcome = await runPasskeyChangeStep2(
      {
        api,
        getSandbox: async () => sandbox2,
        openAuthWindow,
      },
      STAGED,
      { onConfirming },
    );
    expect(openAuthWindow).toHaveBeenCalledWith('passkey_change');

    expect(outcome).toEqual({
      ok: true,
      changed: true,
      wrapMeta: NEW_WRAP_META,
      passkey: PASSKEY_AFTER,
    });
    expect(events).toEqual(['openAuthWindow', 'sandbox2.verify:win-step2', 'window.close', 'api.commit']);
    expect(onConfirming).not.toHaveBeenCalled();
    expect(api.commitVaultPasskeyChange).toHaveBeenCalledWith({
      rotation_id: STAGED.rotationId,
      challenge_id: VERIFY_CONTEXT.challengeId,
      assertion: ASSERTION,
      tag2: TAG2,
    });
  });

  it('reconciles lost /commit response by fencing with /cancel FIRST, then uncached vmk/settings -> changed when new wrap_meta is active', async () => {
    const events: string[] = [];
    const api = makeApi();
    const sandbox2 = makeSandbox();
    const onConfirming = vi.fn(() => events.push('onConfirming'));

    vi.mocked(sandbox2.verifyReplacementPasskey).mockResolvedValue({
      rotationId: VERIFY_CONTEXT.rotationId,
      challengeId: VERIFY_CONTEXT.challengeId,
      assertion: ASSERTION,
      tag2: TAG2,
    });
    vi.mocked(api.commitVaultPasskeyChange).mockRejectedValue(new TypeError('Failed to fetch'));
    vi.mocked(api.cancelVaultPasskeyChange).mockImplementation(async (payload) => {
      events.push(`cancel:${payload?.rotation_id}`);
      return { ok: true, cancelled: false, passkey: PASSKEY_AFTER };
    });
    // Return reordered keys + record scheme to verify canonical root equality.
    const reorderedNew = JSON.stringify({
      copies: JSON.parse(NEW_WRAP_META).copies,
      vault_user_handle: 'bmV3LWhhbmRsZQ==',
      rp_id: 'sandbox.avibe.bot',
      v: 2,
      scheme: 'avibe-protected-v2',
    });
    vi.mocked(api.getVaultVmk).mockImplementation(async () => {
      events.push('getVaultVmk');
      return { ok: true, exists: true, wrap_meta: reorderedNew };
    });
    vi.mocked(api.getVaultSettings).mockResolvedValue({
      ok: true,
      settings: { unlock_window_seconds: 600, strict_approvals: false, last_grant_ttl: 300 },
      policy: { windowSeconds: 600, strictApprovals: false, parentValueSealAllowed: true },
      passkey: PASSKEY_AFTER,
    });

    const outcome = await runPasskeyChangeStep2(
      {
        api,
        getSandbox: async () => sandbox2,
        openAuthWindow: () => ({ id: 'win-2', close: vi.fn() }),
      },
      STAGED,
      { onConfirming },
    );

    expect(events).toEqual(['onConfirming', `cancel:${STAGED.rotationId}`, 'getVaultVmk']);
    expect(api.getVaultVmk).toHaveBeenCalledWith({ cache: false });
    expect(api.getVaultSettings).toHaveBeenCalledOnce();
    expect(outcome).toEqual({
      ok: true,
      changed: true,
      wrapMeta: reorderedNew,
      passkey: PASSKEY_AFTER,
    });
  });

  it('reconciles lost /commit response -> returns commit_uncertain_unchanged only after /cancel succeeds and vmk matches oldWrapMeta', async () => {
    const api = makeApi();
    const sandbox2 = makeSandbox();
    const onConfirming = vi.fn();

    vi.mocked(sandbox2.verifyReplacementPasskey).mockResolvedValue({
      rotationId: VERIFY_CONTEXT.rotationId,
      challengeId: VERIFY_CONTEXT.challengeId,
      assertion: ASSERTION,
      tag2: TAG2,
    });
    vi.mocked(api.commitVaultPasskeyChange).mockRejectedValue(new Error('timeout'));
    vi.mocked(api.cancelVaultPasskeyChange).mockResolvedValue({
      ok: true,
      cancelled: true,
      passkey: PASSKEY_AFTER,
    });
    vi.mocked(api.getVaultVmk).mockResolvedValue({ ok: true, exists: true, wrap_meta: OLD_WRAP_META });
    vi.mocked(api.getVaultSettings).mockResolvedValue({
      ok: true,
      settings: { unlock_window_seconds: 600, strict_approvals: false, last_grant_ttl: 300 },
      policy: { windowSeconds: 600, strictApprovals: false, parentValueSealAllowed: true },
      passkey: PASSKEY_AFTER,
    });

    const outcome = await runPasskeyChangeStep2(
      {
        api,
        getSandbox: async () => sandbox2,
        openAuthWindow: () => ({ id: 'win-2', close: vi.fn() }),
      },
      STAGED,
      { onConfirming },
    );

    expect(onConfirming).toHaveBeenCalledOnce();
    expect(api.cancelVaultPasskeyChange).toHaveBeenCalledExactlyOnceWith({ rotation_id: STAGED.rotationId });
    expect(outcome).toEqual({
      ok: false,
      reason: 'commit_uncertain_unchanged',
      code: 'commit_uncertain_unchanged',
      passkey: PASSKEY_AFTER,
    });
  });

  it('returns commit_uncertain (never unchanged) when /cancel fails during lost-response reconciliation', async () => {
    const api = makeApi();
    const sandbox2 = makeSandbox();
    const onConfirming = vi.fn();

    vi.mocked(sandbox2.verifyReplacementPasskey).mockResolvedValue({
      rotationId: VERIFY_CONTEXT.rotationId,
      challengeId: VERIFY_CONTEXT.challengeId,
      assertion: ASSERTION,
      tag2: TAG2,
    });
    vi.mocked(api.commitVaultPasskeyChange).mockRejectedValue(new TypeError('network down'));
    vi.mocked(api.cancelVaultPasskeyChange).mockRejectedValue(new TypeError('still offline'));

    const outcome = await runPasskeyChangeStep2(
      {
        api,
        getSandbox: async () => sandbox2,
        openAuthWindow: () => ({ id: 'win-2', close: vi.fn() }),
      },
      STAGED,
      { onConfirming },
    );

    expect(onConfirming).toHaveBeenCalledOnce();
    expect(api.getVaultVmk).not.toHaveBeenCalled();
    expect(outcome).toEqual({
      ok: false,
      reason: 'commit_uncertain',
      code: 'commit_uncertain',
    });
  });

  it('returns commit_uncertain (never unchanged) when /cancel succeeds but GET /api/vault/vmk fails or returns unknown root', async () => {
    const api = makeApi();
    vi.mocked(api.cancelVaultPasskeyChange).mockResolvedValue({ ok: true, cancelled: false });
    vi.mocked(api.getVaultSettings).mockRejectedValue(new Error('502'));
    vi.mocked(api.getVaultVmk).mockRejectedValueOnce(new Error('502'));

    const failedRead = await reconcilePasskeyChangeCommit({
      api,
      rotationId: STAGED.rotationId,
      oldWrapMeta: OLD_WRAP_META,
      stagedNewWrapMeta: NEW_WRAP_META,
    });
    expect(failedRead).toEqual({ ok: false, outcome: 'uncertain' });

    const unrelatedRoot = JSON.stringify({ v: 2, copies: [{ kind: 'passkey', credential_id: 'other' }] });
    vi.mocked(api.getVaultVmk).mockResolvedValueOnce({ ok: true, exists: true, wrap_meta: unrelatedRoot });
    const unknownRoot = await reconcilePasskeyChangeCommit({
      api,
      rotationId: STAGED.rotationId,
      oldWrapMeta: OLD_WRAP_META,
      stagedNewWrapMeta: NEW_WRAP_META,
    });
    expect(unknownRoot).toEqual({ ok: false, outcome: 'uncertain' });
  });

  it('routes /commit state_changed through fenced reconciliation and resolves changed when new root is active', async () => {
    const api = makeApi();
    const sandbox2 = makeSandbox();
    const onConfirming = vi.fn();

    vi.mocked(sandbox2.verifyReplacementPasskey).mockResolvedValue({
      rotationId: VERIFY_CONTEXT.rotationId,
      challengeId: VERIFY_CONTEXT.challengeId,
      assertion: ASSERTION,
      tag2: TAG2,
    });
    vi.mocked(api.commitVaultPasskeyChange).mockResolvedValue({
      ok: false,
      code: 'state_changed',
    });
    vi.mocked(api.cancelVaultPasskeyChange).mockResolvedValue({ ok: true, cancelled: false, passkey: PASSKEY_AFTER });
    vi.mocked(api.getVaultVmk).mockResolvedValue({ ok: true, exists: true, wrap_meta: NEW_WRAP_META });
    vi.mocked(api.getVaultSettings).mockResolvedValue({
      ok: true,
      settings: { unlock_window_seconds: 600, strict_approvals: false, last_grant_ttl: 300 },
      policy: { windowSeconds: 600, strictApprovals: false, parentValueSealAllowed: true },
      passkey: PASSKEY_AFTER,
    });

    const outcome = await runPasskeyChangeStep2(
      {
        api,
        getSandbox: async () => sandbox2,
        openAuthWindow: () => ({ id: 'win-2', close: vi.fn() }),
      },
      STAGED,
      { onConfirming },
    );

    expect(onConfirming).toHaveBeenCalledOnce();
    expect(api.cancelVaultPasskeyChange).toHaveBeenCalledExactlyOnceWith({ rotation_id: STAGED.rotationId });
    expect(outcome).toEqual({
      ok: true,
      changed: true,
      wrapMeta: NEW_WRAP_META,
      passkey: PASSKEY_AFTER,
    });
  });

  it('routes unrecognized non-ok /commit error codes through fenced reconciliation instead of treating them as definite refusal', async () => {
    const api = makeApi();
    const sandbox2 = makeSandbox();
    const onConfirming = vi.fn();

    vi.mocked(sandbox2.verifyReplacementPasskey).mockResolvedValue({
      rotationId: VERIFY_CONTEXT.rotationId,
      challengeId: VERIFY_CONTEXT.challengeId,
      assertion: ASSERTION,
      tag2: TAG2,
    });
    vi.mocked(api.commitVaultPasskeyChange).mockResolvedValue({
      ok: false,
      code: 'upstream_gateway_timeout',
    });
    vi.mocked(api.cancelVaultPasskeyChange).mockResolvedValue({ ok: true, cancelled: false, passkey: PASSKEY_AFTER });
    vi.mocked(api.getVaultVmk).mockResolvedValue({ ok: true, exists: true, wrap_meta: NEW_WRAP_META });
    vi.mocked(api.getVaultSettings).mockResolvedValue({
      ok: true,
      settings: { unlock_window_seconds: 600, strict_approvals: false, last_grant_ttl: 300 },
      policy: { windowSeconds: 600, strictApprovals: false, parentValueSealAllowed: true },
      passkey: PASSKEY_AFTER,
    });

    const outcome = await runPasskeyChangeStep2(
      {
        api,
        getSandbox: async () => sandbox2,
        openAuthWindow: () => ({ id: 'win-2', close: vi.fn() }),
      },
      STAGED,
      { onConfirming },
    );

    expect(onConfirming).toHaveBeenCalledOnce();
    expect(api.cancelVaultPasskeyChange).toHaveBeenCalledExactlyOnceWith({ rotation_id: STAGED.rotationId });
    expect(outcome).toEqual({
      ok: true,
      changed: true,
      wrapMeta: NEW_WRAP_META,
      passkey: PASSKEY_AFTER,
    });
  });

  it('does not enter confirming on definitive server rejection (proof_mismatch)', async () => {
    const api = makeApi();
    const sandbox2 = makeSandbox();
    const onConfirming = vi.fn();

    vi.mocked(sandbox2.verifyReplacementPasskey).mockResolvedValue({
      rotationId: VERIFY_CONTEXT.rotationId,
      challengeId: VERIFY_CONTEXT.challengeId,
      assertion: ASSERTION,
      tag2: TAG2,
    });
    vi.mocked(api.commitVaultPasskeyChange).mockResolvedValue({
      ok: false,
      code: 'proof_mismatch',
    });

    const outcome = await runPasskeyChangeStep2(
      {
        api,
        getSandbox: async () => sandbox2,
        openAuthWindow: () => ({ id: 'win-2', close: vi.fn() }),
      },
      STAGED,
      { onConfirming },
    );

    expect(onConfirming).not.toHaveBeenCalled();
    expect(outcome).toMatchObject({ ok: false, reason: 'proof_mismatch', code: 'proof_mismatch' });
  });
});

describe('vaultPasskeyChangeWire parsers and root comparator', () => {
  it('validates exact sandbox RPC result shapes and rejects mismatched ids or malformed tags', () => {
    expect(
      parsePasskeyRotateAuthorizeResult(
        { rotationId: AUTHZ_CONTEXT.rotationId, challengeId: AUTHZ_CONTEXT.challengeId, assertion: ASSERTION },
        AUTHZ_CONTEXT,
      ),
    ).not.toBeNull();
    expect(
      parsePasskeyRotateAuthorizeResult(
        { rotationId: 'wrong', challengeId: AUTHZ_CONTEXT.challengeId, assertion: ASSERTION },
        AUTHZ_CONTEXT,
      ),
    ).toBeNull();

    expect(
      parsePasskeyRotateCreateResult(
        { rotationId: AUTHZ_CONTEXT.rotationId, newWrapMeta: NEW_WRAP_META, registration: REGISTRATION, tag1: TAG1 },
        AUTHZ_CONTEXT.rotationId,
      ),
    ).not.toBeNull();
    expect(
      parsePasskeyRotateCreateResult(
        {
          rotationId: AUTHZ_CONTEXT.rotationId,
          newWrapMeta: NEW_WRAP_META,
          registration: REGISTRATION,
          tag1: TAG1,
          confirmUnverifiedStore: true,
        },
        AUTHZ_CONTEXT.rotationId,
      ),
    ).toMatchObject({ confirmUnverifiedStore: true });
    expect(
      parsePasskeyRotateCreateResult(
        {
          rotationId: AUTHZ_CONTEXT.rotationId,
          newWrapMeta: NEW_WRAP_META,
          registration: REGISTRATION,
          tag1: TAG1,
          confirmUnverifiedStore: 'yes',
        },
        AUTHZ_CONTEXT.rotationId,
      ),
    ).toBeNull();
    expect(
      parsePasskeyRotateCreateResult(
        { rotationId: AUTHZ_CONTEXT.rotationId, newWrapMeta: NEW_WRAP_META, registration: REGISTRATION, tag1: 'not-hex' },
        AUTHZ_CONTEXT.rotationId,
      ),
    ).toBeNull();

    expect(
      parsePasskeyRotateVerifyResult(
        { rotationId: VERIFY_CONTEXT.rotationId, challengeId: VERIFY_CONTEXT.challengeId, assertion: ASSERTION, tag2: TAG2 },
        VERIFY_CONTEXT,
      ),
    ).not.toBeNull();
    expect(
      parsePasskeyRotateVerifyResult(
        { rotationId: VERIFY_CONTEXT.rotationId, challengeId: 'wrong', assertion: ASSERTION, tag2: TAG2 },
        VERIFY_CONTEXT,
      ),
    ).toBeNull();

    expect(samePasskeyRootWrapMeta(OLD_WRAP_META, OLD_WRAP_META)).toBe(true);
    expect(samePasskeyRootWrapMeta(OLD_WRAP_META, NEW_WRAP_META)).toBe(false);
  });

  it.each([
    'passkey_wrong_credential',
    'passkey_uv_missing',
    'passkey_prf_mismatch',
  ] as const)('formats %s through the shared errors catalog', (code) => {
    const t = ((key: string, opts?: { defaultValue?: string }) =>
      key === `errors.${code}` ? `translated:${code}` : (opts?.defaultValue ?? key)) as unknown as Parameters<typeof passkeyChangeFailureMessage>[0];
    expect(passkeyChangeFailureMessage(t, { reason: 'failed', code })).toBe(`translated:${code}`);
  });
});

describe('Two Independent Passkeys wire & orchestrator (add, confirmLegacyNotApple, halfway revoke)', () => {
  const COMMITMENT = 'c'.repeat(64);
  const REWRAPPED_DIGEST = 'd'.repeat(64);
  const REWRAPPED = [
    {
      record_key: 'sec_1:',
      name: 'API_KEY',
      field: null,
      dek_nonce: 'MTIzNDU2Nzg5MDEy',
      wrapped_dek: 'MTIzNDU2Nzg5MDEyMzQ1Njc4OTAxMjM0NTY3ODkwMTIzNDU2Nzg5MDEyMzQ1Njc4',
    },
  ];
  const ROLLBACK_ROOT_META = {
    v: 1 as const,
    nonce: 'MTIzNDU2Nzg5MDEy',
    ciphertext: 'MTIzNDU2Nzg5MDEyMzQ1Njc4',
  };

  it('mode "add" forwards confirmLegacyNotApple from sandbox to /stage, accepts sample_record: null, and NEVER passes allowLegacyAppleConfirm', async () => {
    const api: PasskeyChangeApi = {
      beginVaultPasskeyChange: vi.fn().mockResolvedValue({
        ok: true,
        rotation_id: 'rot_add_1',
        mode: 'add',
        existing_provider_id: null,
        context: { ...AUTHZ_CONTEXT, rotationId: 'rot_add_1', mode: 'add', protectedCount: 0 },
        wrap_meta: OLD_WRAP_META,
      }),
      authorizeVaultPasskeyChange: vi.fn().mockResolvedValue({
        ok: true,
        rotation_id: 'rot_add_1',
        server_nonce: 'srv_add_1',
        vault_user_handle: 'new-handle-add',
        authz_registration_options: {
          challenge_id: 'reg_add_1',
          webauthn: { user: { id: 'new-handle-add' }, excludeCredentials: [{ type: 'public-key', id: 'cred_old_1' }] },
        },
      }),
      stageVaultPasskeyChange: vi.fn().mockResolvedValue({
        ok: true,
        rotation_id: 'rot_add_1',
        verify_context: { ...VERIFY_CONTEXT, rotationId: 'rot_add_1', mode: 'add', protectedCount: 0 },
        staged_new_wrap_meta: NEW_WRAP_META,
        sample_record: null,
      }),
      commitVaultPasskeyChange: vi.fn(),
      cancelVaultPasskeyChange: vi.fn(),
      getVaultVmk: vi.fn(),
      getVaultSettings: vi.fn(),
    };
    const sandbox: PasskeyChangeSandbox = {
      authorizePasskeyRotate: vi.fn().mockResolvedValue({
        rotationId: 'rot_add_1',
        challengeId: AUTHZ_CONTEXT.challengeId,
        assertion: ASSERTION,
      }),
      createReplacementPasskey: vi.fn().mockResolvedValue({
        rotationId: 'rot_add_1',
        newWrapMeta: NEW_WRAP_META,
        registration: REGISTRATION,
        tag1: TAG1,
        confirmLegacyNotApple: true,
        providerId: 'apple_passwords',
        independence: 'verified',
      }),
      verifyReplacementPasskey: vi.fn(),
      cancelPasskeyRotate: vi.fn().mockResolvedValue(undefined),
    };
    const resetSandbox = vi.fn();

    const outcome = await runPasskeyChangeStep1(
      {
        api,
        getSandbox: async () => sandbox,
        resetSandbox,
        openAuthWindow: () => ({ id: 'win_add', close: vi.fn() }),
      },
      { mode: 'add' },
    );

    expect(outcome.ok).toBe(true);
    if (outcome.ok && 'staged' in outcome) {
      expect(outcome.staged.sampleRecord).toBeNull();
      expect(outcome.staged.mode).toBe('add');
    }
    expect(api.beginVaultPasskeyChange).toHaveBeenCalledWith({ mode: 'add' });
    // NEVER pass allowLegacyAppleConfirm from Avibe page to sandbox!
    expect(sandbox.createReplacementPasskey).toHaveBeenCalledWith(
      expect.not.objectContaining({ allowLegacyAppleConfirm: expect.anything() }),
    );
    expect(api.stageVaultPasskeyChange).toHaveBeenCalledWith({
      rotation_id: 'rot_add_1',
      new_wrap_meta: NEW_WRAP_META,
      registration: REGISTRATION,
      tag1: TAG1,
      confirm_legacy_not_apple: true,
    });
    expect(resetSandbox).toHaveBeenCalledTimes(1);
  });

  it('forwards exact snake_case revoke payload (including rollback_clear_commitment and rollback_root_meta) for both explicit and sandbox-initiated halfway revoke', async () => {
    const revokePayload = {
      rotation_id: 'rot_rev_1',
      new_wrap_meta: NEW_WRAP_META,
      rewrapped_records: REWRAPPED,
      rewrapped_digest: REWRAPPED_DIGEST,
      rollback_clear_commitment: COMMITMENT,
      rollback_root_meta: ROLLBACK_ROOT_META,
    };

    expect(PASSKEY_ROTATE_REVOKE_OP).toBe('revokePasskeyRotate');
    expect(parsePasskeyRotateRevokeResult(revokePayload, 'rot_rev_1')).toEqual(revokePayload);
    expect(parsePasskeyRotateRevokeResult({ ...revokePayload, rollback_clear_commitment: 'bad' }, 'rot_rev_1')).toBeNull();
    expect(parsePasskeyRotateCreateOrRevokeResult(revokePayload, 'rot_rev_1')).toEqual({
      kind: 'revoke',
      ...revokePayload,
    });

    const revokeVaultPasskeyChange = vi.fn().mockResolvedValue({
      ok: true,
      changed: true,
      wrap_meta: NEW_WRAP_META,
      passkey: PASSKEY_AFTER,
    });
    const api: PasskeyChangeApi = {
      beginVaultPasskeyChange: vi.fn().mockResolvedValue({
        ok: true,
        rotation_id: 'rot_rev_1',
        mode: 'replace',
        target_factor_id: 'vaf_target',
        authorizing_factor_id: 'vaf_survivor',
        surviving_provider_id: '1password',
        context: { ...AUTHZ_CONTEXT, rotationId: 'rot_rev_1', mode: 'replace' },
        wrap_meta: OLD_WRAP_META,
      }),
      authorizeVaultPasskeyChange: vi.fn().mockResolvedValue({
        ok: true,
        rotation_id: 'rot_rev_1',
        server_nonce: 'srv_rev_1',
        vault_user_handle: 'h_rev',
        authz_registration_options: { challenge_id: 'reg_rev', webauthn: {} },
        records: [{ ...REWRAPPED[0], record_meta: null }],
      }),
      stageVaultPasskeyChange: vi.fn(),
      commitVaultPasskeyChange: vi.fn(),
      revokeVaultPasskeyChange,
      cancelVaultPasskeyChange: vi.fn(),
      getVaultVmk: vi.fn(),
      getVaultSettings: vi.fn(),
    };
    const sandbox: PasskeyChangeSandbox = {
      authorizePasskeyRotate: vi.fn().mockResolvedValue({
        rotationId: 'rot_rev_1',
        challengeId: AUTHZ_CONTEXT.challengeId,
        assertion: ASSERTION,
      }),
      createReplacementPasskey: vi.fn().mockResolvedValue({ kind: 'revoke', ...revokePayload }),
      verifyReplacementPasskey: vi.fn(),
      revokePasskeyRotate: vi.fn().mockResolvedValue(revokePayload),
      cancelPasskeyRotate: vi.fn().mockResolvedValue(undefined),
    };
    const resetSandbox = vi.fn();

    // Path A: sandbox returns `{ kind: 'revoke-chosen' }` -> host calls `revokePasskeyRotate` -> `/change/revoke`
    vi.mocked(sandbox.createReplacementPasskey).mockResolvedValueOnce({
      kind: 'revoke-chosen',
      rotationId: 'rot_rev_1',
    });
    const revokedA = await runTwoPasskeysSingleWindowFlow(
      {
        api,
        getSandbox: async () => sandbox,
        resetSandbox,
        openAuthWindow: () => ({ id: 'win_rev_1', close: vi.fn() }),
      },
      { mode: 'replace', targetFactorId: 'vaf_target' },
    );
    expect(revokedA).toEqual({
      ok: true,
      action: 'revoked',
      wrapMeta: NEW_WRAP_META,
      passkey: PASSKEY_AFTER,
    });
    expect(revokeVaultPasskeyChange).toHaveBeenCalledWith(revokePayload);
    expect(resetSandbox).toHaveBeenCalledTimes(1);

    // Path B: sandbox-initiated halfway revoke returned inline inside `createReplacementPasskey` (`{ kind: 'revoke', ... }`)
    revokeVaultPasskeyChange.mockClear();
    const outcomeB = await runTwoPasskeysSingleWindowFlow(
      {
        api,
        getSandbox: async () => sandbox,
        resetSandbox,
        openAuthWindow: () => ({ id: 'win_rev_2', close: vi.fn() }),
      },
      { mode: 'replace', targetFactorId: 'vaf_target' },
    );
    expect(outcomeB).toEqual({
      ok: true,
      action: 'revoked',
      wrapMeta: NEW_WRAP_META,
      passkey: PASSKEY_AFTER,
    });
    expect(revokeVaultPasskeyChange).toHaveBeenCalledWith(revokePayload);
    expect(api.stageVaultPasskeyChange).not.toHaveBeenCalled();
  });

  it('on passkey_rotate_expired, ONLY tells sandbox unchanged/unchanged-made after /cancel confirms ok:true; NEVER tells unchanged when /cancel fails or times out', async () => {
    const resolvePasskeyRotateExpired = vi.fn().mockResolvedValue(undefined);
    const baseApi = {
      cancelVaultPasskeyChange: vi.fn(),
      getVaultVmk: vi.fn(),
      getVaultSettings: vi.fn(),
    };

    // 1. /cancel confirms ok:true with madePasskey: true -> sends 'unchanged-made'
    baseApi.cancelVaultPasskeyChange.mockResolvedValueOnce({ ok: true, cancelled: true });
    const confirmedMade = await resolvePasskeyRotateExpiry({
      api: baseApi,
      sandbox: { resolvePasskeyRotateExpired },
      rotationId: 'rot_exp_1',
      flow: 'add',
      madePasskey: true,
    });
    expect(confirmedMade).toBe('unchanged-made');
    expect(resolvePasskeyRotateExpired).toHaveBeenLastCalledWith({
      outcome: 'unchanged-made',
      flow: 'add',
    });

    // 2. /cancel confirms ok:true with madePasskey: false -> sends 'unchanged'
    baseApi.cancelVaultPasskeyChange.mockResolvedValueOnce({ ok: true, cancelled: true });
    const confirmedClean = await resolvePasskeyRotateExpiry({
      api: baseApi,
      sandbox: { resolvePasskeyRotateExpired },
      rotationId: 'rot_exp_2',
      flow: 'replace',
      madePasskey: false,
    });
    expect(confirmedClean).toBe('unchanged');
    expect(resolvePasskeyRotateExpired).toHaveBeenLastCalledWith({
      outcome: 'unchanged',
      flow: 'replace',
    });

    // 3. /cancel throws network error -> MUST send 'unknown', NEVER 'unchanged'
    baseApi.cancelVaultPasskeyChange.mockRejectedValueOnce(new Error('network down'));
    const failedOutcome = await resolvePasskeyRotateExpiry({
      api: baseApi,
      sandbox: { resolvePasskeyRotateExpired },
      rotationId: 'rot_exp_3',
      flow: 'add',
      madePasskey: true,
    });
    expect(failedOutcome).toBe('unknown');
    expect(resolvePasskeyRotateExpired).toHaveBeenLastCalledWith({
      outcome: 'unknown',
      flow: 'add',
    });

    // 4. /cancel returns ok:false -> MUST send 'unknown', NEVER 'unchanged'
    baseApi.cancelVaultPasskeyChange.mockResolvedValueOnce({ ok: false, code: 'state_changed' });
    const refusedOutcome = await resolvePasskeyRotateExpiry({
      api: baseApi,
      sandbox: { resolvePasskeyRotateExpired },
      rotationId: 'rot_exp_4',
      flow: 'replace',
      madePasskey: false,
    });
    expect(refusedOutcome).toBe('unknown');
    expect(resolvePasskeyRotateExpired).toHaveBeenLastCalledWith({
      outcome: 'unknown',
      flow: 'replace',
    });

    // 5. /cancel times out (never settles) -> MUST send 'unknown', NEVER 'unchanged'
    baseApi.cancelVaultPasskeyChange.mockReturnValueOnce(new Promise(() => {}));
    const timedOutOutcome = await resolvePasskeyRotateExpiry({
      api: baseApi,
      sandbox: { resolvePasskeyRotateExpired },
      rotationId: 'rot_exp_5',
      flow: 'add',
      madePasskey: true,
      timeoutMs: 25,
    });
    expect(timedOutOutcome).toBe('unknown');
    expect(resolvePasskeyRotateExpired).toHaveBeenLastCalledWith({
      outcome: 'unknown',
      flow: 'add',
    });
  });

  it('reconciles lost /change/revoke responses: adopts committed root or surfaces commit_uncertain instead of falsely reporting failure', async () => {
    const revokePayload = {
      rotation_id: 'rot_rev_lost',
      new_wrap_meta: NEW_WRAP_META,
      rewrapped_records: REWRAPPED,
      rewrapped_digest: REWRAPPED_DIGEST,
      rollback_clear_commitment: COMMITMENT,
      rollback_root_meta: ROLLBACK_ROOT_META,
    };
    const makeDeps = (vmkWrapMeta: string | null, cancelOk = true) => {
      const resetSandbox = vi.fn();
      const api: PasskeyChangeApi = {
        beginVaultPasskeyChange: vi.fn().mockResolvedValue({
          ok: true,
          rotation_id: 'rot_rev_lost',
          mode: 'replace',
          target_factor_id: 'vaf_target',
          authorizing_factor_id: 'vaf_survivor',
          surviving_provider_id: '1password',
          context: { ...AUTHZ_CONTEXT, rotationId: 'rot_rev_lost', mode: 'replace' },
          wrap_meta: OLD_WRAP_META,
        }),
        authorizeVaultPasskeyChange: vi.fn().mockResolvedValue({
          ok: true,
          rotation_id: 'rot_rev_lost',
          server_nonce: 'srv_rev_lost',
          vault_user_handle: 'h_rev',
          authz_registration_options: { challenge_id: 'reg_rev', webauthn: {} },
          records: [{ ...REWRAPPED[0], record_meta: null }],
        }),
        stageVaultPasskeyChange: vi.fn(),
        commitVaultPasskeyChange: vi.fn(),
        revokeVaultPasskeyChange: vi.fn().mockRejectedValue(new Error('network reset')),
        cancelVaultPasskeyChange: vi.fn().mockResolvedValue({ ok: cancelOk, cancelled: false, passkey: PASSKEY_AFTER }),
        getVaultVmk: vi.fn().mockResolvedValue(
          vmkWrapMeta ? { ok: true, exists: true, wrap_meta: vmkWrapMeta } : { ok: false, exists: false, wrap_meta: null },
        ),
        getVaultSettings: vi.fn().mockResolvedValue({ ok: true, passkey: PASSKEY_AFTER }),
      };
      const sandbox: PasskeyChangeSandbox = {
        authorizePasskeyRotate: vi.fn().mockResolvedValue({
          rotationId: 'rot_rev_lost',
          challengeId: AUTHZ_CONTEXT.challengeId,
          assertion: ASSERTION,
        }),
        createReplacementPasskey: vi.fn().mockResolvedValue({ kind: 'revoke', ...revokePayload }),
        verifyReplacementPasskey: vi.fn(),
        revokePasskeyRotate: vi.fn().mockResolvedValue(revokePayload),
        cancelPasskeyRotate: vi.fn().mockResolvedValue(undefined),
      };
      return { api, sandbox, resetSandbox };
    };

    // Case 1: /change/revoke committed on server before response dropped -> reconciles to ok:true, action:'revoked'
    const committed = makeDeps(NEW_WRAP_META, true);
    const outcome1 = await runTwoPasskeysSingleWindowFlow(
      {
        api: committed.api,
        getSandbox: async () => committed.sandbox,
        resetSandbox: committed.resetSandbox,
        openAuthWindow: () => ({ id: 'win_lost_1', close: vi.fn() }),
      },
      { mode: 'replace', targetFactorId: 'vaf_target' },
    );
    expect(outcome1).toEqual({ ok: true, action: 'revoked', wrapMeta: NEW_WRAP_META, passkey: PASSKEY_AFTER });
    expect(committed.resetSandbox).toHaveBeenCalledTimes(1);

    // Case 2: sandbox-initiated revoke response lost and reconciliation cannot confirm -> returns commit_uncertain
    const uncertain = makeDeps(null, false);
    const outcome2 = await runTwoPasskeysSingleWindowFlow(
      {
        api: uncertain.api,
        getSandbox: async () => uncertain.sandbox,
        resetSandbox: uncertain.resetSandbox,
        openAuthWindow: () => ({ id: 'win_lost_2', close: vi.fn() }),
      },
      { mode: 'replace', targetFactorId: 'vaf_target' },
    );
    expect(outcome2.ok).toBe(false);
    if (!outcome2.ok) {
      expect(outcome2.reason).toBe('commit_uncertain');
      expect(outcome2.reconcile).toEqual({
        kind: 'revoke',
        rotationId: 'rot_rev_lost',
        oldWrapMeta: OLD_WRAP_META,
        stagedNewWrapMeta: NEW_WRAP_META,
      });
    }
    // Must NOT issue a stray extra /cancel after uncertain reconciliation.
    expect(uncertain.api.cancelVaultPasskeyChange).toHaveBeenCalledTimes(1);
  });

  it('runTwoPasskeysSingleWindowFlow runs 4-click add in ONE window (cold reload for Step 3) and closes popup if /stage fails', async () => {
    const closeWin1 = vi.fn();
    const closeWin2 = vi.fn();
    const order: string[] = [];
    const api: PasskeyChangeApi = {
      beginVaultPasskeyChange: vi.fn().mockResolvedValue({
        ok: true,
        rotation_id: 'rot_sw_1',
        mode: 'add',
        existing_provider_id: null,
        context: { ...AUTHZ_CONTEXT, rotationId: 'rot_sw_1', mode: 'add', protectedCount: 0 },
        wrap_meta: OLD_WRAP_META,
      }),
      authorizeVaultPasskeyChange: vi.fn().mockResolvedValue({
        ok: true,
        rotation_id: 'rot_sw_1',
        server_nonce: 'srv_sw_1',
        vault_user_handle: 'h_sw_1',
        authz_registration_options: { challenge_id: 'reg_sw_1', webauthn: {} },
      }),
      stageVaultPasskeyChange: vi.fn().mockResolvedValue({
        ok: true,
        rotation_id: 'rot_sw_1',
        verify_context: { ...VERIFY_CONTEXT, rotationId: 'rot_sw_1', mode: 'add', protectedCount: 0 },
        staged_new_wrap_meta: NEW_WRAP_META,
        sample_record: null,
      }),
      commitVaultPasskeyChange: vi.fn().mockResolvedValue({
        ok: true,
        changed: true,
        wrap_meta: NEW_WRAP_META,
        passkey: PASSKEY_AFTER,
      }),
      cancelVaultPasskeyChange: vi.fn().mockResolvedValue({ ok: true, cancelled: true }),
      getVaultVmk: vi.fn(),
      getVaultSettings: vi.fn(),
    };
    const sandbox1: PasskeyChangeSandbox = {
      authorizePasskeyRotate: vi.fn().mockImplementation(async () => {
        order.push('tap1');
        return { rotationId: 'rot_sw_1', challengeId: AUTHZ_CONTEXT.challengeId, assertion: ASSERTION };
      }),
      createReplacementPasskey: vi.fn().mockImplementation(async () => {
        order.push('tap2');
        return {
          rotationId: 'rot_sw_1',
          newWrapMeta: NEW_WRAP_META,
          registration: REGISTRATION,
          tag1: TAG1,
          providerId: '1password',
        };
      }),
      verifyReplacementPasskey: vi.fn(),
      cancelPasskeyRotate: vi.fn().mockResolvedValue(undefined),
    };
    const sandbox2: PasskeyChangeSandbox = {
      authorizePasskeyRotate: vi.fn(),
      createReplacementPasskey: vi.fn(),
      verifyReplacementPasskey: vi.fn().mockImplementation(async () => {
        order.push('tap3');
        return { rotationId: 'rot_sw_1', challengeId: VERIFY_CONTEXT.challengeId, assertion: ASSERTION, tag2: TAG2 };
      }),
      cancelPasskeyRotate: vi.fn().mockResolvedValue(undefined),
    };
    let sandboxCount = 0;
    const resetSandbox = vi.fn(() => {
      order.push('resetSandbox');
    });

    const outcome = await runTwoPasskeysSingleWindowFlow(
      {
        api,
        getSandbox: async () => (sandboxCount++ === 0 ? sandbox1 : sandbox2),
        resetSandbox,
        openAuthWindow: () => ({
          id: 'win_step12',
          close: closeWin1,
          detachForColdReload: () => {
            order.push('detach');
            return () => {
              order.push('reload');
              return { id: 'win_step3', close: closeWin2 };
            };
          },
        }),
      },
      { mode: 'add', uiContext: { firstKey: { createdAt: '2026-12-27T06:00:00.000Z' } } },
    );

    expect(outcome).toEqual({
      ok: true,
      action: 'added',
      wrapMeta: NEW_WRAP_META,
      passkey: PASSKEY_AFTER,
    });
    expect(order).toEqual(['tap1', 'tap2', 'detach', 'resetSandbox', 'reload', 'tap3']);
    expect(sandbox2.verifyReplacementPasskey).toHaveBeenCalledWith(
      expect.objectContaining({ uiContext: { newProviderId: '1password' } }),
      'win_step3',
    );
    expect(closeWin2).toHaveBeenCalled();

    // Guard (23067): if /stage fails, the open popup MUST be closed so it never strands open!
    closeWin1.mockClear();
    vi.mocked(api.stageVaultPasskeyChange).mockResolvedValueOnce({ ok: false, code: 'root_mismatch' });
    sandboxCount = 0;
    const stageFailed = await runTwoPasskeysSingleWindowFlow(
      {
        api,
        getSandbox: async () => sandbox1,
        resetSandbox,
        openAuthWindow: () => ({
          id: 'win_stage_fail',
          close: closeWin1,
          detachForColdReload: () => () => ({ id: 'win_never', close: closeWin2 }),
        }),
      },
      { mode: 'add' },
    );
    expect(stageFailed.ok).toBe(false);
    expect(closeWin1).toHaveBeenCalled();
  });

  it('runTwoPasskeysSingleWindowFlow handles sandbox-chosen halfway revoke ({ action: revoke }) cleanly', async () => {
    const revokePayload = {
      rotation_id: 'rot_sw_rev',
      new_wrap_meta: NEW_WRAP_META,
      rewrapped_records: REWRAPPED,
      rewrapped_digest: REWRAPPED_DIGEST,
      rollback_clear_commitment: COMMITMENT,
      rollback_root_meta: ROLLBACK_ROOT_META,
    };
    const revokeVaultPasskeyChange = vi.fn().mockResolvedValue({
      ok: true,
      changed: true,
      wrap_meta: NEW_WRAP_META,
      passkey: PASSKEY_AFTER,
    });
    const api: PasskeyChangeApi = {
      beginVaultPasskeyChange: vi.fn().mockResolvedValue({
        ok: true,
        rotation_id: 'rot_sw_rev',
        mode: 'replace',
        target_factor_id: 'vaf_old',
        authorizing_factor_id: 'vaf_other',
        surviving_provider_id: '1password',
        context: { ...AUTHZ_CONTEXT, rotationId: 'rot_sw_rev', mode: 'replace' },
        wrap_meta: OLD_WRAP_META,
      }),
      authorizeVaultPasskeyChange: vi.fn().mockResolvedValue({
        ok: true,
        rotation_id: 'rot_sw_rev',
        server_nonce: 'srv_rev',
        vault_user_handle: 'h_rev',
        authz_registration_options: { challenge_id: 'reg_rev', webauthn: {} },
        records: [{ ...REWRAPPED[0], record_meta: null }],
      }),
      stageVaultPasskeyChange: vi.fn(),
      commitVaultPasskeyChange: vi.fn(),
      revokeVaultPasskeyChange,
      cancelVaultPasskeyChange: vi.fn(),
      getVaultVmk: vi.fn(),
      getVaultSettings: vi.fn(),
    };
    const sandbox: PasskeyChangeSandbox = {
      authorizePasskeyRotate: vi.fn().mockResolvedValue({
        rotationId: 'rot_sw_rev',
        challengeId: AUTHZ_CONTEXT.challengeId,
        assertion: ASSERTION,
      }),
      createReplacementPasskey: vi.fn().mockResolvedValue({ kind: 'revoke-chosen', rotationId: 'rot_sw_rev' }),
      verifyReplacementPasskey: vi.fn(),
      revokePasskeyRotate: vi.fn().mockResolvedValue(revokePayload),
      cancelPasskeyRotate: vi.fn().mockResolvedValue(undefined),
    };
    const resetSandbox = vi.fn();

    const outcome = await runTwoPasskeysSingleWindowFlow(
      {
        api,
        getSandbox: async () => sandbox,
        resetSandbox,
        openAuthWindow: () => ({ id: 'win_rev', close: vi.fn() }),
      },
      { mode: 'replace', targetFactorId: 'vaf_old' },
    );

    expect(outcome).toEqual({
      ok: true,
      action: 'revoked',
      wrapMeta: NEW_WRAP_META,
      passkey: PASSKEY_AFTER,
    });
    expect(sandbox.revokePasskeyRotate).toHaveBeenCalledWith({
      rotationId: 'rot_sw_rev',
      records: [{ ...REWRAPPED[0], record_meta: null }],
      vaultUserHandle: 'h_rev',
    });
    expect(revokeVaultPasskeyChange).toHaveBeenCalledWith(revokePayload);
    expect(resetSandbox).toHaveBeenCalledTimes(1);
  });

  it('runTwoPasskeysSingleWindowFlow forwards authorize sample_record to revokePasskeyRotate for non-empty vaults', async () => {
    const revokeSampleRecord = { record_key: 'rec_1', ...SAMPLE_RECORD };
    const revokePayload = {
      rotation_id: 'rot_sw_rev_sample',
      new_wrap_meta: NEW_WRAP_META,
      rewrapped_records: REWRAPPED,
      rewrapped_digest: REWRAPPED_DIGEST,
      rollback_clear_commitment: COMMITMENT,
      rollback_root_meta: ROLLBACK_ROOT_META,
    };
    const api: PasskeyChangeApi = {
      beginVaultPasskeyChange: vi.fn().mockResolvedValue({
        ok: true,
        rotation_id: 'rot_sw_rev_sample',
        mode: 'replace',
        target_factor_id: 'vaf_old',
        authorizing_factor_id: 'vaf_other',
        surviving_provider_id: '1password',
        context: { ...AUTHZ_CONTEXT, rotationId: 'rot_sw_rev_sample', mode: 'replace' },
        wrap_meta: OLD_WRAP_META,
      }),
      authorizeVaultPasskeyChange: vi.fn().mockResolvedValue({
        ok: true,
        rotation_id: 'rot_sw_rev_sample',
        server_nonce: 'srv_rev',
        vault_user_handle: 'h_rev',
        authz_registration_options: { challenge_id: 'reg_rev', webauthn: {} },
        records: [{ ...REWRAPPED[0], record_meta: null }],
        sample_record: revokeSampleRecord,
      }),
      stageVaultPasskeyChange: vi.fn(),
      commitVaultPasskeyChange: vi.fn(),
      revokeVaultPasskeyChange: vi.fn().mockResolvedValue({
        ok: true,
        changed: true,
        wrap_meta: NEW_WRAP_META,
        passkey: PASSKEY_AFTER,
      }),
      cancelVaultPasskeyChange: vi.fn(),
      getVaultVmk: vi.fn(),
      getVaultSettings: vi.fn(),
    };
    const sandbox: PasskeyChangeSandbox = {
      authorizePasskeyRotate: vi.fn().mockResolvedValue({
        rotationId: 'rot_sw_rev_sample',
        challengeId: AUTHZ_CONTEXT.challengeId,
        assertion: ASSERTION,
      }),
      createReplacementPasskey: vi.fn().mockResolvedValue({ kind: 'revoke-chosen', rotationId: 'rot_sw_rev_sample' }),
      verifyReplacementPasskey: vi.fn(),
      revokePasskeyRotate: vi.fn().mockResolvedValue(revokePayload),
      cancelPasskeyRotate: vi.fn().mockResolvedValue(undefined),
    };

    const outcome = await runTwoPasskeysSingleWindowFlow(
      {
        api,
        getSandbox: async () => sandbox,
        resetSandbox: vi.fn(),
        openAuthWindow: () => ({ id: 'win_rev_sample', close: vi.fn() }),
      },
      { mode: 'replace', targetFactorId: 'vaf_old' },
    );

    expect(outcome).toEqual({
      ok: true,
      action: 'revoked',
      wrapMeta: NEW_WRAP_META,
      passkey: PASSKEY_AFTER,
    });
    expect(sandbox.revokePasskeyRotate).toHaveBeenCalledWith({
      rotationId: 'rot_sw_rev_sample',
      records: [{ ...REWRAPPED[0], record_meta: null }],
      sampleRecord: revokeSampleRecord,
      vaultUserHandle: 'h_rev',
    });
  });

  it('runTwoPasskeysSingleWindowFlow forwards sampleRecord: null for 0-item vaults and omits it when absent', async () => {
    const revokePayload = {
      rotation_id: 'rot_sw_rev_empty',
      new_wrap_meta: NEW_WRAP_META,
      rewrapped_records: [],
      rewrapped_digest: REWRAPPED_DIGEST,
      rollback_clear_commitment: COMMITMENT,
      rollback_root_meta: ROLLBACK_ROOT_META,
    };

    for (const sampleRecordField of [null, undefined] as const) {
      const api: PasskeyChangeApi = {
        beginVaultPasskeyChange: vi.fn().mockResolvedValue({
          ok: true,
          rotation_id: 'rot_sw_rev_empty',
          mode: 'replace',
          target_factor_id: 'vaf_old',
          authorizing_factor_id: 'vaf_other',
          surviving_provider_id: '1password',
          context: { ...AUTHZ_CONTEXT, rotationId: 'rot_sw_rev_empty', mode: 'replace', protectedCount: 0 },
          wrap_meta: OLD_WRAP_META,
        }),
        authorizeVaultPasskeyChange: vi.fn().mockResolvedValue({
          ok: true,
          rotation_id: 'rot_sw_rev_empty',
          server_nonce: 'srv_rev',
          vault_user_handle: 'h_rev',
          authz_registration_options: { challenge_id: 'reg_rev', webauthn: {} },
          records: [],
          ...(sampleRecordField !== undefined ? { sample_record: sampleRecordField } : {}),
        }),
        stageVaultPasskeyChange: vi.fn(),
        commitVaultPasskeyChange: vi.fn(),
        revokeVaultPasskeyChange: vi.fn().mockResolvedValue({
          ok: true,
          changed: true,
          wrap_meta: NEW_WRAP_META,
          passkey: PASSKEY_AFTER,
        }),
        cancelVaultPasskeyChange: vi.fn(),
        getVaultVmk: vi.fn(),
        getVaultSettings: vi.fn(),
      };
      const revokePasskeyRotate = vi.fn().mockResolvedValue(revokePayload);
      const sandbox: PasskeyChangeSandbox = {
        authorizePasskeyRotate: vi.fn().mockResolvedValue({
          rotationId: 'rot_sw_rev_empty',
          challengeId: AUTHZ_CONTEXT.challengeId,
          assertion: ASSERTION,
        }),
        createReplacementPasskey: vi.fn().mockResolvedValue({ kind: 'revoke-chosen', rotationId: 'rot_sw_rev_empty' }),
        verifyReplacementPasskey: vi.fn(),
        revokePasskeyRotate,
        cancelPasskeyRotate: vi.fn().mockResolvedValue(undefined),
      };

      const outcome = await runTwoPasskeysSingleWindowFlow(
        {
          api,
          getSandbox: async () => sandbox,
          resetSandbox: vi.fn(),
          openAuthWindow: () => ({ id: 'win_rev_empty', close: vi.fn() }),
        },
        { mode: 'replace', targetFactorId: 'vaf_old' },
      );

      expect(outcome).toEqual({
        ok: true,
        action: 'revoked',
        wrapMeta: NEW_WRAP_META,
        passkey: PASSKEY_AFTER,
      });
      const sentPayload = revokePasskeyRotate.mock.calls[0]?.[0];
      if (sampleRecordField === null) {
        expect(sentPayload).toEqual({
          rotationId: 'rot_sw_rev_empty',
          records: [],
          sampleRecord: null,
          vaultUserHandle: 'h_rev',
        });
      } else {
        expect(sentPayload).toEqual({
          rotationId: 'rot_sw_rev_empty',
          records: [],
          vaultUserHandle: 'h_rev',
        });
        expect(sentPayload).not.toHaveProperty('sampleRecord');
      }
    }
  });

  it('reports stage after-create when Step 2 expires with madePasskey=true and before-create when false', async () => {
    for (const madePasskey of [true, false] as const) {
      const resolvePasskeyRotateExpired = vi.fn().mockResolvedValue(undefined);
      const api: PasskeyChangeApi = {
        beginVaultPasskeyChange: vi.fn().mockResolvedValue({
          ok: true,
          rotation_id: 'rot_exp',
          mode: 'add',
          context: AUTHZ_CONTEXT,
          wrap_meta: OLD_WRAP_META,
        }),
        authorizeVaultPasskeyChange: vi.fn().mockResolvedValue({
          ok: true,
          rotation_id: 'rot_exp',
          server_nonce: 'nonce_exp',
          vault_user_handle: 'h_exp',
          authz_registration_options: { challenge: 'reg' },
          records: [],
        }),
        stageVaultPasskeyChange: vi.fn(),
        commitVaultPasskeyChange: vi.fn(),
        cancelVaultPasskeyChange: vi.fn().mockResolvedValue({ ok: true }),
        getVaultVmk: vi.fn(),
        getVaultSettings: vi.fn(),
      };
      const sandbox: PasskeyChangeSandbox = {
        authorizePasskeyRotate: vi.fn().mockResolvedValue({
          rotationId: 'rot_exp',
          challengeId: AUTHZ_CONTEXT.challengeId,
          assertion: ASSERTION,
        }),
        createReplacementPasskey: vi.fn().mockRejectedValue(
          Object.assign(new Error('expired'), { code: 'passkey_rotate_expired', madePasskey }),
        ),
        verifyReplacementPasskey: vi.fn(),
        resolvePasskeyRotateExpired,
        cancelPasskeyRotate: vi.fn().mockResolvedValue(undefined),
      };

      const close = vi.fn();
      const outcome = await runTwoPasskeysSingleWindowFlow(
        {
          api,
          getSandbox: async () => sandbox,
          openAuthWindow: () => ({ id: 'win_exp', close }),
        },
        { mode: 'add' },
      );

      expect(outcome).toMatchObject({
        ok: false,
        stage: madePasskey ? 'after-create' : 'before-create',
        code: 'passkey_rotate_expired',
      });
      expect(resolvePasskeyRotateExpired).toHaveBeenCalledWith({
        outcome: madePasskey ? 'unchanged-made' : 'unchanged',
        flow: 'add',
      });
      expect(close).not.toHaveBeenCalled();
    }
  });

  it('forwards existing_aaguid / surviving_aaguid and confirmUnverifiedStore strictly on 2-key modes, omits them on legacy 1-key replace, and maps passkey_unknown_store_unconfirmed without leaking raw English', async () => {
    const EXISTING_AAGUID = 'fbfc3007-154e-4ecc-8c0b-6e020557d7bd';
    const SURVIVING_AAGUID = 'd548826e-79b4-db40-a3d8-11116f7e8349';

    // 1. Explicit mode: "add" -> uppercase/whitespace existing_aaguid normalizes to lowercase canonical UUID;
    //    confirmUnverifiedStore: true -> confirm_unverified_store: true
    const addApi: PasskeyChangeApi = {
      beginVaultPasskeyChange: vi.fn().mockResolvedValue({
        ok: true,
        rotation_id: 'rot_l23_add',
        mode: 'add',
        existing_provider_id: 'apple_passwords',
        existing_aaguid: `  ${EXISTING_AAGUID.toUpperCase()} `,
        context: { ...AUTHZ_CONTEXT, rotationId: 'rot_l23_add', mode: 'add', protectedCount: 0 },
        wrap_meta: OLD_WRAP_META,
      }),
      authorizeVaultPasskeyChange: vi.fn().mockResolvedValue({
        ok: true,
        rotation_id: 'rot_l23_add',
        server_nonce: 'srv_l23_add',
        vault_user_handle: 'h_l23_add',
        authz_registration_options: { challenge_id: 'reg_l23_add', webauthn: {} },
      }),
      stageVaultPasskeyChange: vi.fn().mockResolvedValue({
        ok: true,
        rotation_id: 'rot_l23_add',
        verify_context: { ...VERIFY_CONTEXT, rotationId: 'rot_l23_add', mode: 'add', protectedCount: 0 },
        staged_new_wrap_meta: NEW_WRAP_META,
        sample_record: null,
      }),
      commitVaultPasskeyChange: vi.fn(),
      cancelVaultPasskeyChange: vi.fn().mockResolvedValue({ ok: true }),
      getVaultVmk: vi.fn(),
      getVaultSettings: vi.fn(),
    };
    const addSandbox: PasskeyChangeSandbox = {
      authorizePasskeyRotate: vi.fn().mockResolvedValue({
        rotationId: 'rot_l23_add',
        challengeId: AUTHZ_CONTEXT.challengeId,
        assertion: ASSERTION,
      }),
      createReplacementPasskey: vi.fn().mockResolvedValue({
        rotationId: 'rot_l23_add',
        newWrapMeta: NEW_WRAP_META,
        registration: REGISTRATION,
        tag1: TAG1,
        confirmUnverifiedStore: true,
        providerId: 'unknown',
        independence: 'unverified',
      }),
      verifyReplacementPasskey: vi.fn(),
      cancelPasskeyRotate: vi.fn().mockResolvedValue(undefined),
    };
    const addOutcome = await runPasskeyChangeStep1(
      {
        api: addApi,
        getSandbox: async () => addSandbox,
        resetSandbox: vi.fn(),
        openAuthWindow: () => ({ id: 'win_l23_add', close: vi.fn() }),
      },
      { mode: 'add' },
    );
    expect(addOutcome.ok).toBe(true);
    expect(addSandbox.authorizePasskeyRotate).toHaveBeenCalledWith(
      expect.objectContaining({ existingProviderId: 'apple_passwords', existingAaguid: EXISTING_AAGUID }),
      'win_l23_add',
    );
    expect(addSandbox.createReplacementPasskey).toHaveBeenCalledWith(
      expect.objectContaining({ existingProviderId: 'apple_passwords', existingAaguid: EXISTING_AAGUID }),
    );
    expect(addSandbox.createReplacementPasskey).toHaveBeenCalledWith(
      expect.not.objectContaining({ confirmUnverifiedStore: expect.anything(), confirm_unverified_store: expect.anything() }),
    );
    expect(addApi.stageVaultPasskeyChange).toHaveBeenCalledWith({
      rotation_id: 'rot_l23_add',
      new_wrap_meta: NEW_WRAP_META,
      registration: REGISTRATION,
      tag1: TAG1,
      confirm_unverified_store: true,
    });

    // 2. Explicit 2-key single-window mode: "replace" -> surviving_aaguid -> existingAaguid, confirmUnverifiedStore: true -> confirm_unverified_store: true
    const replaceApi: PasskeyChangeApi = {
      beginVaultPasskeyChange: vi.fn().mockResolvedValue({
        ok: true,
        rotation_id: 'rot_l23_rep',
        mode: 'replace',
        target_factor_id: 'vaf_old',
        authorizing_factor_id: 'vaf_keep',
        surviving_provider_id: '1password',
        surviving_aaguid: SURVIVING_AAGUID,
        context: { ...AUTHZ_CONTEXT, rotationId: 'rot_l23_rep', mode: 'replace' },
        wrap_meta: OLD_WRAP_META,
      }),
      authorizeVaultPasskeyChange: vi.fn().mockResolvedValue({
        ok: true,
        rotation_id: 'rot_l23_rep',
        server_nonce: 'srv_l23_rep',
        vault_user_handle: 'h_l23_rep',
        authz_registration_options: { challenge_id: 'reg_l23_rep', webauthn: {} },
      }),
      stageVaultPasskeyChange: vi.fn().mockResolvedValue({
        ok: true,
        rotation_id: 'rot_l23_rep',
        verify_context: { ...VERIFY_CONTEXT, rotationId: 'rot_l23_rep', mode: 'replace' },
        staged_new_wrap_meta: NEW_WRAP_META,
        sample_record: SAMPLE_RECORD,
      }),
      commitVaultPasskeyChange: vi.fn().mockResolvedValue({
        ok: true,
        changed: true,
        wrap_meta: NEW_WRAP_META,
        passkey: PASSKEY_AFTER,
      }),
      cancelVaultPasskeyChange: vi.fn().mockResolvedValue({ ok: true }),
      getVaultVmk: vi.fn(),
      getVaultSettings: vi.fn(),
    };
    const replaceSandbox1: PasskeyChangeSandbox = {
      authorizePasskeyRotate: vi.fn().mockResolvedValue({
        rotationId: 'rot_l23_rep',
        challengeId: AUTHZ_CONTEXT.challengeId,
        assertion: ASSERTION,
      }),
      createReplacementPasskey: vi.fn().mockResolvedValue({
        rotationId: 'rot_l23_rep',
        newWrapMeta: NEW_WRAP_META,
        registration: REGISTRATION,
        tag1: TAG1,
        confirmUnverifiedStore: true,
        providerId: 'unknown',
      }),
      verifyReplacementPasskey: vi.fn(),
      cancelPasskeyRotate: vi.fn().mockResolvedValue(undefined),
    };
    const replaceSandbox2: PasskeyChangeSandbox = {
      authorizePasskeyRotate: vi.fn(),
      createReplacementPasskey: vi.fn(),
      verifyReplacementPasskey: vi.fn().mockResolvedValue({
        rotationId: 'rot_l23_rep',
        challengeId: VERIFY_CONTEXT.challengeId,
        assertion: ASSERTION,
        tag2: TAG2,
      }),
      cancelPasskeyRotate: vi.fn().mockResolvedValue(undefined),
    };
    let sCount = 0;
    const replaceOutcome = await runTwoPasskeysSingleWindowFlow(
      {
        api: replaceApi,
        getSandbox: async () => (sCount++ === 0 ? replaceSandbox1 : replaceSandbox2),
        resetSandbox: vi.fn(),
        openAuthWindow: () => ({
          id: 'win_l23_rep_1',
          close: vi.fn(),
          detachForColdReload: () => () => ({ id: 'win_l23_rep_2', close: vi.fn() }),
        }),
      },
      { mode: 'replace', targetFactorId: 'vaf_old' },
    );
    expect(replaceOutcome).toEqual({
      ok: true,
      action: 'replaced',
      wrapMeta: NEW_WRAP_META,
      passkey: PASSKEY_AFTER,
    });
    expect(replaceSandbox1.authorizePasskeyRotate).toHaveBeenCalledWith(
      expect.objectContaining({ existingProviderId: '1password', existingAaguid: SURVIVING_AAGUID }),
      'win_l23_rep_1',
    );
    expect(replaceSandbox1.createReplacementPasskey).toHaveBeenCalledWith(
      expect.objectContaining({ existingProviderId: '1password', existingAaguid: SURVIVING_AAGUID }),
    );
    expect(replaceApi.stageVaultPasskeyChange).toHaveBeenCalledWith({
      rotation_id: 'rot_l23_rep',
      new_wrap_meta: NEW_WRAP_META,
      registration: REGISTRATION,
      tag1: TAG1,
      confirm_unverified_store: true,
    });

    // 3. Legacy 1-key replace (no mode / switch OFF) MUST send ZERO existingAaguid / confirm_unverified_store fields!
    const legacyApi = makeApi();
    const legacySandbox = makeSandbox();
    vi.mocked(legacyApi.beginVaultPasskeyChange).mockResolvedValue({
      ok: true,
      rotation_id: AUTHZ_CONTEXT.rotationId,
      existing_aaguid: EXISTING_AAGUID,
      surviving_aaguid: SURVIVING_AAGUID,
      context: AUTHZ_CONTEXT,
      wrap_meta: OLD_WRAP_META,
    });
    vi.mocked(legacySandbox.authorizePasskeyRotate).mockResolvedValue({
      rotationId: AUTHZ_CONTEXT.rotationId,
      challengeId: AUTHZ_CONTEXT.challengeId,
      assertion: ASSERTION,
    });
    vi.mocked(legacyApi.authorizeVaultPasskeyChange).mockResolvedValue({
      ok: true,
      rotation_id: AUTHZ_CONTEXT.rotationId,
      server_nonce: VERIFY_CONTEXT.serverNonce,
      vault_user_handle: 'bmV3LWhhbmRsZQ==',
      authz_registration_options: AUTHZ_REG_OPTIONS,
    });
    vi.mocked(legacySandbox.createReplacementPasskey).mockResolvedValue({
      rotationId: AUTHZ_CONTEXT.rotationId,
      newWrapMeta: NEW_WRAP_META,
      registration: REGISTRATION,
      tag1: TAG1,
      confirmUnverifiedStore: false,
    });
    vi.mocked(legacyApi.stageVaultPasskeyChange).mockResolvedValue({
      ok: true,
      rotation_id: AUTHZ_CONTEXT.rotationId,
      verify_context: VERIFY_CONTEXT,
      staged_new_wrap_meta: NEW_WRAP_META,
      sample_record: SAMPLE_RECORD,
    });
    const legacyOutcome = await runPasskeyChangeStep1({
      api: legacyApi,
      getSandbox: async () => legacySandbox,
      resetSandbox: vi.fn(),
      openAuthWindow: () => ({ id: 'win_legacy_1k', close: vi.fn() }),
    });
    expect(legacyOutcome.ok).toBe(true);
    const authzCall = vi.mocked(legacySandbox.authorizePasskeyRotate).mock.calls[0]?.[0];
    expect(authzCall).toEqual({ context: AUTHZ_CONTEXT, wrapMeta: OLD_WRAP_META });
    expect(authzCall).not.toHaveProperty('existingAaguid');
    expect(authzCall).not.toHaveProperty('existingProviderId');
    const createCall = vi.mocked(legacySandbox.createReplacementPasskey).mock.calls[0]?.[0];
    expect(createCall).not.toHaveProperty('existingAaguid');
    expect(createCall).not.toHaveProperty('existingProviderId');
    const stageCall = vi.mocked(legacyApi.stageVaultPasskeyChange).mock.calls[0]?.[0];
    expect(stageCall).toEqual({
      rotation_id: AUTHZ_CONTEXT.rotationId,
      new_wrap_meta: NEW_WRAP_META,
      registration: REGISTRATION,
      tag1: TAG1,
    });
    expect(stageCall).not.toHaveProperty('confirm_unverified_store');

    // 4. passkey_unknown_store_unconfirmed maps to unknown_store_unconfirmed and never leaks raw English copy
    vi.mocked(addApi.stageVaultPasskeyChange).mockResolvedValueOnce({
      ok: false,
      code: 'passkey_unknown_store_unconfirmed',
      message: 'Raw English server message that must not leak',
    });
    const serverUnconfirmed = await runPasskeyChangeStep1(
      {
        api: addApi,
        getSandbox: async () => addSandbox,
        resetSandbox: vi.fn(),
        openAuthWindow: () => ({ id: 'win_unconfirmed', close: vi.fn() }),
      },
      { mode: 'add' },
    );
    expect(serverUnconfirmed).toMatchObject({
      ok: false,
      stage: 'after-create',
      reason: 'unknown_store_unconfirmed',
      code: 'passkey_unknown_store_unconfirmed',
    });
    const tMock = ((key: string) => (key === 'vaults.settings.passkey.changeDialog.errors.failed' ? '本地化失败提示' : key)) as unknown as Parameters<
      typeof passkeyChangeFailureMessage
    >[0];
    if (!serverUnconfirmed.ok) {
      expect(passkeyChangeFailureMessage(tMock, serverUnconfirmed)).toBe('本地化失败提示');
    }

    vi.mocked(addSandbox.createReplacementPasskey).mockRejectedValueOnce(
      Object.assign(new Error('Raw sandbox English'), { code: 'passkey_unknown_store_unconfirmed' }),
    );
    const sandboxUnconfirmed = await runPasskeyChangeStep1(
      {
        api: addApi,
        getSandbox: async () => addSandbox,
        resetSandbox: vi.fn(),
        openAuthWindow: () => ({ id: 'win_unconfirmed_sbx', close: vi.fn() }),
      },
      { mode: 'add' },
    );
    expect(sandboxUnconfirmed).toMatchObject({
      ok: false,
      stage: 'before-create',
      reason: 'unknown_store_unconfirmed',
      code: 'passkey_unknown_store_unconfirmed',
    });

    // 5. Null, empty, or malformed existing_aaguid / surviving_aaguid MUST be omitted (never coalesced to null).
    for (const badAaguid of [undefined, null, '', '   ', 'not-a-uuid', 'zzzzzzzz-154e-4ecc-8c0b-6e020557d7bd']) {
      vi.mocked(addApi.beginVaultPasskeyChange).mockResolvedValueOnce({
        ok: true,
        rotation_id: 'rot_bad_aaguid',
        mode: 'add',
        existing_provider_id: 'apple_passwords',
        ...(badAaguid !== undefined ? { existing_aaguid: badAaguid } : {}),
        context: { ...AUTHZ_CONTEXT, rotationId: 'rot_bad_aaguid', mode: 'add', protectedCount: 0 },
        wrap_meta: OLD_WRAP_META,
      });
      vi.mocked(addSandbox.authorizePasskeyRotate).mockClear();
      vi.mocked(addSandbox.createReplacementPasskey).mockClear();
      vi.mocked(addSandbox.authorizePasskeyRotate).mockResolvedValueOnce({
        rotationId: 'rot_bad_aaguid',
        challengeId: AUTHZ_CONTEXT.challengeId,
        assertion: ASSERTION,
      });
      vi.mocked(addSandbox.createReplacementPasskey).mockResolvedValueOnce({
        rotationId: 'rot_bad_aaguid',
        newWrapMeta: NEW_WRAP_META,
        registration: REGISTRATION,
        tag1: TAG1,
      });
      const res = await runPasskeyChangeStep1(
        {
          api: addApi,
          getSandbox: async () => addSandbox,
          resetSandbox: vi.fn(),
          openAuthWindow: () => ({ id: 'win_bad_aaguid', close: vi.fn() }),
        },
        { mode: 'add' },
      );
      expect(res.ok).toBe(true);
      expect(vi.mocked(addSandbox.authorizePasskeyRotate).mock.calls[0]?.[0]).not.toHaveProperty('existingAaguid');
      expect(vi.mocked(addSandbox.createReplacementPasskey).mock.calls[0]?.[0]).not.toHaveProperty('existingAaguid');
    }
  });

  describe('macOS Desktop close-and-reopen + focus-loss recovery', () => {
    afterEach(() => {
      vi.useRealTimers();
      vi.restoreAllMocks();
      Reflect.deleteProperty(window, '__AVIBE_DESKTOP_SHELL__');
      Reflect.deleteProperty(window, '__AVIBE_DESKTOP_VAULT_PASSKEY__');
    });

    function enableDesktopPasskeyApp() {
      (window as unknown as { __AVIBE_DESKTOP_SHELL__?: boolean }).__AVIBE_DESKTOP_SHELL__ = true;
      (window as unknown as { __AVIBE_DESKTOP_VAULT_PASSKEY__?: boolean }).__AVIBE_DESKTOP_VAULT_PASSKEY__ = true;
    }

    function makeAddApi(): PasskeyChangeApi {
      return {
        beginVaultPasskeyChange: vi.fn().mockResolvedValue({
          ok: true,
          rotation_id: 'rot_desk_1',
          mode: 'add',
          existing_provider_id: 'apple_passwords',
          context: { ...AUTHZ_CONTEXT, rotationId: 'rot_desk_1', mode: 'add', protectedCount: 2 },
          wrap_meta: OLD_WRAP_META,
        }),
        authorizeVaultPasskeyChange: vi.fn().mockResolvedValue({
          ok: true,
          rotation_id: 'rot_desk_1',
          server_nonce: 'srv_desk',
          vault_user_handle: 'h_desk',
          authz_registration_options: { challenge_id: 'reg_desk', webauthn: {} },
        }),
        stageVaultPasskeyChange: vi.fn().mockResolvedValue({
          ok: true,
          rotation_id: 'rot_desk_1',
          verify_context: { ...VERIFY_CONTEXT, rotationId: 'rot_desk_1', mode: 'add' },
          staged_new_wrap_meta: NEW_WRAP_META,
          sample_record: SAMPLE_RECORD,
        }),
        commitVaultPasskeyChange: vi.fn().mockResolvedValue({
          ok: true,
          changed: true,
          wrap_meta: NEW_WRAP_META,
          passkey: PASSKEY_AFTER,
        }),
        cancelVaultPasskeyChange: vi.fn().mockResolvedValue({ ok: true }),
        getVaultVmk: vi.fn(),
        getVaultSettings: vi.fn(),
      };
    }

    function makeSandboxes(
      onTap3?: () => Promise<{ rotationId: string; challengeId: string; assertion: typeof ASSERTION; tag2: string }>,
    ) {
      const sandbox1: PasskeyChangeSandbox = {
        authorizePasskeyRotate: vi.fn().mockResolvedValue({
          rotationId: 'rot_desk_1',
          challengeId: AUTHZ_CONTEXT.challengeId,
          assertion: ASSERTION,
        }),
        createReplacementPasskey: vi.fn().mockResolvedValue({
          rotationId: 'rot_desk_1',
          newWrapMeta: NEW_WRAP_META,
          registration: REGISTRATION,
          tag1: TAG1,
          providerId: '1password',
        }),
        verifyReplacementPasskey: vi.fn(),
        cancelPasskeyRotate: vi.fn().mockResolvedValue(undefined),
      };
      const sandbox2: PasskeyChangeSandbox = {
        authorizePasskeyRotate: vi.fn(),
        createReplacementPasskey: vi.fn(),
        verifyReplacementPasskey: vi.fn().mockImplementation(
          onTap3 ?? (async () => ({
            rotationId: 'rot_desk_1',
            challengeId: VERIFY_CONTEXT.challengeId,
            assertion: ASSERTION,
            tag2: TAG2,
          })),
        ),
        cancelPasskeyRotate: vi.fn().mockResolvedValue(undefined),
      };
      return { sandbox1, sandbox2 };
    }

    it('closes Child #1, waits for windowClosed(), skips detachForColdReload(), opens Child #2, and completes Step 3 + /commit when canRunDesktopVaultPasskey() is true', async () => {
      vi.useFakeTimers({ toFake: ['setTimeout', 'setInterval', 'clearTimeout', 'clearInterval'] });
      enableDesktopPasskeyApp();
      vi.spyOn(document, 'hasFocus').mockReturnValue(true);

      const api = makeAddApi();
      const { sandbox1, sandbox2 } = makeSandboxes();
      const order: string[] = [];
      let child1Closed = false;
      const detachSpy = vi.fn(() => {
        order.push('detach');
        return () => ({ id: 'win_never', close: vi.fn() });
      });
      const closeWin1 = vi.fn(() => {
        order.push('closeWin1');
        if (!child1Closed) {
          setTimeout(() => {
            child1Closed = true;
            order.push('win1ReportedClosed');
          }, 25);
        }
      });
      const closeWin2 = vi.fn(() => order.push('closeWin2'));

      let openCount = 0;
      const openAuthWindow = vi.fn(() => {
        openCount += 1;
        if (openCount === 1) {
          order.push('openWin1');
          return {
            id: 'win_child_1',
            close: closeWin1,
            windowClosed: () => child1Closed,
            detachForColdReload: detachSpy,
          };
        }
        order.push('openWin2');
        expect(child1Closed).toBe(true);
        return {
          id: 'win_child_2',
          close: closeWin2,
          windowClosed: () => false,
        };
      });

      let sbxCount = 0;
      const resetSandbox = vi.fn(() => order.push('resetSandbox'));

      const pending = runTwoPasskeysSingleWindowFlow(
        {
          api,
          getSandbox: async () => (sbxCount++ === 0 ? sandbox1 : sandbox2),
          resetSandbox,
          openAuthWindow,
        },
        { mode: 'add' },
      );
      await vi.advanceTimersByTimeAsync(100);
      const outcome = await pending;

      expect(outcome).toEqual({
        ok: true,
        action: 'added',
        wrapMeta: NEW_WRAP_META,
        passkey: PASSKEY_AFTER,
      });
      expect(detachSpy).not.toHaveBeenCalled();
      expect(openAuthWindow).toHaveBeenCalledTimes(2);
      expect(sandbox2.verifyReplacementPasskey).toHaveBeenCalledWith(
        expect.objectContaining({ uiContext: { newProviderId: '1password' } }),
        'win_child_2',
      );
      expect(order).toEqual(['openWin1', 'closeWin1', 'resetSandbox', 'win1ReportedClosed', 'openWin2', 'closeWin2', 'closeWin1', 'closeWin2']);
    });

    it('keeps /stage alive and returns verify_window_needed when another app stays in front past the 1.5s focus deadline', async () => {
      vi.useFakeTimers({ toFake: ['setTimeout', 'setInterval', 'clearTimeout', 'clearInterval'] });
      enableDesktopPasskeyApp();
      vi.spyOn(document, 'hasFocus').mockReturnValue(false);

      const api = makeAddApi();
      const { sandbox1, sandbox2 } = makeSandboxes();
      let sbxCount = 0;
      let child1Closed = false;
      const openAuthWindow = vi.fn(() => ({
        id: 'win_child_1',
        close: () => { child1Closed = true; },
        windowClosed: () => child1Closed,
      }));

      const settled = vi.fn();
      const pending = runTwoPasskeysSingleWindowFlow(
        {
          api,
          getSandbox: async () => (sbxCount++ === 0 ? sandbox1 : sandbox2),
          resetSandbox: vi.fn(),
          openAuthWindow,
        },
        { mode: 'add' },
      );
      void pending.then(settled);

      // Before the shipped 1500ms focus wait expires, the flow is still waiting for Avibe to regain focus.
      await vi.advanceTimersByTimeAsync(1_400);
      expect(settled).not.toHaveBeenCalled();

      // Past 1500ms (e.g. another app stayed in front for 10s), returns verify_window_needed without cancelling /stage.
      await vi.advanceTimersByTimeAsync(200);
      const outcome = await pending;

      expect(outcome).toMatchObject({
        ok: false,
        stage: 'after-create',
        reason: 'verify_window_needed',
        staged: {
          rotationId: 'rot_desk_1',
          mode: 'add',
          stagedNewWrapMeta: NEW_WRAP_META,
          newProviderId: '1password',
        },
      });
      expect(openAuthWindow).toHaveBeenCalledTimes(1);
      expect(sandbox2.verifyReplacementPasskey).not.toHaveBeenCalled();
      expect(api.cancelVaultPasskeyChange).not.toHaveBeenCalled();
    });

    it('auto-opens Child #2 and completes Step 3 with 0 extra clicks when focus returns briefly after Child #1 closes', async () => {
      vi.useFakeTimers({ toFake: ['setTimeout', 'setInterval', 'clearTimeout', 'clearInterval'] });
      enableDesktopPasskeyApp();
      let focused = false;
      vi.spyOn(document, 'hasFocus').mockImplementation(() => focused);

      const api = makeAddApi();
      const { sandbox1, sandbox2 } = makeSandboxes();
      let sbxCount = 0;
      let child1Closed = false;
      let openCount = 0;
      const openAuthWindow = vi.fn(() => {
        openCount += 1;
        if (openCount === 1) {
          return {
            id: 'win_child_1',
            close: () => {
              child1Closed = true;
              setTimeout(() => {
                focused = true;
                window.dispatchEvent(new Event('focus'));
              }, 150);
            },
            windowClosed: () => child1Closed,
          };
        }
        return {
          id: 'win_child_2',
          close: vi.fn(),
          windowClosed: () => false,
        };
      });

      const pending = runTwoPasskeysSingleWindowFlow(
        {
          api,
          getSandbox: async () => (sbxCount++ === 0 ? sandbox1 : sandbox2),
          resetSandbox: vi.fn(),
          openAuthWindow,
        },
        { mode: 'add' },
      );
      await vi.advanceTimersByTimeAsync(200);
      const outcome = await pending;

      expect(outcome).toEqual({
        ok: true,
        action: 'added',
        wrapMeta: NEW_WRAP_META,
        passkey: PASSKEY_AFTER,
      });
      expect(openAuthWindow).toHaveBeenCalledTimes(2);
      expect(api.cancelVaultPasskeyChange).not.toHaveBeenCalled();
    });

    it('focus-race safety net: keeps /stage alive and returns verify_window_needed when Child #2 closes while Avibe is unfocused', async () => {
      vi.useFakeTimers({ toFake: ['setTimeout', 'setInterval', 'clearTimeout', 'clearInterval'] });
      enableDesktopPasskeyApp();
      let focused = true;
      vi.spyOn(document, 'hasFocus').mockImplementation(() => focused);

      const api = makeAddApi();
      let child2Closed = false;
      const { sandbox1, sandbox2 } = makeSandboxes(async () => {
        focused = false;
        child2Closed = true;
        throw Object.assign(new Error('closed by macOS on focus loss'), { code: 'authorization_window_closed' });
      });

      let sbxCount = 0;
      let openCount = 0;
      const openAuthWindow = vi.fn(() => {
        openCount += 1;
        if (openCount === 1) {
          return { id: 'win_child_1', close: vi.fn(), windowClosed: () => true };
        }
        return { id: 'win_child_2', close: vi.fn(), windowClosed: () => child2Closed };
      });

      const settled = vi.fn();
      const pending = runTwoPasskeysSingleWindowFlow(
        {
          api,
          getSandbox: async () => (sbxCount++ === 0 ? sandbox1 : sandbox2),
          resetSandbox: vi.fn(),
          openAuthWindow,
        },
        { mode: 'add' },
      );
      void pending.then(settled);

      // Waits the shipped 300ms recheck delay before deciding.
      await vi.advanceTimersByTimeAsync(250);
      expect(settled).not.toHaveBeenCalled();
      await vi.advanceTimersByTimeAsync(100);
      const outcome = await pending;

      expect(outcome).toMatchObject({
        ok: false,
        stage: 'after-create',
        reason: 'verify_window_needed',
        staged: { rotationId: 'rot_desk_1', mode: 'add', newProviderId: '1password' },
      });
      expect(api.cancelVaultPasskeyChange).not.toHaveBeenCalled();
    });

    it('cancels /stage cleanly and returns cancelled (after-create) when user closes Child #2 while Avibe IS focused', async () => {
      vi.useFakeTimers({ toFake: ['setTimeout', 'setInterval', 'clearTimeout', 'clearInterval'] });
      enableDesktopPasskeyApp();
      vi.spyOn(document, 'hasFocus').mockReturnValue(true);

      const api = makeAddApi();
      let child2Closed = false;
      const { sandbox1, sandbox2 } = makeSandboxes(async () => {
        child2Closed = true;
        throw Object.assign(new Error('user clicked red X'), { code: 'authorization_window_closed' });
      });

      let sbxCount = 0;
      let openCount = 0;
      const openAuthWindow = vi.fn(() => {
        openCount += 1;
        if (openCount === 1) {
          return { id: 'win_child_1', close: vi.fn(), windowClosed: () => true };
        }
        return { id: 'win_child_2', close: vi.fn(), windowClosed: () => child2Closed };
      });

      const pending = runTwoPasskeysSingleWindowFlow(
        {
          api,
          getSandbox: async () => (sbxCount++ === 0 ? sandbox1 : sandbox2),
          resetSandbox: vi.fn(),
          openAuthWindow,
        },
        { mode: 'add' },
      );
      await vi.advanceTimersByTimeAsync(350);
      const outcome = await pending;

      expect(outcome).toMatchObject({
        ok: false,
        stage: 'after-create',
        reason: 'cancelled',
        code: 'authorization_window_closed',
      });
      expect(api.cancelVaultPasskeyChange).toHaveBeenCalledExactlyOnceWith({ rotation_id: 'rot_desk_1' });
    });

    it('keeps detachForColdReload() single-window path when canRunDesktopVaultPasskey() is false (browser)', async () => {
      const api = makeAddApi();
      const { sandbox1, sandbox2 } = makeSandboxes();
      const detachSpy = vi.fn(() => () => ({ id: 'win_reloaded', close: vi.fn() }));
      const openAuthWindow = vi.fn(() => ({
        id: 'win_browser',
        close: vi.fn(),
        detachForColdReload: detachSpy,
      }));
      let sbxCount = 0;

      const outcome = await runTwoPasskeysSingleWindowFlow(
        {
          api,
          getSandbox: async () => (sbxCount++ === 0 ? sandbox1 : sandbox2),
          resetSandbox: vi.fn(),
          openAuthWindow,
        },
        { mode: 'add' },
      );

      expect(outcome).toEqual({
        ok: true,
        action: 'added',
        wrapMeta: NEW_WRAP_META,
        passkey: PASSKEY_AFTER,
      });
      expect(detachSpy).toHaveBeenCalledTimes(1);
      expect(openAuthWindow).toHaveBeenCalledTimes(1);
      expect(sandbox2.verifyReplacementPasskey).toHaveBeenCalledWith(
        expect.objectContaining({ uiContext: { newProviderId: '1password' } }),
        'win_reloaded',
      );
    });

    it('runPasskeyChangeStep2 forwards uiContext.newProviderId to verifyReplacementPasskey', async () => {
      const api = makeAddApi();
      const { sandbox2 } = makeSandboxes();
      const staged: StagedPasskeyChange = {
        rotationId: 'rot_desk_1',
        mode: 'add',
        verifyContext: { ...VERIFY_CONTEXT, rotationId: 'rot_desk_1', mode: 'add' },
        stagedNewWrapMeta: NEW_WRAP_META,
        sampleRecord: SAMPLE_RECORD,
        oldWrapMeta: OLD_WRAP_META,
        newProviderId: '1password',
      };

      const outcome = await runPasskeyChangeStep2(
        {
          api,
          getSandbox: async () => sandbox2,
          openAuthWindow: () => ({ id: 'win_step2_resume', close: vi.fn() }),
        },
        staged,
      );

      expect(outcome).toEqual({
        ok: true,
        changed: true,
        wrapMeta: NEW_WRAP_META,
        passkey: PASSKEY_AFTER,
      });
      expect(sandbox2.verifyReplacementPasskey).toHaveBeenCalledWith(
        {
          context: staged.verifyContext,
          stagedNewWrapMeta: NEW_WRAP_META,
          sampleRecord: SAMPLE_RECORD,
          uiContext: { newProviderId: '1password' },
        },
        'win_step2_resume',
      );
    });

    it('samples focus right when verifyWindow.windowClosed() turns true (not 3.25s later when endWhenWindowCloses rejects)', async () => {
      vi.useFakeTimers({ toFake: ['setTimeout', 'setInterval', 'clearTimeout', 'clearInterval'] });
      enableDesktopPasskeyApp();
      let focused = true;
      vi.spyOn(document, 'hasFocus').mockImplementation(() => focused);

      const api = makeAddApi();
      let child2Closed = false;
      const { sandbox1, sandbox2 } = makeSandboxes(
        () =>
          new Promise((_, reject) => {
            // t = 100ms: another app (e.g. 1Password) takes focus and macOS closes Child #2.
            setTimeout(() => {
              focused = false;
              child2Closed = true;
            }, 100);
            // t = 1500ms: 1Password dismisses and Avibe regains focus well before 3.25s.
            setTimeout(() => {
              focused = true;
            }, 1_500);
            // t = 3250ms: endWhenWindowCloses grace finally rejects the RPC.
            setTimeout(() => {
              reject(Object.assign(new Error('window closed'), { code: 'authorization_window_closed' }));
            }, 3_250);
          }),
      );

      let sbxCount = 0;
      let openCount = 0;
      const openAuthWindow = vi.fn(() => {
        openCount += 1;
        if (openCount === 1) {
          return { id: 'win_child_1', close: vi.fn(), windowClosed: () => true };
        }
        return { id: 'win_child_2', close: vi.fn(), windowClosed: () => child2Closed };
      });

      const pending = runTwoPasskeysSingleWindowFlow(
        {
          api,
          getSandbox: async () => (sbxCount++ === 0 ? sandbox1 : sandbox2),
          resetSandbox: vi.fn(),
          openAuthWindow,
        },
        { mode: 'add' },
      );

      await vi.advanceTimersByTimeAsync(3_400);
      const outcome = await pending;

      expect(outcome).toMatchObject({
        ok: false,
        stage: 'after-create',
        reason: 'verify_window_needed',
        staged: { rotationId: 'rot_desk_1', mode: 'add', newProviderId: '1password' },
      });
      expect(api.cancelVaultPasskeyChange).not.toHaveBeenCalled();
    });

    it('runPasskeyChangeStep2 applies the same focus-loss guard on a second focus loss', async () => {
      vi.useFakeTimers({ toFake: ['setTimeout', 'setInterval', 'clearTimeout', 'clearInterval'] });
      enableDesktopPasskeyApp();
      let focused = true;
      vi.spyOn(document, 'hasFocus').mockImplementation(() => focused);

      const api = makeAddApi();
      let winClosed = false;
      const { sandbox2 } = makeSandboxes(
        () =>
          new Promise((_, reject) => {
            setTimeout(() => {
              focused = false;
              winClosed = true;
            }, 80);
            setTimeout(() => {
              focused = true;
            }, 1_400);
            setTimeout(() => {
              reject(Object.assign(new Error('window closed'), { code: 'authorization_window_closed' }));
            }, 3_250);
          }),
      );
      const staged: StagedPasskeyChange = {
        rotationId: 'rot_desk_1',
        mode: 'add',
        verifyContext: { ...VERIFY_CONTEXT, rotationId: 'rot_desk_1', mode: 'add' },
        stagedNewWrapMeta: NEW_WRAP_META,
        sampleRecord: SAMPLE_RECORD,
        oldWrapMeta: OLD_WRAP_META,
        newProviderId: '1password',
      };

      const pending = runPasskeyChangeStep2(
        {
          api,
          getSandbox: async () => sandbox2,
          openAuthWindow: () => ({ id: 'win_step2_focus', close: vi.fn(), windowClosed: () => winClosed }),
        },
        staged,
      );
      await vi.advanceTimersByTimeAsync(3_400);
      const outcome = await pending;

      expect(outcome).toEqual({ ok: false, reason: 'verify_window_needed' });
    });

    it('returns browser_fallback and cancels /stage (never verify_window_needed) when openAuthWindow returns null after Desktop fallback tripped', async () => {
      vi.useFakeTimers({ toFake: ['setTimeout', 'setInterval', 'clearTimeout', 'clearInterval'] });
      vi.resetModules();
      enableDesktopPasskeyApp();
      vi.spyOn(document, 'hasFocus').mockReturnValue(true);

      const changeMod = await import('./vaultPasskeyChange');
      const handoffMod = await import('./vaultBrowserHandoff');
      const api = makeAddApi();
      const { sandbox1, sandbox2 } = makeSandboxes();
      let sbxCount = 0;
      let openCount = 0;
      const openAuthWindow = vi.fn(() => {
        openCount += 1;
        if (openCount === 1) {
          return { id: 'win_child_1', close: vi.fn(), windowClosed: () => true };
        }
        handoffMod.recordVaultPasskeyOutcome({ code: 'authorization_popup_blocked' });
        return null;
      });

      const pending = changeMod.runTwoPasskeysSingleWindowFlow(
        {
          api,
          getSandbox: async () => (sbxCount++ === 0 ? sandbox1 : sandbox2),
          resetSandbox: vi.fn(),
          openAuthWindow,
        },
        { mode: 'add' },
      );
      await vi.advanceTimersByTimeAsync(50);
      const outcome = await pending;

      expect(outcome).toMatchObject({
        ok: false,
        stage: 'after-create',
        reason: 'browser_fallback',
        code: 'authorization_popup_blocked',
      });
      expect(api.cancelVaultPasskeyChange).toHaveBeenCalledExactlyOnceWith({ rotation_id: 'rot_desk_1' });
    });
  });
});
