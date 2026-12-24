import type { AgentBackendId, WebOAuthBackend } from '../../agentBackends';

export type InstallResult = {
  ok: boolean;
  message: string;
  output: string | null;
  path?: string | null;
  job_id?: string;
  status?: 'running' | 'succeeded' | 'failed' | 'rejected';
  poll_timeout_seconds?: number;
  reason?: string | null;
  action_class?: 'operator_only';
  download_error?: DependencyDownloadError | null;
  /** Agent CLI failures: a stable recognition code (``install_failed`` when
   *  nothing matched), its localized hint, and the installer's exit status. */
  code?: string;
  hint?: string | null;
  hint_params?: Record<string, unknown>;
  exit_code?: number;
};

export type DependencyDownloadError = {
  kind: 'http' | 'dns' | 'tls' | 'timeout' | 'network' | 'permission' | 'disk' | 'io' | 'unknown';
  message: string;
  url?: string | null;
  host?: string | null;
  http_status?: number;
  retryable: boolean;
  attempts: number;
};

export type DependencyItem = {
  id: string;
  kind: 'tool' | 'runtime' | 'node';
  required: boolean | null;
  installed: boolean | null;
  version: string | null;
  latest_version?: string | null;
  has_update?: boolean;
  status: 'ready' | 'not_required' | 'missing' | 'upgrade_required' | 'unsupported' | 'error' | 'unknown';
  readiness?: 'ready' | 'not_required' | 'not_ready';
  action_class?: 'none' | 'repairable' | 'operator_only';
  reason?: string | null;
  release_state?: 'published' | 'unavailable' | null;
  download_error?: DependencyDownloadError | null;
  inspection_error?: { kind: string; message: string } | null;
  /** avault only: the binary cannot read the Vault key until the user authorizes it once. */
  authorization_required?: boolean;
  /** Model Hub engine only: its own update channel (docs/plans/model-hub-engine-channel.md, section 5).
   *  Releases are full build tags (`model-hub-engine-v8.0.63-2`). `latest_version` and `has_update`
   *  above serve repair only; an update is offered from `available_release` and `update_state`. */
  active_release?: string | null;
  default_release?: string | null;
  available_release?: string | null;
  min_avibe_version?: string | null;
  auto_update?: boolean;
  update_state?: EngineUpdateState;
  update_reason?: string | null;
  last_checked_at?: string | null;
  last_result?: string | null;
  operation_id?: string | null;
};

/**
 * The receipt of one engine check or update. A started operation is not an applied change: the
 * outcome is the final `status` and `update_state`. `error` without a `job_id` means the request
 * was refused before any work began (no controller, another operation running, a manifest override).
 */
export type EngineOperationReceipt = {
  ok: boolean;
  error?: string;
  job_id?: string;
  operation_id?: string;
  kind?: 'check' | 'update';
  status?: 'running' | 'succeeded' | 'failed';
  update_state?: EngineUpdateState;
  update_reason?: string | null;
};

export type EngineUpdateState =
  | 'idle' | 'recovering' | 'checking' | 'up_to_date' | 'available' | 'requires_avibe_update'
  | 'updating' | 'deferred' | 'applied' | 'rolling_back' | 'rolled_back' | 'withdrawing' | 'blocked'
  | 'failed' | 'offline' | 'uncommissioned' | 'opted_out' | 'unavailable' | 'rejected'
  | 'waiting_for_controller';

/** avault's one-time macOS Keychain authorization (see vibe/avault_authorization.py). */
export type AvaultAuthorizationAttempt = {
  id: string;
  state: 'running' | 'succeeded' | 'failed';
  reason?: string | null;
  detail?: string;
  started_at: string;
  finished_at?: string;
};

export type AvaultAuthorizationStatus = {
  ok: boolean;
  required: boolean;
  detected_at: string | null;
  attempt: AvaultAuthorizationAttempt | null;
  login_session_state?: MacOSLoginSessionStatus['state'];
};

export type SystemCredentialsHealth = {
  state: 'ok' | 'needs_mac_approval' | 'needs_reentry';
  affected_platforms: string[];
};

export type MacOSLoginSessionStatus = {
  ok: boolean;
  state: 'healthy' | 'stale_login_session' | 'no_gui_session' | 'outside_gui_session' | 'unknown' | 'not_applicable';
};

export type DependenciesResult = {
  ok: boolean;
  deps: DependencyItem[];
  login_session_state?: MacOSLoginSessionStatus['state'];
  reconciling?: boolean;
  reconciling_dependencies?: string[];
};
export type DependencyReadOptions = { ids?: readonly string[]; signal?: AbortSignal };

export type BackendConnectionState = {
  ok: boolean;
  backend: AgentBackendId;
  installed: boolean;
  /** Independent executable evidence; built-in backends do not have a CLI. */
  cli_status?: CliStatus | null;
  enabled: boolean;
  // external: launch capability only; the native backend owns authentication.
  auth: 'subscription' | 'api_key' | 'agent_platform' | 'external' | 'none' | 'unknown';
  application: 'applied' | 'draining' | 'failed' | 'stopped' | 'unknown';
  ready: boolean;
  entry_eligible: boolean;
  /** Which credential owner supplies this backend; omitted responses remain direct-compatible. */
  supply_mode?: 'direct' | 'hub';
  permission_required?: boolean;
  message?: string;
};

export type CliStatus = 'unknown' | 'ok' | 'missing' | 'broken';
export type CliDetectionResult = {
  found: boolean;
  path: string | null;
  status: CliStatus;
  version?: string | null;
  reason?: string | null;
  /** The lifecycle projection shares this exact health observation. */
  runtime?: BackendRuntimeInfo;
};

export type BackendRuntimeInfo = {
  ok: boolean;
  name?: string;
  enabled?: boolean;
  auto_update?: boolean | null;
  auto_update_supported?: boolean;
  cli_path?: string;
  resolved_path?: string | null;
  installed?: boolean;
  status?: CliStatus;
  reason?: string | null;
  current_version?: string | null;
  latest_version?: string | null;
  has_update?: boolean;
  managed_by?: 'desktop';
  supports_restart?: boolean;
  process_status?: 'running' | 'stopped' | 'unknown';
  error?: string;
};

export type BackendRestartResult = {
  ok: boolean;
  message: string;
  apply_on_next_start?: boolean;
};

export type CodexAuthMode = 'oauth' | 'api_key';

// Mirrors Codex CLI's ``cli_auth_credentials_store`` setting. ``auto`` is
// Codex's documented default and is treated as keyring-preferred — when
// the live store is not ``file`` the on-disk ``auth.json`` may not be
// the source of truth, so the UI must not interpret ``has_api_key=false``
// as "no key configured" in that case.
export type CodexCredentialsStore = 'file' | 'keyring' | 'auto' | (string & {});

export type ActiveAuthMode = 'oauth' | 'api_key' | 'none';

// Identity decoded from the ChatGPT JWT inside ``~/.codex/auth.json``.
// All fields are best-effort — the OAuth bundle may carry partial
// claims, in which case the panel renders only what's present.
export type CodexChatGptAccount = {
  email: string | null;
  name: string | null;
  plan_type: string | null;
  organizations: Array<{
    id: string | null;
    title: string | null;
    role: string | null;
    is_default: boolean;
  }> | null;
};

export type CodexAuthState = {
  ok: boolean;
  auth_mode: CodexAuthMode;
  // What the running Codex CLI is actually using at launch — separate
  // from ``auth_mode`` which is the user's saved intent. Lets the UI
  // surface "Currently active: …" so the two-radio choice is no longer
  // ambiguous about which mode is live.
  active_auth_mode: ActiveAuthMode;
  has_api_key: boolean;
  api_key_length: number;
  // Server-masked preview (e.g. ``sk-proj-•••••••••H8mN``). Used to
  // pre-fill the API Key input so the page reflects the saved state
  // instead of looking empty. Plaintext keys never leave the server.
  api_key_masked: string | null;
  base_url: string | null;
  has_chatgpt_tokens: boolean;
  chatgpt_account?: CodexChatGptAccount | null;
  credentials_store: CodexCredentialsStore;
  file_store_active: boolean;
  // True when Codex is in keyring-preferred mode and disk shows no
  // key/tokens — the live auth may live in the OS keychain (we cannot
  // portably read it). UI must not claim "no key configured" in that
  // case; it should prompt the user to choose a mode (saving will pin
  // file storage so subsequent reads work).
  auth_mode_uncertain?: boolean;
  message?: string;
};

export type CodexAuthPayload = {
  auth_mode: CodexAuthMode;
  api_key?: string | null;
  base_url?: string | null;
};

// Non-fatal warning the server attached to a config-mutation response.
// Used today for "we cleared a custom relay pointer because OAuth tokens
// won't validate against your custom base_url"; new codes can be added
// without touching the type.
export type BackendNotice = {
  code: string;
  provider_id?: string;
  base_url?: string;
  detail?: string;
};

export type CodexAuthSaveResult = CodexAuthState & {
  restart?: BackendRestartResult;
  notices?: BackendNotice[];
  error?: string;
  reauth_channel?: 'hub';
};

export type ClaudeAuthMode = 'oauth' | 'api_key';
export type ClaudeCredentialType = 'api_key' | 'auth_token';

// Claude Code reads ``~/.claude/settings.json`` at launch and its ``env``
// block wins over inherited process env. avibe therefore writes
// API-key auth into that file directly; ``v2config`` only appears for
// legacy installs that have not yet been migrated by the next save.
export type ClaudeApiKeySource = 'v2config' | 'settings_json' | null;

export type ClaudeAuthState = {
  ok: boolean;
  auth_mode: ClaudeAuthMode;
  // Legacy field; native authentication is not inferred by this inventory.
  active_auth_mode: ActiveAuthMode;
  auth_managed_by?: 'claude';
  auth_mode_uncertain?: boolean;
  oauth_store_state?: 'present' | 'absent' | 'unknown';
  can_remove_oauth_credentials?: boolean;
  has_api_key: boolean;
  api_key_length: number;
  api_key_masked: string | null;
  api_key_source?: ClaudeApiKeySource;
  // Inspectable native material only, not a signed-in or effective-auth claim.
  has_oauth_credentials: boolean;
  base_url: string | null;
  settings_path: string | null;
  settings_exists: boolean;
  settings_env_has_key: boolean;
  settings_env_key_length: number;
  settings_env_key_var: 'ANTHROPIC_API_KEY' | 'ANTHROPIC_AUTH_TOKEN' | null;
  credential_type: ClaudeCredentialType | null;
  settings_env_base_url: string | null;
  settings_conflict: boolean;
  message?: string;
};

export type ClaudeAuthPayload = {
  auth_mode: ClaudeAuthMode;
  api_key?: string | null;
  credential_type?: ClaudeCredentialType;
  base_url?: string | null;
};

export type ClaudeAuthSaveResult = ClaudeAuthState & {
  restart?: BackendRestartResult;
  partial?: boolean;
  warning?: string;
  detail?: string;
  error?: string;
  reauth_channel?: 'hub';
};

export type AntigravityAuthMode =
  | 'oauth-personal'
  | 'oauth-business'
  | 'gemini-api-key'
  | 'agent-platform';

export type AntigravityAuthState = {
  ok: boolean;
  auth_mode: AntigravityAuthMode | null;
  active_auth_mode?: ActiveAuthMode | AntigravityAuthMode;
  auth_mode_uncertain?: boolean;
  authenticated: boolean;
  credentials_present: boolean;
  catalog_available: boolean;
  cli_installed: boolean;
  cli_version: string | null;
  has_api_key: boolean;
  api_key_masked: string | null;
  base_url: string | null;
  gcp_project: string | null;
  gcp_location: string | null;
  adc_present: boolean;
  adc_command: string | null;
  error?: string | null;
  message?: string;
};

export type AntigravityAuthPayload = {
  auth_mode: AntigravityAuthMode;
  api_key?: string | null;
  base_url?: string | null;
  gcp_project?: string | null;
  gcp_location?: string | null;
};

export type AntigravityAuthSaveResult = AntigravityAuthState & {
  restart?: BackendRestartResult;
  notices?: BackendNotice[];
  partial?: boolean;
  warning?: string;
  detail?: string;
  reauth_channel?: 'hub';
};

// One entry in the OpenCode provider grid. The full catalog is built
// dynamically on the server by merging ``/provider`` + ``/provider/auth``
// + ``/config/providers`` — there is **no** hard-coded list in the UI.
// ``local`` is inferred from the absence of network auth methods (Ollama,
// LM Studio); the page renders its own "Local" badge for those rows.
export type OAuthWebState =
  | 'starting'
  | 'awaiting_code'
  | 'verifying'
  | 'success'
  | 'failed'
  | 'cancelled';

export type OAuthWebStartResult = {
  ok: boolean;
  // This operation committed authorization, independently of runtime apply.
  authorization_completed?: boolean;
  flow_id?: string;
  backend?: WebOAuthBackend;
  state?: OAuthWebState;
  url?: string | null;
  device_code?: string | null;
  awaiting_code?: boolean;
  callback_kind?: 'code' | 'device' | 'redirect' | null;
  terminal_command?: string | null;
  instructions?: string | null;
  error?: string;
  detail?: string;
  reauth_channel?: 'hub';
};

export type OAuthWebStatus = {
  ok: boolean;
  authorization_completed?: boolean;
  flow_id?: string;
  backend?: WebOAuthBackend;
  state?: OAuthWebState;
  url?: string | null;
  device_code?: string | null;
  awaiting_code?: boolean;
  callback_kind?: 'code' | 'device' | 'redirect' | null;
  terminal_command?: string | null;
  instructions?: string | null;
  error?: string | null;
  reauth_channel?: 'hub';
};

export type OAuthWebMutationResult = {
  ok: boolean;
  error?: string;
  detail?: string;
  reauth_channel?: 'hub';
  notices?: BackendNotice[];
  restart?: BackendRestartResult;
  // ``partial: true`` rides on ``ok: true`` when the V2Config side of
  // the operation succeeded but the CLI subprocess (``codex logout`` /
  // ``claude auth logout``) reported a non-zero exit. The caller should
  // show a warning rather than a green success — credentials may still
  // be on disk. Pairs with ``warning`` (machine-readable code) and
  // ``detail`` (human-readable excerpt).
  partial?: boolean;
  warning?: string;
};

export type BackendAuthTestResult = {
  ok: boolean;
  duration_ms?: number;
  excerpt?: string;
  exit_code?: number;
  error?: string;
  detail?: string;
  reauth_channel?: 'hub';
  authenticated?: boolean;
  catalog_available?: boolean;
  inference_verified?: boolean;
  models?: string[];
};

export type OpencodeProvider = {
  id: string;
  name: string;
  description: string;
  configured: boolean;
  // ``configured`` means usable (including keyless local custom providers).
  // ``has_auth`` means there is an auth.json or legacy opencode.json key entry
  // that the UI can safely offer to remove.
  has_auth?: boolean;
  oauth_available: boolean;
  local: boolean;
  custom?: boolean;
  adapter?: 'openai-compatible' | 'anthropic-compatible' | string | null;
  models: string[];
  model_entries?: {
    id: string;
    user_managed: boolean;
    reasoning_efforts?: string[];
  }[];
  // Optional ``baseURL`` override persisted in opencode.json. Surfaced so
  // the Settings page can pre-populate the Base URL input with the last
  // saved value instead of starting empty on every reload.
  base_url?: string | null;
  // Server-masked preview of the api-type credential stored in
  // ``~/.local/share/opencode/auth.json`` (e.g. ``sk-proj-•••H8mN``).
  // ``null``/missing when the provider uses OAuth or hasn't been
  // configured yet. Mirrors Claude / Codex's ``api_key_masked`` so the
  // user can see at a glance which providers have a stored key without
  // having to expand each card.
  api_key_masked?: string | null;
  // ``api`` / ``oauth`` / null — the auth type currently stored for the
  // provider. OpenCode's ``auth.json`` only carries ONE entry per
  // provider at a time, so this is also the type that will be used at
  // launch. Lets the UI badge dual-mode providers (e.g. openai) with
  // which source is live, instead of leaving the user guessing.
  active_auth_type?: 'api' | 'oauth' | string | null;
};

export type OpencodeCustomProviderPayload = {
  provider_id: string;
  name: string;
  adapter: 'openai-compatible' | 'anthropic-compatible';
  base_url: string;
  api_key?: string;
};

export type OpencodeProviderListResult = {
  ok: boolean;
  message?: string;
  providers?: OpencodeProvider[];
  default_provider?: string;
  // True when ``opencode.json`` has ``permission: "allow"`` — the
  // setting that lets OpenCode skip the interactive tool-call approval
  // prompt avibe can't reply to. The Settings page hides the
  // "Allow tool calls" affordance when this is already true.
  permission_allowed?: boolean;
};

export type OpencodeOptionsResult = {
  ok: boolean;
  data?: {
    models?: { providers?: unknown[] };
    reasoning_options?: Record<string, { value: string; label: string }[]>;
    [key: string]: unknown;
  };
};

export type OpencodeMutationResult = {
  ok: boolean;
  restart?: BackendRestartResult;
  message?: string;
  error?: string;
  detail?: string;
  reauth_channel?: 'hub';
  default_provider?: string;
  provider_id?: string;
  model_id?: string;
  catalog_refresh?: {
    ok: boolean;
    message?: string;
    catalog?: OpencodeProviderListResult | null;
  };
};

// GET /api/models/bots (branch feat/bot-supply contract).
export type ModelBotState = 'ok' | 'waiting' | 'interrupted' | 'none';

export type ModelBotSourceRef = {
  id: string;
  display_name: string;
};

export type ModelBotStatus = {
  handle: string;
  model: string | null;
  reasoning_effort: string | null;
  state: ModelBotState;
  retry_at: string | null;
  reason: string | null;
  action_source: ModelBotSourceRef | null;
  current_source: ModelBotSourceRef | null;
  usual: boolean | null;
};

export type ModelBotsReadResult =
  | { available: true; bots: ModelBotStatus[] }
  | { available: false };

// GET /api/models/balance contract.
export type BalanceAccountKind = 'relay' | 'direct';
export type BalanceReadState = 'ok' | 'stale' | 'error';
export type BalanceBasis = 'balance' | 'key_limit' | 'plan';
export type BalanceLimitPeriod = '5h' | '1d' | '7d' | '30d' | 'total' | (string & {});

export type BalanceEntry = {
  currency: string;
  amount: number;
  topped_up: number | null;
  granted: number | null;
  daily_fall: number | null;
  days_left: number | null;
  state: BalanceReadState;
  fetched_at: string | null;
  source_ids: string[];
};

export type BalanceLimit = {
  period: BalanceLimitPeriod;
  limit: number | null;
  used: number;
  remaining: number | null;
  used_pct: number | null;
  resets_at: string | null;
};

export type BalanceSource = {
  source_id: string;
  display_name: string;
  vendor: string;
  state: BalanceReadState;
  error_key: string | null;
  fetched_at: string | null;
  basis: BalanceBasis | null;
  limits: BalanceLimit[];
  expires_at: string | null;
  expiry_known: boolean;
  today_spend: number | null;
  month_spend: number | null;
  currency: string | null;
};

export type BalanceAccount = {
  id: string;
  kind: BalanceAccountKind;
  host: string | null;
  display_name: string | null;
  state: BalanceReadState;
  error_key: string | null;
  fetched_at: string | null;
  balances: BalanceEntry[];
  sources: BalanceSource[];
};

export type BalanceSummary = {
  refresh_interval_seconds: number;
  accounts: BalanceAccount[];
  unsupported: string[];
  pending: string[];
};

export type ModelBalanceReadResult =
  | { available: true; balance: BalanceSummary }
  | { available: false };
