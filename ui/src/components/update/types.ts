// The update snapshot every surface reads, kept free of imports so the desktop app's
// bundled views can share the update panel without the Workbench's API client.

export type DesktopRemoteUpdatePhase =
  | 'requested'
  | 'acknowledged'
  | 'checking'
  | 'awaiting_host'
  | 'downloading'
  | 'installing'
  | 'restarting'
  | 'completed'
  | 'failed'
  | 'declined'
  | 'expired';

export type DesktopRemoteUpdateRequest = {
  request_id: string;
  target: string;
  phase: DesktopRemoteUpdatePhase;
  progress: number | null;
  error_code: string | null;
  updated_at: string;
};

export type UpdateHostAction = 'check' | 'prereleases' | 'auto_update' | 'install';

/** The receipt of a check or a setting change asked of the host's updater. */
export type UpdateControlRequest = {
  request_id: string;
  action: 'check' | 'prereleases' | 'auto_update';
  enabled: boolean | null;
  phase: 'checking' | 'completed' | 'failed' | 'expired';
  error_code: string | null;
  updated_at: string;
};

export type UpdateInstallInProgress = {
  phase: 'installing' | 'restarting';
  target: string | null;
  started_at: string;
};

export type SelfUpdateBlock = {
  code: string;
  message: string;
};

export type AutoUpdateStatusState = 'ok' | 'retrying' | 'blocked_by_free_space' | 'paused';

export type AutoUpdateStatus = {
  state: AutoUpdateStatusState;
  target_version?: string;
  count?: number;
  reason?: string;
  next_attempt_at?: number | null;
  required_bytes?: number | null;
  available_bytes?: number | null;
  path?: string | null;
  cache_hint_eligible?: boolean;
};
export type UpgradeOutcomeState =
  | 'installed_restart_pending'
  | 'installed_restart_blocked'
  | 'installed_and_running'
  | 'install_failed';

export type UpgradeOutcome = {
  state: UpgradeOutcomeState;
  installed_version: string | null;
  running_version: string | null;
};

export type PythonRequirementInstaller = 'posix' | 'powershell';

export type PythonRequirement = {
  current: string;
  minimum: string;
  installer: PythonRequirementInstaller | null;
};

export type ProgramLayerTouch = 'vault' | 'sign-in' | 'database';

export type ProgramLayerReady = {
  name: string;
  version: string;
  touches: ProgramLayerTouch[];
  changes: number;
};

export type ProgramLayerLeft = {
  version: string | null;
  why: 'failed' | 'withdrawn';
};

export type ProgramLayerChange = 'changing' | 'failed';

export type ProgramLayerStatus = {
  active: string | null;
  sealed_version: string;
  ready: ProgramLayerReady | null;
  left: ProgramLayerLeft | null;
  change?: ProgramLayerChange | null;
};

/** What `/api/version` reports (vibe/api.py `get_version_info`). */
export type UpdateSnapshot = {
  current: string;
  latest: string | null;
  has_update: boolean;
  error: string | null;
  managed_by?: 'desktop';
  /** Desktop-managed hosts: the desktop app's last completed check, relayed (vibe/desktop_update_status.py);
   *  `checking` while a check asked for from here runs. */
  phase?: 'current' | 'available' | 'disabled' | 'error' | 'checking' | null;
  desktop_version?: string | null;
  prereleases?: boolean | null;
  auto_update?: boolean | null;
  checked_at?: string | null;
  /** What this host's updater accepts from here; absent from a desktop app too old to accept any. */
  host_actions?: UpdateHostAction[];
  control_request?: UpdateControlRequest | null;
  /** An install running now (standalone Runtime from Web/CLI/auto-update, or a desktop-managed host's
   *  own local/auto install), and the restart that follows it. Absent from older Runtimes or shells. */
  install?: UpdateInstallInProgress | null;
  /** Optional standalone upgrade outcome from `/api/version` or `/api/upgrade`. Absent from older servers. */
  upgrade_result?: UpgradeOutcome | null;
  /** Why this installation cannot update itself in place (for example, Windows pip install). Absent when allowed. */
  self_update_block?: SelfUpdateBlock | null;
  /** Standalone unattended automatic-update status from `core/update_checker.py` (`UpdateState.package_status`). */
  auto_update_status?: AutoUpdateStatus | null;
  remote_install_allowed?: boolean;
  remote_request?: DesktopRemoteUpdateRequest | null;
  /** Desktop-managed hosts with program layers (`core/program_layer.py`). Absent or null where there are no layers. */
  program_layer?: ProgramLayerStatus | null;
  build?: {
    kind: 'package' | 'source';
    revision?: string;
    dirty?: boolean;
  };
};
