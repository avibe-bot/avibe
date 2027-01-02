import type { PythonRequirement, UpdateSnapshot } from '../../../components/update/types';
import type { DockDoc } from '../../../context/dockDoc';
import type {
  ScopeKind,
  ScopeRoutingSettings,
  ScopeSettingsChange,
  ScopeSettingsSnapshot,
} from '../../scopeSettingsPatch';

export type {
  ScopeKind,
  ScopeRoutingSettings,
  ScopeSettingsChange,
  ScopeSettingsSnapshot,
};

export type StorageSlimState =
  | 'reclaimable'
  | 'low-disk-blocked'
  | 'running-online'
  | 'compacting'
  | 'healthy';

export type StorageSlimBreakdownId =
  | 'thinking_signatures'
  | 'compact_backfill'
  | 'legacy_indexes'
  | 'freelist_pages';

export interface StorageSlimBreakdownItem {
  id: StorageSlimBreakdownId | string;
  bytes: number;
  count: number;
}

export interface StorageSlimOnlineJob {
  status: 'idle' | 'running' | 'cancelling' | 'completed' | 'cancelled' | 'failed';
  job_id: string | null;
  stage:
    | 'initializing'
    | 'thinking_signatures'
    | 'cache_baselines'
    | 'skill_catalogs'
    | 'vault_audit_snapshots'
    | 'vault_audit'
    | 'incremental_vacuum'
    | 'completed'
    | 'done'
    | null;
  batches_done: number;
  batches_total: number;
  percent: number;
  freed_bytes: number;
  started_at: string | null;
  finished_at: string | null;
  error: string | null;
}

export interface StorageSlimCompactJob {
  status: 'idle' | 'scheduled' | 'running' | 'succeeded' | 'failed';
  job_id: string | null;
  stage: 'scheduled' | 'running' | 'stopping' | 'compacting' | 'restarting' | 'done' | 'failed' | null;
  before_bytes: number | null;
  after_bytes: number | null;
  freed_bytes: number | null;
  auto_vacuum_after: 'NONE' | 'INCREMENTAL' | 'FULL' | null;
  duration_seconds: number | null;
  finished_at: string | null;
  error: string | null;
}

export interface StorageSlimAutoInfo {
  enabled: boolean;
  last_run_at: string | null;
  last_freed_bytes: number | null;
  last_status: 'ok' | 'skipped' | 'error' | null;
}

export interface StorageSlimStatusResponse {
  ok: boolean;
  state: StorageSlimState;
  db_bytes: number;
  wal_bytes: number;
  freelist_bytes: number;
  auto_vacuum: 'NONE' | 'INCREMENTAL' | 'FULL';
  reclaimable_bytes: number;
  estimated_after_bytes: number;
  active_percent: number;
  disk_free_bytes: number | null;
  disk_required_bytes: number;
  disk_sufficient: boolean;
  disk_shortfall_bytes: number;
  running_agents_count: number;
  breakdown: StorageSlimBreakdownItem[];
  online_job: StorageSlimOnlineJob;
  compact_job: StorageSlimCompactJob;
  auto_slim: StorageSlimAutoInfo;
  scanned_at: string | null;
}

export interface StorageSlimOnlineActionResult {
  ok: boolean;
  code?: string;
  error?: string;
  online_job?: StorageSlimOnlineJob;
}

export interface StorageSlimCompactActionResult {
  ok: boolean;
  code?: string;
  error?: string;
  restart?: unknown;
  compact_job?: StorageSlimCompactJob;
  disk_free_bytes?: number | null;
  disk_required_bytes?: number;
  disk_shortfall_bytes?: number;
}

// The workbench Dock API response shape ({ ok, dock, builtins? }); the Dock
// document type itself lives with the DockProvider that owns reconciliation.
export type DockResponse = { ok: boolean; dock: DockDoc; builtins?: string[] };
export type ScopeSettingsRow = ScopeSettingsSnapshot & {
  enabled: boolean;
  show_message_types: string[];
  custom_cwd: string | null;
  routing: ScopeRoutingSettings;
  require_mention?: boolean | null;
  require_bind?: boolean | null;
  display_name?: string;
  is_admin?: boolean;
  bound_at?: string;
};

export type ScopeSettingsPatchRequest = ScopeSettingsChange & {
  platform: string;
  scope: ScopeKind;
  id: string;
  thread_id?: string;
  /** Ask the server to default a newly created group/topic to the main Bot when enabled by the Owner in Web. */
  default_bot_on_enable?: boolean;
};
export type ScopeSettingsPatchResult = {
  ok: boolean;
  platform: string;
  scope: ScopeKind;
  id: string;
  thread_id?: string;
  /** The scope's stored row, in the shape the settings reads return it. */
  settings: ScopeSettingsRow;
  /** After a routing change: whether the scope's current session keeps another
   *  Agent until a new session starts there; null when that is unknown. */
  needs_new_session?: boolean | null;
};

// Global workbench toggles persisted server-side in state_meta. Currently just
// the background-work banner switch (spec req 2); read by ChatPage (to gate the
// banner) and the Harness page (the toggle card).
export type WorkbenchPrefs = {
  ok?: boolean;
  background_work_banner_enabled: boolean;
  /** Whether a new Web Session starts with fast mode on: the last choice made in a model picker. */
  fast_mode_default?: boolean;
};

/** A Session's processing tier: ``fast`` asks its turns for the vendor's fast tier; null is standard. */
export type SessionSpeed = 'fast' | null;

// One backend's *global* instructions file, surfaced by the Global Prompts
// editor. ``backend`` is an agent backend id (claude / opencode / codex).
export type GlobalPromptFile = {
  backend: string;
  path: string;
  filename: string;
  content: string;
  exists: boolean;
  /** True when the file exists but couldn't be decoded as UTF-8; the editor
   *  then warns and refuses to overwrite it with an empty draft. */
  read_error: boolean;
};

export type TunnelQualitySnapshot = {
  schema_version: 1 | 2;
  state: 'healthy' | 'degraded' | 'recovering' | 'unknown';
  grade: 'good' | 'fair' | 'poor' | 'critical' | 'unknown';
  sampled_at: string;
  protocol: 'quic' | 'http2' | 'unknown';
  transport?: {
    configured: 'auto' | 'quic' | 'http2';
    effective: 'quic' | 'http2' | 'unknown';
  };
  connector_count: number;
  ha_connections: number;
  rtt_ms: { min: number; median: number; max: number } | null;
  baseline_median_rtt_ms: number | null;
  edge_locations: string[];
  window_seconds: number;
  request_errors_per_minute: number;
  packet_loss_per_minute: number;
  request_path?: {
    source: 'synthetic_local';
    status: 'healthy' | 'degraded' | 'unavailable' | 'insufficient';
    confidence: 'low' | 'medium' | 'high';
    window_seconds: number;
    sample_count: number;
    success_count: number;
    latency_ms: { p50: number; p95: number; p99: number; max: number } | null;
    failure_rate: number;
    slow_request_rate: {
      over_500_ms: number;
      over_1000_ms: number;
      over_2000_ms: number;
    };
    baseline_p95_ms: number | null;
  } | null;
  recovery: {
    state: 'idle' | 'evaluating' | 'draining' | 'cooldown';
    last_attempt_at: string | null;
    last_trigger: 'availability' | 'latency' | 'tail_latency' | 'errors' | 'manual' | null;
    last_result: 'improved' | 'no_improvement' | 'failed' | null;
    previous_median_rtt_ms: number | null;
    result_median_rtt_ms: number | null;
    previous_protocol?: 'quic' | 'http2' | null;
    result_protocol?: 'quic' | 'http2' | null;
    previous_p95_ms?: number | null;
    result_p95_ms?: number | null;
    previous_p99_ms?: number | null;
    result_p99_ms?: number | null;
    next_attempt_at: string | null;
    attempt_count_window: number;
  };
};

export type CloudflareEdgeLocation = {
  colo: string;
  location?: string;
  country?: string;
};

export type TunnelNetworkPath = {
  schema_version: 1;
  provider: 'Cloudflare';
  asn: 13335;
  sampled_at: string;
  locations_pending: boolean;
  client_access: 'local' | 'remote';
  client_ingress: CloudflareEdgeLocation | null;
  connector: {
    locations: Array<CloudflareEdgeLocation & { id: string }>;
    edge_ips: string[];
  };
  route: {
    assessment: 'same_metro' | 'same_country' | 'cross_country' | 'unknown';
  };
};

export type RemoteAccessStatus = {
  ok: boolean;
  enabled: boolean;
  paired: boolean;
  running: boolean;
  public_url?: string;
  pid_state?: string;
  /** Any tracked connector slot (`active`/`candidate`/`draining`); only `'stopped'` confirms gone. */
  connector_presence?: 'running' | 'unknown' | 'stopped';
  /** It once worked here and cannot start again by itself; off and on again on this computer helps. */
  local_reconnect_available?: boolean;
  transport_protocol?: 'auto' | 'quic' | 'http2';
  settings?: RemoteAccessSettings;
  tunnel_quality?: TunnelQualitySnapshot;
  network_path?: TunnelNetworkPath;
  /** The instance's direct ingress, as `vibe/direct_lifecycle.py` projects it (no address or key). */
  direct?: {
    enabled: boolean;
    state: string;
    reason: string;
    certificate_not_after?: string | null;
    transport_running?: boolean;
    direct_access_allowed?: boolean | null;
  };
  error?: string;
  optimization_started?: boolean;
  retry_at?: string | null;
  retry_after_seconds?: number;
  pending_pairing?: {
    phase: 'prepared' | 'redeemed' | 'applied' | 'revoked' | 'retirement_pending' | 'invalid';
    can_resume: boolean;
  } | null;
};

export type RemoteAccessSettings = {
  transport_protocol: 'auto' | 'quic' | 'http2';
  auto_recovery: boolean;
  optimization_profile: 'stable' | 'balanced' | 'low_latency';
  edge_ip_version: 'auto' | '4' | '6';
  edge_bind_address: string;
};

export type TunnelNetworkInterface = {
  id: string;
  name: string;
  address: string;
  ip_version: '4' | '6';
};

export type TunnelConnectivityDiagnostics = {
  ok: boolean;
  sampled_at: string;
  effective_protocol: 'quic' | 'http2' | 'unknown';
  dns: { status: 'available' | 'unavailable' | 'unknown' };
  quic: { status: 'available' | 'unavailable' | 'unknown'; source: string };
  http2: { status: 'available' | 'unavailable' | 'unknown'; source: string };
  cloudflared_version?: string | null;
  error?: string;
};


export type LogEntry = {
  timestamp: string;
  level: string;
  logger: string;
  message: string;
  source: string;
};

export type LogSource = {
  key: string;
  filename: string;
  path: string;
  exists: boolean;
  total: number;
  logs?: LogEntry[];
};

/** The update snapshot `/api/version` reports, shared with the update panel (components/update/types.ts). */
export type VersionInfo = UpdateSnapshot;

/** `request_id` when a desktop app takes the request; `snapshot` when a standalone Runtime answers at once. */
export type UpdateControlResult =
  | { ok: true; request_id?: string; snapshot?: VersionInfo }
  // A standalone Runtime's own check that failed still says what it knows, with `error` in the snapshot.
  | { ok: false; error: string; snapshot?: VersionInfo };

export type ProgramUpdateResult =
  | { ok: true; restart?: unknown }
  | { ok: false; error: string };


export type DesktopRemoteUpdateErrorCode =
  | 'not_desktop_managed'
  | 'no_update_available'
  | 'update_in_progress'
  | 'desktop_shell_reconnecting'
  | 'desktop_shell_unavailable'
  | 'confirmation_required';

export type DesktopRemoteUpdateResult =
  | { ok: true; request_id: string; delivery: 'prompt' | 'install' }
  | UpdateConfirmationRequired
  | {
      ok: false;
      error: Exclude<DesktopRemoteUpdateErrorCode, 'confirmation_required'>;
      message?: string;
      upgrade_result?: UpdateSnapshot['upgrade_result'];
    };

export type UpdateInterruptionCounts = {
  agents: number;
  watches: number;
  tasks: number;
  total: number;
  unknown: boolean;
};

export type UpdateConfirmationRequired = {
  ok: false;
  error: 'confirmation_required';
  counts: UpdateInterruptionCounts;
};

export type UpgradeResult = UpdateConfirmationRequired | {
  ok: boolean;
  message: string;
  output: string | null;
  activation_notice?: string | null;
  restarting: boolean;
  upgrade_result?: UpdateSnapshot['upgrade_result'];
  install_failure?: string | null;
  python_requirement?: PythonRequirement | null;
  code?: string;
  error?: never;
};

export type WebPushNormalDeliveryOwner = {
  policy?: string;
  disposition?: string | null;
  reason?: string;
};

export type WebPushNormalDeliveryRecent = {
  at?: string;
  message_id?: string | null;
  session_id?: string | null;
  owners?: Record<string, WebPushNormalDeliveryOwner>;
  disposition?: string | null;
};

/** Normal-path authorization evaluation shared by the test/status surface. */
export type WebPushNormalDelivery = {
  user_key?: string;
  policy?: string;
  authorized?: boolean | null;
  disposition?: string | null;
  reason?: string;
  revision_state?: string;
  recent_deliveries?: WebPushNormalDeliveryRecent[];
};

export type WebPushStatus = {
  ok: boolean;
  configured: boolean;
  public_key: string;
  subscription_count: number;
  current_subscription_enabled?: boolean;
  current_subscription_repairable?: boolean;
  /**
   * Binding this Avibe to an account stopped this subscription, and the page is open on the
   * computer that runs it: it may be taken back with `binding_repair`. Not enabled, and not a
   * choice of "off".
   */
  current_subscription_binding_retired?: boolean;
  normal_delivery?: WebPushNormalDelivery;
};

/**
 * Why a subscription is posted, when it is more than keeping an existing one in step.
 * `explicit_enable`: the person pressed the switch just now. `binding_repair`: the page, open in
 * the foreground on the computer that runs Avibe, takes back the subscription binding stopped;
 * never together with a background rotation. Neither on a retry whose origin is not known.
 */
export type WebPushSubscribeIntent = 'explicit_enable' | 'binding_repair';

export type WebPushStatusPayload = {
  endpoint?: string;
  subscription?: PushSubscriptionJSON;
  device_id?: string;
  device_label?: string;
  previous_endpoints?: string[];
};

export type WebPushSubscriptionResult = {
  ok: boolean;
  accepted: boolean;
  subscription: {
    id: string;
    user_key: string;
    endpoint: string;
    enabled: boolean;
    device_id?: string | null;
    user_agent?: string | null;
    device_label?: string | null;
  } | null;
};

export type WebPushTestResult = {
  ok: boolean;
  sent?: number;
  failed?: number;
  error?: string;
  normal_delivery?: WebPushNormalDelivery;
};

export interface PlatformConnectedAccount {
  platform: string;
  workspace_name?: string;
  workspace_id?: string;
  bot_name?: string;
  bot_username?: string;
  bot_id?: string;
  verified_at: string;
}

export interface PlatformConnectedAccountEntry {
  connected_account?: PlatformConnectedAccount;
}

export interface PlatformConnectedAccountsResponse {
  platforms?: Record<string, PlatformConnectedAccountEntry>;
}
