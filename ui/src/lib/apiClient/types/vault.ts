import type { VaultSessionPolicy } from '../../vaultSandboxPolicy';
import type {
  PasskeyRotateAuthorizeContext,
  PasskeyRotateMode,
  PasskeyRotateRecordInput,
  PasskeyRotateRegistration,
  PasskeyRotateRevokeSampleRecord,
  PasskeyRotateRewrappedRecord,
  PasskeyRotateRollbackRootMeta,
  PasskeyRotateSampleRecord,
  PasskeyRotateVerifyContext,
} from '../../vaultPasskeyChangeWire';
import type {
  VaultPasskeyBrowserFamily,
  VaultPasskeyDeviceClass,
  VaultPasskeySourceSurface,
} from '../../vaultPasskeyDiagnostics';

/** Receive addresses derived from a keypair secret's secp256k1 public key. */
export type SigningAddresses = {
  eth?: string;
  btc_legacy?: string;
  btc_segwit?: string;
  btc_taproot?: string;
  /** An Ed25519 key's only identity: the base58 public key. */
  solana?: string;
};

export type VaultFieldType = 'secret' | 'totp';

export type VaultOnePasswordMeta = {
  source_id: string;
  vault_id: string;
  vault_title: string;
  item_id: string;
  title: string;
  category: string;
  fields_known: boolean;
};

export type VaultSourceVaultSummary = {
  id: string;
  title: string;
  state: 'active' | 'gone' | 'too_large';
  last_code?: string | null;
  content_version: number | null;
  active_items: number;
};

export type VaultSourceSummary = {
  source_id: string;
  last_look: number | null;
  last_code: string | null;
  retry_after_secs?: number;
  vaults: VaultSourceVaultSummary[];
};

export type VaultSourceChallengeResult = {
  ok: boolean;
  public_key?: string;
  fingerprint?: string;
  nonce?: string;
  expires_at_unix?: number;
  code?: string;
  message?: string;
  retry_after_secs?: number;
};

export type VaultSourceConnectPayload = {
  source_id: string;
  replace_source_id?: string;
  blind_box: VaultBlindBox;
  approval: {
    nonce: string;
    expires_at_unix: number;
  };
};

export type VaultSourceConnectResult = {
  ok: boolean;
  source?: VaultSourceSummary;
  code?: string;
  message?: string;
  retry_after_secs?: number;
};

export type VaultSourceSyncResult = {
  ok: boolean;
  sources?: VaultSourceSummary[];
  code?: string;
  message?: string;
  retry_after_secs?: number;
};

export type VaultSourceItemResult = {
  ok: boolean;
  secret?: VaultSecret;
  code?: string;
  message?: string;
  retry_after_secs?: number;
};

export type VaultSourceDisconnectResult = {
  ok: boolean;
  code?: string;
  message?: string;
};

export type VaultSecret = {
  name: string;
  /** Absent on legacy servers; null on external source entries with no default field. */
  default_field?: string | null;
  fields?: string[];
  /** Non-default per-field types (e.g. `{ totp: 'totp' }`). Absent when every field is a regular secret. */
  field_types?: Record<string, VaultFieldType>;
  /** Present only when the stored extra-field section could not be read safely. */
  fields_state?: 'corrupt';
  /** Fields whose current value an Agent (`vibe vault generate` from a Session) or the CLI generated
   *  inside avault. The server drops an entry when the user replaces or removes that value. */
  generated?: VaultGeneratedField[];
  /** Flat tag list; skill association is a reserved `skill:<name>` tag (see lib/vaultTags). */
  tags: string[];
  kind: string;
  protection: string;
  signer_kind: string | null;
  /** Receive addresses derived from a keypair secret's public key. Agents and the UI
   *  identify a signing key by address; the raw public key is never surfaced here. */
  signing_addresses?: SigningAddresses | null;
  /** The Bitcoin types this key can sign for (server capability, not inferred from addresses). */
  bitcoin_address_types?: BitcoinAddressType[];
  /** A seed wallet prepared for the three Bitcoin types. Absent: Taproot only until prepared. */
  bitcoin_profile?: 'bitcoin-address-types-v1';
  /** The key's curve from its stored public metadata; present even when no address can be derived. */
  signing_curve?: 'secp256k1' | 'ed25519';
  /** A seed-phrase wallet (`signer_kind: 'hd-seed'`): its enabled accounts, #0 first, and how many
   *  it may have (docs/plans/vault-hd-wallets.md). Addresses are derived by avault at import. */
  accounts?: VaultHdAccount[];
  account_limit?: number;
  source: string;
  /** External 1Password reference metadata (`source: 'op-reference'`). */
  onepassword?: VaultOnePasswordMeta;
  description?: string | null;
  policy: Record<string, unknown>;
  last_used_at: string | null;
  use_count: number;
  created_at: string;
  updated_at: string;
  /** True for a temporary secret created from `vibe vault request --temp`: always Standard tier,
   *  immutable, and automatically deleted at `expires_at`. Absent on ordinary secrets. */
  temporary?: boolean;
  /** UTC ISO-8601 deletion deadline for a temporary secret, measured from save. Absent on ordinary secrets. */
  expires_at?: string | null;
  /** Present as true only while background WAL truncation is owed after Standard -> Protected conversion. */
  wal_cleanup_pending?: boolean;
};

/** Who generated one field's current value. `session_title` is the title when it was generated;
 *  the Session may have been renamed or deleted since. */
export type VaultGeneratedField = {
  field: string;
  by: 'agent' | 'cli';
  session_id: string | null;
  session_title: string | null;
  at: string;
  type: 'password' | 'hex' | 'base64';
  length?: number;
  bytes?: number;
};

/** A Bitcoin script type the server can sign for: Legacy P2PKH, Native SegWit P2WPKH, Taproot. */
export type BitcoinAddressType = 'p2pkh' | 'p2wpkh' | 'p2tr';

export type VaultHdAccount = {
  account: number;
  /** Null: the localized fallback name. */
  name: string | null;
  eth: string;
  btc_taproot: string;
  /** bitcoin-address-types-v1 (docs/plans/vault-bitcoin-address-types.md): present once the wallet is
   *  prepared; `bitcoin_address_types` lists the types the server can sign for. */
  btc_segwit?: string;
  btc_legacy?: string;
  bitcoin_paths?: { p2pkh: string; p2wpkh: string; p2tr: string };
  bitcoin_address_types?: BitcoinAddressType[];
  solana: string;
  paths: { evm: string; bitcoin: string; solana: string };
  always_ask: boolean;
  /** The Session whose request last signed with this account. `chain` is absent on older rows. */
  last_signer: { session_id: string; at: string; chain?: 'evm' | 'bitcoin' | 'solana' } | null;
};

export type VaultAuditEvent = {
  id: string;
  ts: string;
  event: string;
  secret_name: string | null;
  request_id: string | null;
  grant_id: string | null;
  /** JSON, as stored. */
  delivery?: string | null;
};

export type VaultRequest = {
  id: string;
  request_type: string;
  secret_name: string | null;
  requester: unknown;
  delivery: unknown;
  status: string;
  message_id: string | null;
  created_at: string;
  decided_at: string | null;
  expires_at: string | null;
  card?: Record<string, unknown> | null;
  session?: VaultRequestSession | null;
  /** The Turn that asked began in another room than the one the card stands in, or with a report this chat does not draw.
   *  Told only when it is so. */
  from_elsewhere?: boolean;
  /** On a proof-free summary row only (`card: null`): the key's tier, `protected` or null. Its
   *  `secret_name` may be null too when the whole name would not fit the summary. */
  protection?: 'protected' | null;
  /** True for a temporary provision request (`--temp`); absent on ordinary requests. */
  temporary?: boolean;
  /** Requested lifetime in minutes (5–1440, default 15) from save; absent on ordinary requests. */
  temporary_minutes?: number;
};

export type VaultRequestSession = {
  id: string;
  title: string | null;
  label: string | null;
  platform: string | null;
  scope_kind: string | null;
  is_workbench: boolean;
};

export type PendingDeviceRequest = {
  id: string;
  operation: 'alarm.create' | 'reminder.create';
  kind: 'alarm' | 'reminder';
  title: string;
  fire_at: string;
  time_zone: string;
  device_id: string;
  device_name: string;
  state: 'waiting_for_device' | 'waiting_for_user';
  created_at: string;
  expires_at: string;
  session?: VaultRequestSession | null;
};

export type VaultGenerateRecipe =
  | { type: 'password'; length?: number; digits?: boolean; symbols?: boolean; no_lookalikes?: boolean; field?: string }
  | { type: 'hex' | 'base64'; bytes?: number; field?: string };

export type VaultRequestSpec = {
  kind?: 'static';
  default_field?: string;
  fields?: string[];
  field_types?: Record<string, VaultFieldType>;
  /** Advisory browser preset only; never generates, saves, or authorizes a value. */
  generate?: VaultGenerateRecipe;
  protection?: 'standard' | 'protected';
  description?: string;
  /** May already include `skill:<name>` tags; `links.skills` is a bare-name convenience mirror. */
  tags?: string[];
  policy?: {
    allowed_hosts?: string[];
    auth?: { type?: 'bearer' | 'header' | 'query'; name?: string };
  };
  links?: { skills?: string[] };
};

/**
 * How a grant's protected set was selected. Env selectors are explicit secret/env
 * names (`OPENAI_API_KEY`, `DB_URL=PROD_DB_URL`); tag selectors group by tag, with
 * skill selectors carried as `skill:<name>` tags.
 */
export type VaultSourceSelector = { env?: string[]; env_from?: string[]; tags?: string[] };

/**
 * A grant is a first-class, time-limited authorization for avault to use a fixed set
 * of protected secrets (design: docs/plans/vaults-grant-delivery-refactor.md §6). It
 * is keyed by `id` (the grant_id); `member_snapshot` is the frozen protected set and
 * `source_selector` records how it was chosen. Tag edits never mutate an active grant.
 */
export type VaultGrant = {
  id: string;
  source_selector: VaultSourceSelector;
  session_id: string | null;
  purpose: string;
  status: string;
  request_id: string | null;
  created_at: string;
  expires_at: string;
  revoked_at: string | null;
  member_snapshot: string[];
  member_count: number;
  runtime_member_count: number;
  delivery_ready?: boolean;
  delivery_status?: string;
  one_shot?: boolean;
};

type VaultBlindBox = {
  scheme: string;
  enc: string;
  ct: string;
};

/**
 * Browser-relayed protected access fulfillment. The browser releases each protected
 * DEK as an opaque HPKE blind box addressed to the resident avault agent and submits
 * ONLY `{name, dek_blindbox, approval}` per secret — never a raw DEK or plaintext.
 */
export type VaultAccessFulfillmentPayload = {
  grant_id?: string;
  session_id?: string | null;
  /** Approver-chosen agent access duration (protocol v2 §7.1); supersedes the old fixed ttl. */
  grant_duration?: VaultGrantDuration;
  this_session_only?: boolean;
  agent_pubkey?: { public_key?: string; fingerprint?: string };
  deks?: Array<{ name: string; dek_blindbox: VaultBlindBox; approval: Record<string, unknown> }>;
};

export type VaultSandboxRootMetadataResult = {
  ok: boolean;
  root_metadata: {
    daemon: {
      verificationKeys: Array<{ alg: 'ed25519'; keyId: string; publicKey: string }>;
    };
  };
  code?: string;
  message?: string;
};

/** Approver-chosen agent access duration (protocol v2 §7.1). `'one-time'` = a single delivery. */
export type VaultGrantDuration = 'one-time' | number;

/**
 * The ed25519-signed operation context the daemon issues and the sandbox renders verbatim
 * (protocol v2 §6.2). Everything a human authorizes — the covered secrets, session, command,
 * egress, source, and agent access duration — travels inside the signed `display` block so a
 * compromised parent can't rewrite the consent story.
 */
export type VaultSignedOperationContext = {
  v: 2;
  purpose: 'agent-deliver' | 'sign' | 'reveal';
  requestId: string;
  grantId?: string;
  display: {
    secrets: Array<{ name: string; kind: 'static' | 'keypair' }>;
    sessionLabel?: string;
    command?: string;
    egress?: string;
    source?: { env?: string[]; tags?: string[]; skills?: string[] };
    grantTtlSeconds?: number;
  };
  release?: {
    name?: string;
    scheme?: string;
    /** secp256k1 schemes bind a 32-byte digest; `ed25519` binds the exact message instead. */
    digest?: string;
    messageHex?: string;
    publicKey?: string;
    signingContext?: Record<string, unknown>;
    [key: string]: unknown;
  };
  agent?: { publicKey: { public_key: string; fingerprint?: string }; fingerprint: string };
  expiresAt: string;
  signature: { alg: 'ed25519'; keyId: string; value: string };
};

/**
 * One `POST /api/vault/agent-bindings:batch` call returns per-secret signed contexts sharing one
 * display block (protocol v2 §7.1) — the parent brokers all members to the sandbox in a single
 * `approveRelease`, then submits the resulting blind boxes with the matching `approval` handles.
 */
export type VaultAgentBindingsBatchResult = {
  ok: boolean;
  request_id?: string;
  grant_id?: string;
  grant_duration?: VaultGrantDuration;
  ttl_seconds?: number;
  agent?: { publicKey: { public_key: string; fingerprint?: string }; fingerprint: string };
  agent_pubkey: { public_key: string; fingerprint: string };
  items: Array<{
    name: string;
    context: VaultSignedOperationContext;
    approval: { nonce: string; expires_at_unix: number };
  }>;
  code?: string;
  message?: string;
};

/** Persisted vault session settings (daemon side). Mirrors `GET/PATCH /api/vault/settings`. */
export type VaultSettings = {
  unlock_window_seconds: number;
  strict_approvals: boolean;
  last_grant_ttl: VaultGrantDuration;
};

export type VaultSettingsUpdatePayload = Partial<VaultSettings> & {
  single_key_notice_dismissed?: boolean;
};

export type VaultPasskeyProviderId =
  | 'apple_passwords'
  | '1password'
  | 'bitwarden'
  | 'dashlane'
  | 'proton_pass'
  | 'keepassxc'
  | 'google_password_manager'
  | 'chrome_mac'
  | 'security_key'
  | 'unknown';

export type VaultPasskeyIndependence = 'verified' | 'unverified';
export type VaultPasskeyKeyStatus = 'active' | 'drifted' | 'standard_drifted' | 'dead';

/** Owner-only non-secret summary for one passkey protecting the Protected Vault. */
export interface VaultPasskeyKeySummary {
  id: string;
  provider_id: VaultPasskeyProviderId | null;
  independence: VaultPasskeyIndependence;
  created_at: string;
  last_verified_at: string | null;
  /** UTC ISO timestamp when this key was marked failed/drifted, when reported by the server. */
  drifted_at?: string | null;
  /** Optional 4-lowercase-hex suffix matching the password manager entry name; null for legacy keys. */
  name_tag?: string | null;
  status: VaultPasskeyKeyStatus | string;
  verified_browser_count: number;
  verified_device_count: number;
  is_legacy: boolean;
}

export type VaultPasskeyResetBlockedReason =
  | 'not_owner'
  | 'protected_items_exist'
  | 'conversion_in_flight'
  | 'passkey_change_in_flight';

export type VaultPasskeyChangeBlockedReason =
  | 'not_owner'
  | 'no_protected_items'
  | 'conversion_in_flight'
  | 'sandbox_unsupported'
  | 'factor_unavailable'
  | 'legacy_registration_missing'
  | 'revoke_rollback_pending';

export type VaultPasskeyAddBlockedReason =
  | VaultPasskeyChangeBlockedReason
  | 'max_keys';

export type VaultPasskeyStagedChangeState = 'pending' | 'authorized' | 'staged';

export interface VaultPasskeyStatus {
  configured: boolean;
  protected_count: number;
  key_count?: number;
  max_keys?: number;
  /** Owner-only list of active passkeys; omitted by backend for non-owner Managers. */
  keys?: VaultPasskeyKeySummary[];
  /** Owner-only count of non-custody WebAuthn authorization factors; omitted for Managers. */
  extra_authz_factor_count?: number;
  /** Owner-only flag when a 2->1 revoke rollback slot is still awaiting a real unlock proof. */
  revoke_rollback_pending?: boolean;
  /** Owner-only persistent dismissal for the one-time single-key backup banner. */
  single_key_notice_dismissed?: boolean;
  can_add?: boolean;
  add_blocked_reason?: VaultPasskeyAddBlockedReason | null;
  can_reset: boolean;
  reset_blocked_reason?: VaultPasskeyResetBlockedReason | null;
  can_change?: boolean;
  change_blocked_reason?: VaultPasskeyChangeBlockedReason | null;
  staged_change_state?: VaultPasskeyStagedChangeState | null;
  is_owner: boolean;
  legacy?: boolean;
}

export interface VaultPasskeyResetResult {
  ok: boolean;
  reset?: boolean;
  passkey?: VaultPasskeyStatus;
  code?: string;
  message?: string;
}

export type VaultPasskeyChangeBeginPayload =
  | Record<string, never>
  | { mode: 'add' }
  | { mode: 'replace'; target_factor_id?: string };

export interface VaultPasskeyChangeBeginResult {
  ok: boolean;
  rotation_id?: string;
  mode?: PasskeyRotateMode;
  target_factor_id?: string;
  authorizing_factor_id?: string;
  existing_provider_id?: VaultPasskeyProviderId | null;
  surviving_provider_id?: VaultPasskeyProviderId | null;
  existing_aaguid?: string | null;
  surviving_aaguid?: string | null;
  context?: PasskeyRotateAuthorizeContext;
  wrap_meta?: string;
  code?: string;
  message?: string;
}

export interface VaultPasskeyChangeAuthorizeResult {
  ok: boolean;
  rotation_id?: string;
  server_nonce?: string;
  vault_user_handle?: string;
  authz_registration_options?: VaultWebAuthnRegistrationOptions;
  records?: PasskeyRotateRecordInput[];
  sample_record?: PasskeyRotateRevokeSampleRecord | null;
  code?: string;
  message?: string;
}

export interface VaultPasskeyChangeStageResult {
  ok: boolean;
  rotation_id?: string;
  verify_context?: PasskeyRotateVerifyContext;
  staged_new_wrap_meta?: string;
  sample_record?: PasskeyRotateSampleRecord | null;
  code?: string;
  message?: string;
}

export interface VaultPasskeyChangeCommitResult {
  ok: boolean;
  changed?: boolean;
  wrap_meta?: string;
  passkey?: VaultPasskeyStatus;
  code?: string;
  message?: string;
}

export interface VaultPasskeyChangeRevokePayload {
  rotation_id: string;
  new_wrap_meta: string;
  rewrapped_records: PasskeyRotateRewrappedRecord[];
  rewrapped_digest: string;
  rollback_clear_commitment: string;
  rollback_root_meta?: PasskeyRotateRollbackRootMeta;
}

export interface VaultPasskeyChangeRevokeResult {
  ok: boolean;
  changed?: boolean;
  wrap_meta?: string;
  passkey?: VaultPasskeyStatus;
  code?: string;
  message?: string;
}

export interface VaultPasskeyChangeCancelResult {
  ok: boolean;
  cancelled?: boolean;
  passkey?: VaultPasskeyStatus;
  code?: string;
  message?: string;
}

export interface VaultPasskeyVerifiedPayload {
  factor_id: string;
  device_class: VaultPasskeyDeviceClass;
  source_surface: VaultPasskeySourceSurface;
  browser_family: VaultPasskeyBrowserFamily;
  probe_fp?: string;
  rollback_clear_proof?: string;
  root_sha256?: string;
}

export interface VaultPasskeyDriftedPayload {
  factor_id: string;
}

export interface VaultPasskeyStatusRecordResult {
  ok: boolean;
  key?: VaultPasskeyKeySummary;
  code?: string;
  message?: string;
}

export type VaultPasskeyChangeRegistrationPayload = PasskeyRotateRegistration;

export type VaultSettingsResult = {
  ok: boolean;
  settings: VaultSettings;
  policy: VaultSessionPolicy;
  passkey?: VaultPasskeyStatus;
  code?: string;
  message?: string;
};

/**
 * `POST /api/vault/secrets/<name>/reveal-context`. The daemon signs a `reveal` context naming the
 * secret; the sandbox renders it and displays the plaintext in-frame. The protected record
 * `envelope` is relayed alongside so the sandbox can open it (the parent only holds ciphertext).
 */
export type VaultRevealContextResult = {
  ok: boolean;
  context?: VaultSignedOperationContext;
  envelope?: VaultSealedEnvelope;
  field_type?: VaultFieldType;
  code?: string;
  message?: string;
};

export type VaultTotpCodeResult = {
  ok: boolean;
  name?: string;
  field?: string;
  record?: string;
  code?: string;
  period?: number;
  remaining_seconds?: number;
  expires_at_unix?: number;
  error_code?: string;
  message?: string;
};

type VaultSealedEnvelope = {
  ciphertext: string;
  nonce: string;
  wrap_meta: string | Record<string, unknown>;
};

export type VaultVmkResult = {
  ok: boolean;
  exists: boolean;
  wrap_meta: string | null;
};

export type VaultWebAuthnCredentialDescriptor = {
  type: 'public-key';
  id: string;
  factor_id?: string;
  transports?: AuthenticatorTransport[];
};

export type VaultWebAuthnAssertionOptions = {
  challenge: string;
  rpId: string;
  userVerification: UserVerificationRequirement;
  allowCredentials: VaultWebAuthnCredentialDescriptor[];
};

export type VaultWebAuthnRegistrationOptions = {
  ok: boolean;
  challenge_id: string;
  expires_at: string;
  rp_id: string;
  origin: string;
  requires_existing_factor?: boolean;
  webauthn: {
    rp: { name: string; id: string };
    user: { id: string; name: string; displayName: string };
    challenge: string;
    pubKeyCredParams: PublicKeyCredentialParameters[];
    authenticatorSelection: AuthenticatorSelectionCriteria;
    extensions?: AuthenticationExtensionsClientInputs;
  };
  authorization?: {
    challenge_id: string;
    expires_at: string;
    webauthn: VaultWebAuthnAssertionOptions;
  };
  code?: string;
  message?: string;
};

export type VaultWebAuthnSerializedCredential = {
  id: string;
  rawId: string;
  type: string;
  response: Record<string, unknown>;
};

export type VaultWebAuthnAuthz = {
  kind: 'webauthn';
  challenge_id: string;
  factor_id: string;
  assertion: VaultWebAuthnSerializedCredential;
};

export type VaultWebAuthnRegistrationPayload = {
  challenge_id: string;
  credential: VaultWebAuthnSerializedCredential;
  label?: string;
  authz?: VaultWebAuthnAuthz;
};

export type VaultCapabilities = {
  totp_standard?: boolean;
  totp_protected?: boolean;
  onepassword?: boolean;
  onepassword_manage?: boolean;
};

export type VaultCreatePayload = {
  name: string;
  default_field?: string;
  fields?: VaultCreateFieldPayload[];
  field_types?: Record<string, VaultFieldType>;
  protection?: 'standard' | 'protected';
  blind_box?: VaultBlindBox;
  sealed?: VaultSealedEnvelope;
  envelope?: VaultSealedEnvelope;
  description?: string;
  /** Flat tag list; skill association is folded in as `skill:<name>` tags (see lib/vaultTags). */
  tags?: string[];
  kind?: string;
  signer_kind?: string | null;
  /** Seed-phrase wallets: account #0 as this browser derived it. The server compares it with what
   *  avault derives before saving anything, and refuses with 409 `hd_address_check_failed`. */
  expected_account0?:
    | { eth: string; btc_taproot: string; solana: string }
    | { eth: string; btc_legacy: string; btc_segwit: string; btc_taproot: string; solana: string };
  /** Seed-phrase wallets: account #0 asks before every signature from the moment it is saved. */
  account0_always_ask?: boolean;
  /** Protected seed-phrase wallets: the sandbox's complete 20-row public table, sent as returned. */
  accounts?: Array<{ account: number; evm: string; bitcoin: string; bitcoin_p2pkh: string; bitcoin_p2wpkh: string; solana: string }>;
  /**
   * A Solana signing key, which avault creates: it generates the key, or imports the secret key
   * sealed in `blind_box`. Standard tier only, and sent without `public_meta`.
   */
  keypair?:
    | { curve: 'ed25519'; source: 'generate' }
    | { curve: 'ed25519'; source: 'import'; format: 'solana-cli-json' | 'base58-secret' }
    /** A seed-phrase wallet: the browser sealed the 64-byte BIP39 seed in `blind_box`. */
    | { type: 'hd-seed'; source: 'import'; format: 'raw-seed'; profile?: 'bitcoin-address-types-v1' };
  policy?: Record<string, unknown>;
  public_meta?: Record<string, unknown>;
  /** Bare skill names. Sent alongside the folded `skill:<name>` tags so skill scopes work on
   *  the pre-refactor backend (which populates vault_links from links.skills); `links.skills`
   *  is also part of the final request spec (design §5). */
  links?: { skills?: string[] };
  provision_request_id?: string;
  /** Set on the first protected secret so the daemon atomically guards single VMK init. */
  establishing_vmk?: boolean;
  /** First protected-vault setup registers the delete-authz public key in the same transaction. */
  authz_factor_registration?: VaultWebAuthnRegistrationPayload;
};

/**
 * Value-free metadata edit (`PATCH /api/vault/secrets/<name>`). At least one field must be
 * present. `description: null`/blank clears it; `tags: []` clears all tags; `policy` replaces
 * the visible fetch policy (allowed_hosts + auth) while the backend preserves internal keys
 * such as `always_ask`. Name / kind / protection / value are never editable through this path.
 */
export type VaultMetadataUpdatePayload = {
  default_field?: string;
  description?: string | null;
  tags?: string[];
  policy?: Record<string, unknown>;
  /** Ordinary standard keypairs only: may raise ask-before-signing; lowering returns 409
   *  `vault_policy_downgrade_unavailable` until the Passkey flow exists. */
  always_ask?: boolean;
};

export type VaultFieldValuePayload = {
  /** Canonical record name bound into the envelope (NAME for the default field). */
  record: string;
  blind_box?: VaultBlindBox;
  sealed?: VaultSealedEnvelope;
  expected_updated_at?: string;
};

/** One atomic commit of an edit dialog's field changes (POST /api/vault/secrets/{name}/fields).
 *  `values` use the final labels, after the optional default-field rename; nothing is stored
 *  unless all of it is. */
export type VaultFieldsBatchPayload = {
  expected_updated_at: string;
  default_field?: string;
  values?: Array<{ field: string; record: string; blind_box?: VaultBlindBox; sealed?: VaultSealedEnvelope }>;
  remove?: string[];
  field_types?: Record<string, VaultFieldType>;
};

export type VaultCreateFieldPayload = {
  name: string;
  /** Canonical record name bound into this extra field's envelope. */
  record: string;
  blind_box?: VaultBlindBox;
  sealed?: VaultSealedEnvelope;
};
