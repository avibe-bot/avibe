import { apiFetch } from '../../apiFetch';
import type { BlindBox } from '../../vaultCrypto';
import type { PolicyDowngradeContext } from '../../vaultPolicyWire';
import type { StandardRevealContext } from '../../vaultStandardRevealWire';
import type {
  StandardUpgradeContext,
  StandardUpgradeKeyContext,
  StandardUpgradeKeyMode,
  StandardUpgradeKeySignature,
  StandardUpgradeKeyVerifyContext,
  StandardUpgradeSealedEnvelope,
  StandardUpgradeSealedItem,
} from '../../vaultStandardUpgradeWire';
import { ApiError, type ApiTransport } from '../transport';
import { createInitialVaultApi } from './initialCoreApi';
import type {
  PasskeyRotateRewrappedRecord,
} from '../../vaultPasskeyChangeWire';
import type {
  AvaultAuthorizationStatus,
  SigningAddresses,
  SystemCredentialsHealth,
  VaultAccessFulfillmentPayload,
  VaultAgentBindingsBatchResult,
  VaultAuditEvent,
  VaultCapabilities,
  VaultCreatePayload,
  VaultFieldValuePayload,
  VaultFieldsBatchPayload,
  VaultGrant,
  VaultGrantDuration,
  VaultMetadataUpdatePayload,
  VaultPasskeyChangeAuthorizeResult,
  VaultPasskeyChangeBeginPayload,
  VaultPasskeyChangeBeginResult,
  VaultPasskeyChangeCancelResult,
  VaultPasskeyChangeCommitResult,
  VaultPasskeyChangeRegistrationPayload,
  VaultPasskeyChangeRevokePayload,
  VaultPasskeyChangeRevokeResult,
  VaultPasskeyChangeStageResult,
  VaultPasskeyDriftedPayload,
  VaultPasskeyResetResult,
  VaultPasskeyStatusRecordResult,
  VaultPasskeyVerifiedPayload,
  VaultRequest,
  VaultRevealContextResult,
  VaultSandboxRootMetadataResult,
  VaultSecret,
  VaultSettingsResult,
  VaultSettingsUpdatePayload,
  VaultSourceChallengeResult,
  VaultSourceConnectPayload,
  VaultSourceConnectResult,
  VaultSourceDisconnectResult,
  VaultSourceItemResult,
  VaultSourceSummary,
  VaultSourceSyncResult,
  VaultTotpCodeResult,
  VaultVmkResult,
  VaultWebAuthnAuthz,
  VaultWebAuthnRegistrationOptions,
  VaultWebAuthnRegistrationPayload,
  VaultWebAuthnSerializedCredential,
} from '../types';

/** A list a page shows waits for its answer (`lib/unansweredReads`); a press that is held until it is here does not. */
type ListRead = { unanswered?: 'fail' };

export function createVaultApi(transport: ApiTransport) {
  const {
    getCachedJson: getList,
    requestJson,
    postJson,
    deleteJson,
    patchJson,
  } = transport;
  // What the Vault reads is mostly what a press, a passkey or a sealing is held for: with no answer it
  // ends and says so, and the tap does not hang. Only the lists of the page wait (`getList`).
  const getJson: ApiTransport['getJson'] = (path, opts) => transport.getJson(path, { ...opts, unanswered: 'fail' });
  const getCachedJson: ApiTransport['getCachedJson'] = (path, ttlMs, opts) => (
    transport.getCachedJson(path, ttlMs, { ...opts, unanswered: 'fail' })
  );

  return {
    ...createInitialVaultApi(transport),
    getVaultVmk: (opts?: { cache?: boolean }): Promise<VaultVmkResult> =>
      getCachedJson<VaultVmkResult>('/api/vault/vmk', 1500, { handleError: false, ...opts }),
    listVaultSecrets: (
      opts?: { cache?: boolean; quiet?: boolean } & ListRead,
    ): Promise<{ ok: boolean; secrets: VaultSecret[]; capabilities?: VaultCapabilities; sources?: VaultSourceSummary[] }> =>
      getList('/api/vault/secrets', 1500, opts),
    createVaultSourceChallenge: (
      payload: { source_id: string; replace_source_id?: string },
    ): Promise<VaultSourceChallengeResult> =>
      postJson<VaultSourceChallengeResult>('/api/vault/sources/challenge', payload, { handleError: false }),
    connectVaultSource: (
      payload: VaultSourceConnectPayload,
    ): Promise<VaultSourceConnectResult> =>
      postJson<VaultSourceConnectResult>('/api/vault/sources/connect', payload, { handleError: false }),
    disconnectVaultSource: (
      sourceId: string,
    ): Promise<VaultSourceDisconnectResult> =>
      deleteJson<VaultSourceDisconnectResult>(`/api/vault/sources/${encodeURIComponent(sourceId)}`, undefined, { handleError: false }),
    syncVaultSources: (
      payload: { force: boolean },
    ): Promise<VaultSourceSyncResult> =>
      postJson<VaultSourceSyncResult>('/api/vault/sources/sync', payload, { handleError: false }),
    openVaultSourceItem: (
      payload: { name: string },
    ): Promise<VaultSourceItemResult> =>
      postJson<VaultSourceItemResult>('/api/vault/sources/item', payload, { handleError: false }),
    getVaultPubkey: (): Promise<{ ok: boolean; public_key: string; fingerprint: string }> =>
      getCachedJson('/api/vault/pubkey', 1500),
    getVaultAgentPubkey: (): Promise<{ ok: boolean; public_key: string; fingerprint: string }> =>
      getCachedJson('/api/vault/agent/pubkey', 1500),
    getAvaultAuthorization: async (): Promise<AvaultAuthorizationStatus> => {
      // Polled while an attempt runs: a failed read rejects quietly, so the caller keeps
      // its last status and keeps polling instead of taking an error body for a status.
      const path = '/api/vault/avault-authorization';
      const res = await apiFetch(path, { unanswered: 'fail' });
      if (!res.ok) throw new ApiError(`Request failed: ${path} (${res.status})`, res.status, null);
      return res.json();
    },
    authorizeAvault: (): Promise<AvaultAuthorizationStatus> =>
      postJson<AvaultAuthorizationStatus>('/api/vault/avault-authorization', {}),
    getSystemCredentialsHealth: async (): Promise<SystemCredentialsHealth | null> => {
      const path = '/api/health';
      const res = await apiFetch(path, { unanswered: 'fail' });
      if (!res.ok) return null;
      const data = await res.json();
      const health = data?.system_credentials;
      if (
        !data?.ok ||
        !health ||
        (health.state !== 'ok' && health.state !== 'needs_mac_approval' && health.state !== 'needs_reentry') ||
        !Array.isArray(health.affected_platforms)
      ) {
        return null;
      }
      return {
        state: health.state,
        affected_platforms: health.affected_platforms.filter((id: unknown): id is string => typeof id === 'string'),
      };
    },
    getVaultSandboxRootMetadata: (): Promise<VaultSandboxRootMetadataResult> =>
      getCachedJson<VaultSandboxRootMetadataResult>(
        '/api/vault/sandbox/root-metadata',
        1500,
        { handleError: false },
      ),
    createVaultAgentBindingsBatch: (payload: {
      request_id: string;
      grant_duration?: VaultGrantDuration;
    }): Promise<VaultAgentBindingsBatchResult> =>
      postJson<VaultAgentBindingsBatchResult>(
        '/api/vault/agent-bindings:batch',
        payload,
        { handleError: false },
      ),
    getVaultSettings: (): Promise<VaultSettingsResult> =>
      getJson<VaultSettingsResult>('/api/vault/settings', { handleError: false }),
    saveVaultSettings: (payload: VaultSettingsUpdatePayload): Promise<VaultSettingsResult> =>
      patchJson<VaultSettingsResult>('/api/vault/settings', payload, { handleError: false }),
    resetVaultPasskey: (): Promise<VaultPasskeyResetResult> =>
      postJson<VaultPasskeyResetResult>('/api/vault/passkey/reset', {}, { handleError: false }),
    beginVaultPasskeyChange: (
      payload: VaultPasskeyChangeBeginPayload = {},
    ): Promise<VaultPasskeyChangeBeginResult> =>
      postJson<VaultPasskeyChangeBeginResult>('/api/vault/passkey/change/begin', payload, { handleError: false }),
    authorizeVaultPasskeyChange: (payload: {
      rotation_id: string;
      challenge_id: string;
      assertion: VaultWebAuthnSerializedCredential;
    }): Promise<VaultPasskeyChangeAuthorizeResult> =>
      postJson<VaultPasskeyChangeAuthorizeResult>('/api/vault/passkey/change/authorize', payload, { handleError: false }),
    stageVaultPasskeyChange: (payload: {
      rotation_id: string;
      new_wrap_meta: string;
      registration: VaultPasskeyChangeRegistrationPayload;
      tag1: string;
      rewrapped_records?: PasskeyRotateRewrappedRecord[];
      confirm_legacy_not_apple?: boolean;
      confirm_unverified_store?: boolean;
    }): Promise<VaultPasskeyChangeStageResult> =>
      postJson<VaultPasskeyChangeStageResult>('/api/vault/passkey/change/stage', payload, { handleError: false }),
    commitVaultPasskeyChange: (payload: {
      rotation_id: string;
      challenge_id: string;
      assertion: VaultWebAuthnSerializedCredential;
      tag2: string;
    }): Promise<VaultPasskeyChangeCommitResult> =>
      postJson<VaultPasskeyChangeCommitResult>('/api/vault/passkey/change/commit', payload, { handleError: false }),
    revokeVaultPasskeyChange: (
      payload: VaultPasskeyChangeRevokePayload,
    ): Promise<VaultPasskeyChangeRevokeResult> =>
      postJson<VaultPasskeyChangeRevokeResult>('/api/vault/passkey/change/revoke', payload, { handleError: false }),
    cancelVaultPasskeyChange: (payload: { rotation_id?: string } = {}): Promise<VaultPasskeyChangeCancelResult> =>
      postJson<VaultPasskeyChangeCancelResult>('/api/vault/passkey/change/cancel', payload, { handleError: false }),
    recordVaultPasskeyVerified: (
      payload: VaultPasskeyVerifiedPayload,
    ): Promise<VaultPasskeyStatusRecordResult> =>
      postJson<VaultPasskeyStatusRecordResult>('/api/vault/passkey/verified', payload, { handleError: false }),
    recordVaultPasskeyDrifted: (
      payload: VaultPasskeyDriftedPayload,
    ): Promise<VaultPasskeyStatusRecordResult> =>
      postJson<VaultPasskeyStatusRecordResult>('/api/vault/passkey/drifted', payload, { handleError: false }),
    createVaultRevealContext: (
      name: string,
      payload?: { session_label?: string; field?: string },
    ): Promise<VaultRevealContextResult> =>
      postJson<VaultRevealContextResult>(
        `/api/vault/secrets/${encodeURIComponent(name)}/reveal-context`,
        payload ?? {},
        { handleError: false },
      ),
    generateVaultTotpCode: (
      name: string,
      payload?: { field?: string; min_ttl_secs?: number },
    ): Promise<VaultTotpCodeResult> =>
      postJson<VaultTotpCodeResult>(
        `/api/vault/secrets/${encodeURIComponent(name)}/totp`,
        payload ?? {},
        { handleError: false },
      ),
    deriveSigningAddresses: (
      publicKey: string,
    ): Promise<{ ok: boolean; addresses?: SigningAddresses; code?: string; message?: string }> =>
      postJson(
        '/api/vault/signing-addresses',
        { public_key: publicKey },
        { handleError: false },
      ),
    createVaultAuthzWebAuthnOptions: (): Promise<VaultWebAuthnRegistrationOptions> =>
      postJson<VaultWebAuthnRegistrationOptions>(
        '/api/vault/authz/factors/webauthn/options',
        {},
      ),
    registerVaultAuthzWebAuthnFactor: (
      payload: VaultWebAuthnRegistrationPayload,
    ): Promise<{ ok: boolean; factor?: Record<string, unknown>; code?: string; message?: string }> =>
      postJson('/api/vault/authz/factors/webauthn', payload),
    createVaultSecret: (
      payload: VaultCreatePayload,
      opts?: { handleError?: boolean },
    ): Promise<{ ok: boolean; secret?: VaultSecret; reconciliation?: unknown; code?: string; message?: string }> =>
      postJson('/api/vault/secrets', payload, opts),
    getVaultHdReconciliation: (
      name: string,
    ): Promise<{ ok: boolean; reconciliation?: unknown; code?: string; message?: string }> =>
      getJson(
        `/api/vault/secrets/${encodeURIComponent(name)}/hd-reconciliation`,
        { handleError: false },
      ),
    updateVaultSecret: (
      name: string,
      payload: VaultMetadataUpdatePayload,
      opts?: { handleError?: boolean },
    ): Promise<{ ok: boolean; secret?: VaultSecret; code?: string; message?: string }> =>
      patchJson(`/api/vault/secrets/${encodeURIComponent(name)}`, payload, opts),
    enableVaultHdAccount: (
      name: string,
      opts?: { handleError?: boolean },
    ): Promise<{ ok: boolean; secret?: VaultSecret; code?: string; message?: string }> =>
      postJson(`/api/vault/secrets/${encodeURIComponent(name)}/accounts`, {}, opts),
    updateVaultHdAccount: (
      name: string,
      account: number,
      payload: { name?: string | null; always_ask?: boolean },
      opts?: { handleError?: boolean },
    ): Promise<{ ok: boolean; secret?: VaultSecret; code?: string; message?: string }> =>
      patchJson(
        `/api/vault/secrets/${encodeURIComponent(name)}/accounts/${account}`,
        payload,
        opts,
      ),
    createVaultSigningPolicyChallenge: (
      name: string,
      payload: { always_ask: false; account?: number },
    ): Promise<{ ok: boolean; context?: PolicyDowngradeContext; code?: string; message?: string }> =>
      postJson(
        `/api/vault/secrets/${encodeURIComponent(name)}/signing-policy/challenge`,
        payload,
        { handleError: false },
      ),
    completeVaultSigningPolicyDowngrade: (
      name: string,
      payload: { context: PolicyDowngradeContext; authorization: VaultWebAuthnAuthz },
    ): Promise<{ ok: boolean; secret?: VaultSecret; code?: string; message?: string }> =>
      postJson(
        `/api/vault/secrets/${encodeURIComponent(name)}/signing-policy`,
        payload,
        { handleError: false },
      ),
    createVaultStandardRevealChallenge: (
      name: string,
      payload: { recipient_public_key: string; fields?: string[] },
    ): Promise<{ ok: boolean; context?: StandardRevealContext; code?: string; message?: string }> =>
      postJson(
        `/api/vault/secrets/${encodeURIComponent(name)}/standard-reveal/challenge`,
        payload,
        { handleError: false },
      ),
    completeVaultStandardReveal: (
      name: string,
      payload: { context: StandardRevealContext; recipient_public_key: string; authorization: VaultWebAuthnAuthz },
    ): Promise<{
      ok: boolean;
      request_id?: string;
      secret?: string;
      default_field?: string;
      items?: Array<{ field: string; name: string; blind_box: BlindBox }>;
      code?: string;
      message?: string;
    }> =>
      postJson(
        `/api/vault/secrets/${encodeURIComponent(name)}/standard-reveal`,
        payload,
        { handleError: false },
      ),
    createVaultStandardUpgradeChallenge: (
      name: string,
      payload: { recipient_public_key: string },
    ): Promise<{
      ok: boolean;
      upgrade_kind?: 'static' | 'keypair';
      mode?: StandardUpgradeKeyMode;
      context?: StandardUpgradeContext | StandardUpgradeKeyContext;
      wrap_meta?: string;
      requires_root_attestation?: boolean;
      code?: string;
      message?: string;
    }> =>
      postJson(
        `/api/vault/secrets/${encodeURIComponent(name)}/upgrade-protection/challenge`,
        payload,
        { handleError: false },
      ),
    reboxVaultStandardUpgrade: (
      name: string,
      payload: {
        context: StandardUpgradeContext | StandardUpgradeKeyContext;
        recipient_public_key: string;
        authorization: VaultWebAuthnAuthz;
      },
    ): Promise<{
      ok: boolean;
      upgrade_kind?: 'static' | 'keypair';
      mode?: StandardUpgradeKeyMode;
      request_id?: string;
      secret?: string;
      default_field?: string;
      wrap_meta?: string;
      commit_token?: string;
      items?: Array<{ field: string; name: string; blind_box: BlindBox }>;
      blind_box?: BlindBox;
      code?: string;
      message?: string;
    }> =>
      postJson(
        `/api/vault/secrets/${encodeURIComponent(name)}/upgrade-protection/rebox`,
        payload,
        { handleError: false },
      ),
    stageVaultStandardUpgrade: (
      name: string,
      payload: {
        commit_token: string;
        recipient_public_key_sha256: string;
        envelope: StandardUpgradeSealedEnvelope;
      },
    ): Promise<{
      ok: boolean;
      verify_context?: StandardUpgradeKeyVerifyContext;
      staged_envelope?: StandardUpgradeSealedEnvelope;
      code?: string;
      message?: string;
    }> =>
      postJson(
        `/api/vault/secrets/${encodeURIComponent(name)}/upgrade-protection/stage`,
        payload,
        { handleError: false },
      ),
    cancelVaultStandardUpgrade: (
      name: string,
      payload: { verify_challenge_id?: string } = {},
    ): Promise<{
      ok: boolean;
      cancelled?: number;
      code?: string;
      message?: string;
    }> =>
      postJson(
        `/api/vault/secrets/${encodeURIComponent(name)}/upgrade-protection/cancel`,
        payload,
        { handleError: false },
      ),
    commitVaultStandardUpgrade: (
      name: string,
      payload:
        | {
            commit_token: string;
            recipient_public_key_sha256: string;
            envelopes: StandardUpgradeSealedItem[];
          }
        | {
            verify_challenge_id: string;
            actual_envelope_sha256: string;
            signatures: Record<string, StandardUpgradeKeySignature>;
          },
    ): Promise<{
      ok: boolean;
      secret?: VaultSecret;
      wal_checkpoint_completed?: boolean;
      wal_cleanup_pending?: boolean;
      verified_standard_removed?: boolean;
      code?: string;
      message?: string;
    }> =>
      postJson(
        `/api/vault/secrets/${encodeURIComponent(name)}/upgrade-protection/commit`,
        payload,
        { handleError: false },
      ),
    cleanupVaultStandardUpgradeWal: (
      name: string,
    ): Promise<{
      ok: boolean;
      wal_checkpoint_completed?: boolean;
      verified_standard_removed?: boolean;
      code?: string;
      message?: string;
    }> =>
      postJson(
        `/api/vault/secrets/${encodeURIComponent(name)}/upgrade-protection/cleanup`,
        {},
        { handleError: false },
      ),
    prepareVaultBitcoinAddressTypes: (
      name: string,
      opts?: { handleError?: boolean },
    ): Promise<{ ok: boolean; secret?: VaultSecret; code?: string; message?: string }> =>
      postJson(
        `/api/vault/secrets/${encodeURIComponent(name)}/bitcoin-address-types`,
        {},
        opts,
      ),
    completeVaultSetup: (payload: {
      wrap_meta: string;
      authz_factor_registration: VaultWebAuthnRegistrationPayload;
    }): Promise<{ ok: boolean; exists?: boolean; wrap_meta?: string; code?: string; message?: string }> =>
      postJson('/api/vault/setup', payload, { handleError: false }),
    updateVaultSecretField: async (
      name: string,
      field: string,
      payload: VaultFieldValuePayload,
      opts?: { handleError?: boolean },
    ): Promise<{ ok: boolean; secret?: VaultSecret; code?: string; message?: string }> => {
      const path = `/api/vault/secrets/${encodeURIComponent(name)}/fields/${encodeURIComponent(field)}`;
      const { payloadJson } = await requestJson<{
        ok: boolean;
        secret?: VaultSecret;
        code?: string;
        message?: string;
      }>(
        path,
        {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        },
        path,
        opts,
      );
      return payloadJson;
    },
    updateVaultSecretFields: async (
      name: string,
      payload: VaultFieldsBatchPayload,
      opts?: { handleError?: boolean },
    ): Promise<{ ok: boolean; secret?: VaultSecret; code?: string; message?: string }> => {
      const path = `/api/vault/secrets/${encodeURIComponent(name)}/fields`;
      const { payloadJson } = await requestJson<{
        ok: boolean;
        secret?: VaultSecret;
        code?: string;
        message?: string;
      }>(
        path,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        },
        path,
        opts,
      );
      return payloadJson;
    },
    deleteVaultSecretField: (
      name: string,
      field: string,
      payload: { expected_updated_at: string },
    ): Promise<{ ok: boolean; secret?: VaultSecret; code?: string; message?: string }> =>
      deleteJson(
        `/api/vault/secrets/${encodeURIComponent(name)}/fields/${encodeURIComponent(field)}`,
        payload,
        { handleError: false },
      ),
    deleteVaultSecret: (
      name: string,
    ): Promise<{ ok: boolean; removed?: boolean; code?: string; message?: string }> =>
      deleteJson(`/api/vault/secrets/${encodeURIComponent(name)}`),
    getVaultProvisionRequest: (
      name: string,
      opts?: { handleError?: boolean },
    ): Promise<{ ok: boolean; request: VaultRequest | null; ambiguous?: boolean }> =>
      getCachedJson(`/api/vault/provision-requests/${encodeURIComponent(name)}`, 1500, opts),
    getVaultProvisionRequestById: (
      requestId: string,
      opts?: { handleError?: boolean },
    ): Promise<{ ok: boolean; request: VaultRequest | null }> =>
      getCachedJson(`/api/vault/provision-requests/by-id/${encodeURIComponent(requestId)}`, 1500, opts),
    getVaultRequest: (
      requestId: string,
      opts?: { signal?: AbortSignal },
    ): Promise<{ ok?: boolean; request?: VaultRequest; code?: string; message?: string }> =>
      getJson(`/api/vault/requests/${encodeURIComponent(requestId)}`, {
        handleError: false,
        signal: opts?.signal,
      }),
    denyVaultRequest: (
      requestId: string,
    ): Promise<{ ok: boolean; request?: VaultRequest; code?: string; message?: string }> =>
      postJson(`/api/vault/requests/${encodeURIComponent(requestId)}/deny`, {}),
    approveVaultDeleteRequest: (
      requestId: string,
    ): Promise<{ ok: boolean; request?: VaultRequest; removed?: boolean; name?: string; code?: string; message?: string }> =>
      postJson(`/api/vault/requests/${encodeURIComponent(requestId)}/approve-delete`, {}),
    fulfillVaultAccessRequest: (
      requestId: string,
      payload: VaultAccessFulfillmentPayload,
    ): Promise<{ ok: boolean; request_id?: string; grant?: VaultGrant; result?: { type: string; grant?: VaultGrant }; code?: string; message?: string }> =>
      postJson(`/api/vault/requests/${encodeURIComponent(requestId)}/fulfill-access`, payload),
    getVaultGrants: (
      params?: { status?: string; sessionId?: string },
      opts?: { handleError?: boolean } & ListRead,
    ): Promise<{ ok: boolean; grants: VaultGrant[] }> => {
      const search = new URLSearchParams();
      if (params?.status) search.set('status', params.status);
      if (params?.sessionId) search.set('session_id', params.sessionId);
      const qs = search.toString();
      return getList(qs ? `/api/vault/grants?${qs}` : '/api/vault/grants', 1500, opts);
    },
    createVaultGrant: (
      payload: Record<string, unknown>,
    ): Promise<{ ok: boolean; grant: VaultGrant; code?: string; message?: string }> =>
      postJson('/api/vault/grants', payload),
    revokeVaultGrant: (
      grantId: string,
    ): Promise<{ ok: boolean; grant?: VaultGrant; code?: string; message?: string }> =>
      deleteJson(`/api/vault/grants/${encodeURIComponent(grantId)}`),
    signVaultDigest: (
      payload: Record<string, unknown>,
    ): Promise<{ ok: boolean; signature?: Record<string, unknown>; request?: VaultRequest; code?: string; message?: string }> =>
      postJson('/api/vault/sign', payload),
    pinVaultPubkey: (
      payload: Record<string, unknown>,
    ): Promise<{ ok: boolean; secret?: VaultSecret; code?: string; message?: string }> =>
      postJson('/api/vault/pubkey-pin', payload),
    getVaultAudit: (
      params?: { secret?: string; limit?: number },
      opts?: { quiet?: boolean },
    ): Promise<{ ok: boolean; events: VaultAuditEvent[] }> => {
      const search = new URLSearchParams();
      if (params?.secret) search.set('secret', params.secret);
      if (params?.limit) search.set('limit', String(params.limit));
      const qs = search.toString();
      return getList(qs ? `/api/vault/audit?${qs}` : '/api/vault/audit', 1500, opts);
    },
  };
}

export type VaultApi = ReturnType<typeof createVaultApi>;
