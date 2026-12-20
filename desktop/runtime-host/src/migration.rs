//! Controlled take-over from a command-line (script) Avibe install to Avibe
//! Desktop's built-in Runtime, with pre-checks and full rollback.
//!
//! Taking over a live script-installed home is strictly opt-in (offered once on
//! first adoption over an external `Presence::Unmanaged` service, and reachable
//! again later from Settings). Every pre-check runs *before* stopping anything:
//! if the script kernel is newer than the bundled Runtime, if the database
//! revision is ahead, or if the stable script launcher cannot be verified, the
//! take-over refuses with zero state changes. If any live step fails after
//! stopping starts, rollback restores the script service, its macOS login item
//! (if it was enabled), and Desktop's `#5882` external-adoption fence.

use std::collections::{BTreeMap, HashSet};
use std::fs::{self, File};
use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::Arc;
use std::time::{Duration, SystemTime};

use async_trait::async_trait;
use chrono::{DateTime, Utc};
use semver::Version;
use serde::{Deserialize, Serialize};
use tempfile::NamedTempFile;
use tokio::time::{sleep, Instant};

use crate::bootstrap::{BootstrapTrigger, DiscardStatus, ExternalFenceToken, RuntimeHost};
use crate::bootstrap_log::BootstrapLog;
use crate::health::Presence;
use crate::instance_client::instance_update::pep440_key;
use crate::launcher::{
    apply_clean_external_env, current_avibe_home, normalize_home_path, vibe_executable_candidates, UV_TOOL_BIN_DIR_ENV,
    VIBE_PATH_ENV,
};
use crate::login_path::{login_shell_path, LoginPath};
use crate::origin::LoopbackOrigin;
use crate::status::{BootstrapPhase, BootstrapStatus};

/// Sibling file under Desktop's local application data directory
/// (`~/Library/Application Support/bot.avibe.desktop/desktop-migration.json` on
/// macOS) that records per-home offer dismissal and completed migration metadata.
pub const MIGRATION_STATE_FILE_NAME: &str = "desktop-migration.json";

/// Persisted schema version for [`MigrationStateFile`]. Files with a higher
/// version are never overwritten.
pub const MIGRATION_STATE_SCHEMA_VERSION: u32 = 1;

/// How long take-over waits for `service.lock` release and `/ready` `Absent`
/// after stopping the script service.
pub const DEFAULT_RELEASE_WAIT_TIMEOUT: Duration = Duration::from_secs(30);

/// How long rollback waits for the restarted script service to answer
/// `Presence::Unmanaged` again.
pub const DEFAULT_ROLLBACK_READY_TIMEOUT: Duration = Duration::from_secs(45);

/// Poll cadence for release and rollback readiness waits.
pub const DEFAULT_MIGRATION_POLL_INTERVAL: Duration = Duration::from_millis(200);

const MAX_METADATA_BYTES: u64 = 64 * 1024;
const MAX_SHEBANG_BYTES: u64 = 4 * 1024;
const MAX_RECEIPT_BYTES: u64 = 128 * 1024;
const MAX_LAUNCHER_COPY_BYTES: u64 = 16 * 1024 * 1024;
const MAX_DIAGNOSTIC_CHARS: usize = 160;
const DESKTOP_RUNTIME_MARKER_NAME: &str = ".avibe-runtime.json";
const AUTOSTART_PLIST_NAME: &str = "bot.avibe.autostart.plist";
#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

/// One home's persisted migration / offer record inside `desktop-migration.json`.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct HomeMigrationRecord {
    #[serde(default)]
    pub offer_dismissed: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub migrated_at: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub original_launcher: Option<PathBuf>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub launcher_backup_path: Option<PathBuf>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub autostart_was_on: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub updated_at: Option<String>,
}

/// Persisted shape of `desktop-migration.json`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct MigrationStateFile {
    pub schema_version: u32,
    #[serde(default)]
    pub homes: BTreeMap<String, HomeMigrationRecord>,
}

/// Atomic per-home persistence for `desktop-migration.json`.
#[derive(Debug, Clone)]
pub struct MigrationStore {
    path: PathBuf,
}

impl MigrationStore {
    pub fn new(path: PathBuf) -> Self {
        Self { path }
    }

    pub fn path(&self) -> &Path {
        &self.path
    }

    pub fn load_for_home(&self, avibe_home: &Path) -> Option<HomeMigrationRecord> {
        let key = home_key(avibe_home)?;
        let file = self.read_file().ok().flatten()?;
        if file.schema_version != MIGRATION_STATE_SCHEMA_VERSION {
            return None;
        }
        file.homes.get(&key).cloned()
    }

    /// Whether the first-open offer should prompt for `avibe_home`.
    pub fn should_prompt_for_home(&self, avibe_home: &Path) -> bool {
        match self.load_for_home(avibe_home) {
            Some(record) => !record.offer_dismissed && record.migrated_at.is_none(),
            None => true,
        }
    }

    pub fn dismiss_offer(&self, avibe_home: &Path) -> bool {
        self.update_home(avibe_home, |record| {
            record.offer_dismissed = true;
        })
    }

    pub fn record_completed(
        &self,
        avibe_home: &Path,
        original_launcher: PathBuf,
        launcher_backup_path: Option<PathBuf>,
        autostart_was_on: bool,
    ) -> bool {
        let now = DateTime::<Utc>::from(SystemTime::now())
            .format("%Y-%m-%dT%H:%M:%SZ")
            .to_string();
        self.update_home(avibe_home, |record| {
            record.offer_dismissed = true;
            record.migrated_at = Some(now);
            record.original_launcher = Some(original_launcher);
            record.launcher_backup_path = launcher_backup_path;
            record.autostart_was_on = Some(autostart_was_on);
        })
    }

    fn update_home(&self, avibe_home: &Path, mutate: impl FnOnce(&mut HomeMigrationRecord)) -> bool {
        let Some(key) = home_key(avibe_home) else {
            return false;
        };
        let mut file = match self.read_file() {
            Ok(Some(existing)) if existing.schema_version > MIGRATION_STATE_SCHEMA_VERSION => {
                // Never overwrite a newer schema written by a newer Desktop release.
                return false;
            }
            Ok(Some(existing)) if existing.schema_version == MIGRATION_STATE_SCHEMA_VERSION => existing,
            Ok(Some(_)) | Ok(None) => MigrationStateFile {
                schema_version: MIGRATION_STATE_SCHEMA_VERSION,
                homes: BTreeMap::new(),
            },
            Err(_) => return false,
        };
        let entry = file.homes.entry(key).or_default();
        mutate(entry);
        entry.updated_at = Some(
            DateTime::<Utc>::from(SystemTime::now())
                .format("%Y-%m-%dT%H:%M:%SZ")
                .to_string(),
        );
        self.write_file(&file).is_ok()
    }

    fn read_file(&self) -> Result<Option<MigrationStateFile>, std::io::Error> {
        let bytes = match fs::read(&self.path) {
            Ok(bytes) => bytes,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(None),
            Err(error) => return Err(error),
        };
        match serde_json::from_slice::<MigrationStateFile>(&bytes) {
            Ok(file) => Ok(Some(file)),
            Err(_) => {
                if let Ok(value) = serde_json::from_slice::<serde_json::Value>(&bytes) {
                    if let Some(version) = value.get("schema_version").and_then(|v| v.as_u64()) {
                        if version > MIGRATION_STATE_SCHEMA_VERSION as u64 {
                            return Ok(Some(MigrationStateFile {
                                schema_version: u32::try_from(version).unwrap_or(u32::MAX),
                                homes: BTreeMap::new(),
                            }));
                        }
                    }
                }
                Ok(None)
            }
        }
    }

    fn write_file(&self, file: &MigrationStateFile) -> Result<(), std::io::Error> {
        if let Some(parent) = self.path.parent() {
            fs::create_dir_all(parent)?;
        }
        let parent = self.path.parent().unwrap_or_else(|| Path::new("."));
        let mut temp = NamedTempFile::new_in(parent)?;
        let encoded = serde_json::to_vec_pretty(file).map_err(std::io::Error::other)?;
        use std::io::Write as _;
        temp.write_all(&encoded)?;
        temp.write_all(b"\n")?;
        temp.as_file().sync_all()?;
        temp.persist(&self.path).map_err(|err| err.error)?;
        Ok(())
    }
}

fn home_key(avibe_home: &Path) -> Option<String> {
    normalize_home_path(avibe_home).map(|path| path.to_string_lossy().into_owned())
}

/// Converts a Desktop SemVer string (`3.2.15` or `3.2.15-rc.5`) or already-PEP-440
/// string (`3.2.15rc5`) into canonical PEP 440 so it can be ordered by
/// [`pep440_key`]. Rejects build metadata or non-canonical pre-release strings.
pub fn normalize_to_pep440(raw: &str) -> Option<String> {
    let trimmed = raw.trim().strip_prefix('v').unwrap_or(raw.trim());
    if trimmed.is_empty() || trimmed.contains('+') {
        return None;
    }
    if pep440_key(trimmed).is_some() {
        return Some(trimmed.to_owned());
    }
    let parsed = Version::parse(trimmed).ok()?;
    if !parsed.build.is_empty() {
        return None;
    }
    let core = format!("{}.{}.{}", parsed.major, parsed.minor, parsed.patch);
    if parsed.pre.is_empty() {
        return Some(core);
    }
    let pre = parsed.pre.as_str();
    let rc = pre.strip_prefix("rc.")?;
    if rc.is_empty() || !rc.bytes().all(|b| b.is_ascii_digit()) || (rc.len() > 1 && rc.starts_with('0')) {
        return None;
    }
    Some(format!("{core}rc{rc}"))
}

/// Result of comparing the running script Runtime version against Desktop's
/// bundled Runtime version.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum VersionCompatibility {
    Compatible,
    ScriptNewer {
        app_version: String,
        runtime_version: String,
    },
    Unparseable,
}

/// Orders `script_current` against `bundled_version` via [`pep440_key`]
/// (never lexicographical string comparison).
pub fn compare_script_vs_bundled_version(script_current: &str, bundled_version: &str) -> VersionCompatibility {
    let (Some(script_pep), Some(bundled_pep)) = (
        normalize_to_pep440(script_current),
        normalize_to_pep440(bundled_version),
    ) else {
        return VersionCompatibility::Unparseable;
    };
    let (Some(script_key), Some(bundled_key)) = (pep440_key(&script_pep), pep440_key(&bundled_pep)) else {
        return VersionCompatibility::Unparseable;
    };
    if script_key > bundled_key {
        VersionCompatibility::ScriptNewer {
            app_version: bundled_version.trim().to_owned(),
            runtime_version: script_current.trim().to_owned(),
        }
    } else {
        VersionCompatibility::Compatible
    }
}

/// Result of the read-only SQLite / Alembic database revision pre-check.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DatabaseRevisionCheck {
    Compatible,
    Ahead,
    Unavailable,
}

/// Why a candidate script launcher could not be verified for take-over.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum LauncherVerificationError {
    MultipleInstalls,
    LauncherUnverified,
    WindowsShimUnresolved,
    SourceCheckout,
    LauncherMissing,
}

impl LauncherVerificationError {
    pub const fn as_code(self) -> &'static str {
        match self {
            Self::MultipleInstalls => "multiple_installs",
            Self::LauncherUnverified => "launcher_unverified",
            Self::WindowsShimUnresolved => "windows_shim_unresolved",
            Self::SourceCheckout => "source_checkout",
            Self::LauncherMissing => "launcher_missing",
        }
    }
}

/// Typed progress code emitted during take-over (UI maps code -> localized copy).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TakeoverProgressStep {
    Checking,
    Stopping,
    Starting,
    UpdatingCli,
    RollingBack,
}

/// Exact internal step where a take-over failed.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TakeoverStep {
    Precheck,
    AutostartOff,
    StopScript,
    WaitRelease,
    StartBundled,
    BundledReady,
    InstallTrampoline,
}

impl TakeoverStep {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Precheck => "precheck",
            Self::AutostartOff => "autostart_off",
            Self::StopScript => "stop_script",
            Self::WaitRelease => "wait_release",
            Self::StartBundled => "start_bundled",
            Self::BundledReady => "bundled_ready",
            Self::InstallTrampoline => "install_trampoline",
        }
    }
}

/// Typed terminal result of a take-over run. Contains codes and bounded
/// sanitized diagnostics only — never display prose.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "code", rename_all = "snake_case")]
pub enum TakeoverOutcome {
    Succeeded {
        origin: String,
        launcher: String,
    },
    RefusedNewerRuntime {
        app_version: String,
        runtime_version: String,
    },
    RefusedDatabaseAhead,
    RefusedUnverifiedLauncher {
        reason: String,
    },
    FailedRestored {
        failed_step: TakeoverStep,
        #[serde(skip_serializing_if = "Option::is_none")]
        detail: Option<String>,
    },
    FailedRestoreIncomplete {
        failed_step: TakeoverStep,
        #[serde(skip_serializing_if = "Option::is_none")]
        detail: Option<String>,
    },
}

/// Typed status payload returned by `desktop_migration_status` to the Workbench.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct TakeoverOfferStatus {
    pub eligible: bool,
    pub should_prompt: bool,
    pub in_progress: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub app_version: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub runtime_version: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub refusal_code: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub last_outcome: Option<TakeoverOutcome>,
}

/// Result of running one clean-env external script CLI verb.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ExternalVerbResult {
    pub ok: bool,
    pub detail: Option<String>,
}

impl ExternalVerbResult {
    pub fn ok() -> Self {
        Self { ok: true, detail: None }
    }

    pub fn err(detail: impl Into<Option<String>>) -> Self {
        Self {
            ok: false,
            detail: detail.into(),
        }
    }
}

/// Outcome of the bundled Runtime start step during take-over.
#[derive(Debug, Clone)]
pub enum BundledStartResult {
    Ready {
        status: BootstrapStatus,
        runtime_id: Option<String>,
    },
    Failed {
        step: TakeoverStep,
        detail: Option<String>,
    },
}

/// Timing knobs for take-over waits (kept small in unit tests via paused time).
#[derive(Debug, Clone, Copy)]
pub struct TakeoverTimeouts {
    pub release_timeout: Duration,
    pub rollback_ready_timeout: Duration,
    pub poll_interval: Duration,
}

impl Default for TakeoverTimeouts {
    fn default() -> Self {
        Self {
            release_timeout: DEFAULT_RELEASE_WAIT_TIMEOUT,
            rollback_ready_timeout: DEFAULT_ROLLBACK_READY_TIMEOUT,
            poll_interval: DEFAULT_MIGRATION_POLL_INTERVAL,
        }
    }
}

/// Side-effect boundary for [`run_takeover`], injectable for step-by-step fault
/// injection in tests and implemented against [`RuntimeHost`] in production.
#[async_trait]
pub trait TakeoverOps: Send + Sync {
    fn origin(&self) -> LoopbackOrigin;
    fn avibe_home(&self) -> Option<PathBuf>;
    fn bundled_runtime_version(&self) -> Option<String>;
    async fn fetch_script_runtime_version(&self) -> Option<String>;
    async fn check_database_revision(&self) -> DatabaseRevisionCheck;
    async fn resolve_verified_script_launcher(&self) -> Result<PathBuf, LauncherVerificationError>;

    async fn autostart_enabled(&self) -> bool;
    async fn autostart_off(&self, launcher: &Path) -> ExternalVerbResult;
    async fn autostart_on(&self, launcher: &Path) -> ExternalVerbResult;
    async fn stop_script(&self, launcher: &Path) -> ExternalVerbResult;
    async fn start_script(&self, launcher: &Path) -> ExternalVerbResult;

    async fn is_service_lock_held(&self) -> bool;
    async fn probe_presence(&self) -> Presence;

    fn clear_external_fence(&self) -> Option<ExternalFenceToken>;
    fn restore_external_fence(&self, token: ExternalFenceToken);

    async fn start_bundled(&self) -> BundledStartResult;
    async fn stop_bundled_for_rollback(&self);

    /// Seam for PR 2 (trampoline installation + backup). Returns optional
    /// backup path on success. PR 1 leaves this as a no-op returning `Ok(None)`.
    async fn install_trampoline(&self, _launcher: &Path) -> Result<Option<PathBuf>, Option<String>> {
        Ok(None)
    }

    /// Seam for PR 2 rollback if trampoline installation failed partially.
    async fn restore_trampoline_backup(&self, _launcher: &Path, _backup: Option<&Path>) {}
}

/// Executes the take-over state machine once, with pre-checks before any
/// mutation and full rollback on failure at any live step.
///
/// Consent rule: tapping Accept in the offer dialog IS consent to interrupt
/// running work once; this engine never blocks on running Turns.
pub async fn run_takeover<O: TakeoverOps>(
    ops: &O,
    store: Option<&MigrationStore>,
    log: &BootstrapLog,
    timeouts: TakeoverTimeouts,
    on_progress: impl Fn(TakeoverProgressStep) + Send + Sync,
) -> (TakeoverOutcome, Option<BootstrapStatus>) {
    on_progress(TakeoverProgressStep::Checking);
    let origin = ops.origin();
    let avibe_home = ops.avibe_home();

    // 1. Pre-check: verify stable script launcher BEFORE touching anything.
    let launcher = match ops.resolve_verified_script_launcher().await {
        Ok(path) => path,
        Err(err) => {
            log.record(
                "migration.precheck",
                &[
                    ("outcome", "refused_unverified_launcher".into()),
                    ("reason", err.as_code().into()),
                ],
            );
            return (
                TakeoverOutcome::RefusedUnverifiedLauncher {
                    reason: err.as_code().to_owned(),
                },
                None,
            );
        }
    };

    // 2. Pre-check: compare script version vs bundled version via pep440_key.
    let bundled_version = ops.bundled_runtime_version();
    let script_version = ops.fetch_script_runtime_version().await;
    if let (Some(script_ver), Some(bundled_ver)) = (script_version.as_deref(), bundled_version.as_deref()) {
        if let VersionCompatibility::ScriptNewer {
            app_version,
            runtime_version,
        } = compare_script_vs_bundled_version(script_ver, bundled_ver)
        {
            log.record(
                "migration.precheck",
                &[
                    ("outcome", "refused_newer_runtime".into()),
                    ("app", app_version.clone()),
                    ("runtime", runtime_version.clone()),
                ],
            );
            return (
                TakeoverOutcome::RefusedNewerRuntime {
                    app_version,
                    runtime_version,
                },
                None,
            );
        }
    }

    // 3. Pre-check: read-only SQLite / Alembic revision compatibility.
    if ops.check_database_revision().await == DatabaseRevisionCheck::Ahead {
        log.record("migration.precheck", &[("outcome", "refused_database_ahead".into())]);
        return (TakeoverOutcome::RefusedDatabaseAhead, None);
    }

    log.record("migration.precheck", &[("outcome", "ok".into())]);

    // 4. Disable macOS CLI login autostart if it was on (remembering state for rollback).
    on_progress(TakeoverProgressStep::Stopping);
    let autostart_was_on = ops.autostart_enabled().await;
    if autostart_was_on {
        let off = ops.autostart_off(&launcher).await;
        if !off.ok {
            log.record(
                "migration.step",
                &[("step", "autostart_off".into()), ("outcome", "failed".into())],
            );
            log.record(
                "migration.rollback",
                &[
                    ("step", "autostart_off".into()),
                    ("outcome", "restored".into()),
                    ("autostart_restored", "true".into()),
                ],
            );
            return (
                TakeoverOutcome::FailedRestored {
                    failed_step: TakeoverStep::AutostartOff,
                    detail: off.detail,
                },
                None,
            );
        }
        log.record(
            "migration.step",
            &[("step", "autostart_off".into()), ("outcome", "ok".into())],
        );
    }

    // 5. Stop the script service through its own stable launcher (clean env).
    let stop_result = ops.stop_script(&launcher).await;
    if !stop_result.ok {
        log.record(
            "migration.step",
            &[("step", "stop_script".into()), ("outcome", "failed".into())],
        );
        let outcome = rollback(
            ops,
            &launcher,
            autostart_was_on,
            None,
            false,
            TakeoverStep::StopScript,
            stop_result.detail,
            timeouts,
            log,
            &on_progress,
        )
        .await;
        return (outcome, None);
    }
    log.record(
        "migration.step",
        &[("step", "stop_script".into()), ("outcome", "ok".into())],
    );

    // 6. Wait for service.lock release and /ready Absent.
    if !wait_for_release(ops, timeouts).await {
        log.record(
            "migration.step",
            &[("step", "wait_release".into()), ("outcome", "failed".into())],
        );
        let outcome = rollback(
            ops,
            &launcher,
            autostart_was_on,
            None,
            false,
            TakeoverStep::WaitRelease,
            None,
            timeouts,
            log,
            &on_progress,
        )
        .await;
        return (outcome, None);
    }
    log.record(
        "migration.step",
        &[("step", "wait_release".into()), ("outcome", "ok".into())],
    );

    // 7. Clear the #5882 external fence and start the built-in Runtime on the same home.
    on_progress(TakeoverProgressStep::Starting);
    let fence_token = ops.clear_external_fence();
    let (ready_status, runtime_id) = match ops.start_bundled().await {
        BundledStartResult::Ready { status, runtime_id } => {
            log.record(
                "migration.step",
                &[("step", "start_bundled".into()), ("outcome", "ok".into())],
            );
            (status, runtime_id)
        }
        BundledStartResult::Failed { step, detail } => {
            log.record(
                "migration.step",
                &[("step", step.as_str().into()), ("outcome", "failed".into())],
            );
            let outcome = rollback(
                ops,
                &launcher,
                autostart_was_on,
                fence_token,
                true,
                step,
                detail,
                timeouts,
                log,
                &on_progress,
            )
            .await;
            return (outcome, None);
        }
    };

    // 8. Trampoline hook (no-op in PR 1; wired in PR 2).
    on_progress(TakeoverProgressStep::UpdatingCli);
    let backup_path = match ops.install_trampoline(&launcher).await {
        Ok(backup) => {
            log.record(
                "migration.step",
                &[("step", "install_trampoline".into()), ("outcome", "ok".into())],
            );
            backup
        }
        Err(detail) => {
            log.record(
                "migration.step",
                &[("step", "install_trampoline".into()), ("outcome", "failed".into())],
            );
            ops.restore_trampoline_backup(&launcher, None).await;
            let outcome = rollback(
                ops,
                &launcher,
                autostart_was_on,
                fence_token,
                true,
                TakeoverStep::InstallTrampoline,
                detail,
                timeouts,
                log,
                &on_progress,
            )
            .await;
            return (outcome, None);
        }
    };

    // 9. Persist per-home completion record and log observable milestone.
    if let (Some(store), Some(home)) = (store, avibe_home.as_deref()) {
        let _ = store.record_completed(home, launcher.clone(), backup_path, autostart_was_on);
    }
    log.record(
        "migration.completed",
        &[
            ("launcher", launcher.to_string_lossy().into_owned()),
            ("runtime_id", runtime_id.unwrap_or_else(|| "none".into())),
        ],
    );

    let ready_origin = if ready_status.origin.is_empty() {
        origin.as_str().to_owned()
    } else {
        ready_status.origin.clone()
    };
    (
        TakeoverOutcome::Succeeded {
            origin: ready_origin,
            launcher: launcher.to_string_lossy().into_owned(),
        },
        Some(ready_status),
    )
}

#[allow(clippy::too_many_arguments)]
async fn rollback<O: TakeoverOps>(
    ops: &O,
    launcher: &Path,
    autostart_was_on: bool,
    fence_token: Option<ExternalFenceToken>,
    stop_bundled: bool,
    failed_step: TakeoverStep,
    detail: Option<String>,
    timeouts: TakeoverTimeouts,
    log: &BootstrapLog,
    on_progress: &(impl Fn(TakeoverProgressStep) + Send + Sync),
) -> TakeoverOutcome {
    on_progress(TakeoverProgressStep::RollingBack);

    if stop_bundled {
        ops.stop_bundled_for_rollback().await;
        let _ = wait_for_release(ops, timeouts).await;
    }
    if let Some(token) = fence_token {
        ops.restore_external_fence(token);
    }

    // Ensure the script service is running again (if stop failed before killing
    // it, it may already be serving Presence::Unmanaged).
    let already_serving = ops.probe_presence().await == Presence::Unmanaged;
    let service_restored = if already_serving {
        true
    } else {
        let started = ops.start_script(launcher).await;
        started.ok && wait_for_unmanaged_ready(ops, timeouts).await
    };

    let autostart_restored = if autostart_was_on {
        ops.autostart_on(launcher).await.ok
    } else {
        true
    };

    let restored = service_restored && autostart_restored;
    log.record(
        "migration.rollback",
        &[
            ("step", failed_step.as_str().into()),
            ("outcome", if restored { "restored" } else { "incomplete" }.into()),
            ("autostart_restored", autostart_restored.to_string()),
        ],
    );

    if restored {
        TakeoverOutcome::FailedRestored { failed_step, detail }
    } else {
        TakeoverOutcome::FailedRestoreIncomplete { failed_step, detail }
    }
}

async fn wait_for_release<O: TakeoverOps>(ops: &O, timeouts: TakeoverTimeouts) -> bool {
    let deadline = Instant::now() + timeouts.release_timeout;
    loop {
        let lock_held = ops.is_service_lock_held().await;
        let presence = ops.probe_presence().await;
        if !lock_held && presence == Presence::Absent {
            return true;
        }
        let now = Instant::now();
        if now >= deadline {
            return false;
        }
        sleep(timeouts.poll_interval.min(deadline - now)).await;
    }
}

async fn wait_for_unmanaged_ready<O: TakeoverOps>(ops: &O, timeouts: TakeoverTimeouts) -> bool {
    let deadline = Instant::now() + timeouts.rollback_ready_timeout;
    loop {
        if ops.probe_presence().await == Presence::Unmanaged {
            return true;
        }
        let now = Instant::now();
        if now >= deadline {
            return false;
        }
        sleep(timeouts.poll_interval.min(deadline - now)).await;
    }
}

/// Production [`TakeoverOps`] backed by a real [`RuntimeHost`].
pub struct HostTakeoverOps {
    host: Arc<RuntimeHost>,
    origin: LoopbackOrigin,
    avibe_home: Option<PathBuf>,
    http: reqwest::Client,
}

impl HostTakeoverOps {
    pub fn new(
        host: Arc<RuntimeHost>,
        origin: LoopbackOrigin,
        avibe_home: Option<PathBuf>,
    ) -> Result<Self, reqwest::Error> {
        let http = reqwest::Client::builder()
            .timeout(Duration::from_secs(5))
            .redirect(reqwest::redirect::Policy::none())
            .no_proxy()
            .build()?;
        Ok(Self {
            host,
            origin,
            avibe_home,
            http,
        })
    }

    fn effective_home(&self) -> Option<PathBuf> {
        self.avibe_home.clone().or_else(current_avibe_home)
    }
}

#[async_trait]
impl TakeoverOps for HostTakeoverOps {
    fn origin(&self) -> LoopbackOrigin {
        self.origin.clone()
    }

    fn avibe_home(&self) -> Option<PathBuf> {
        self.effective_home()
    }

    fn bundled_runtime_version(&self) -> Option<String> {
        self.host.bundled_runtime_version()
    }

    async fn fetch_script_runtime_version(&self) -> Option<String> {
        let url = format!("{}/api/version", self.origin.as_str().trim_end_matches('/'));
        let response = self.http.get(url).send().await.ok()?;
        if !response.status().is_success() {
            return None;
        }
        let body: serde_json::Value = response.json().await.ok()?;
        body.get("current").and_then(|v| v.as_str()).map(str::to_owned)
    }

    async fn check_database_revision(&self) -> DatabaseRevisionCheck {
        let Some(home) = self.effective_home() else {
            return DatabaseRevisionCheck::Unavailable;
        };
        self.host.check_bundled_database_compatibility(&home).await
    }

    async fn resolve_verified_script_launcher(&self) -> Result<PathBuf, LauncherVerificationError> {
        let Some(avibe_home) = self.effective_home() else {
            return Err(LauncherVerificationError::LauncherMissing);
        };
        let private_install_root = self.host.private_install_root().unwrap_or_default();
        tokio::task::spawn_blocking(move || {
            let login_path = match login_shell_path() {
                LoginPath::Resolved(path) => Some(path),
                LoginPath::Inherited(_) => std::env::var_os("PATH"),
            };
            let home_dir = user_home_dir();
            let candidates = vibe_executable_candidates(
                std::env::var_os(VIBE_PATH_ENV).as_deref(),
                login_path.as_deref(),
                std::env::var_os(UV_TOOL_BIN_DIR_ENV).as_deref(),
                home_dir.as_deref(),
                std::env::var_os("APPDATA").as_deref().map(Path::new),
            );
            let autostart_plist = macos_autostart_plist_path(home_dir.as_deref());
            let ctx = ScriptLauncherDiscoveryContext {
                avibe_home,
                private_install_root,
                autostart_plist,
                candidate_launchers: candidates,
                is_windows: cfg!(windows),
            };
            discover_verified_script_launcher(&ctx)
        })
        .await
        .unwrap_or(Err(LauncherVerificationError::LauncherUnverified))
    }

    async fn autostart_enabled(&self) -> bool {
        #[cfg(target_os = "macos")]
        {
            macos_autostart_plist_path(user_home_dir().as_deref())
                .is_some_and(|plist| fs::symlink_metadata(&plist).is_ok())
        }
        #[cfg(not(target_os = "macos"))]
        {
            false
        }
    }

    async fn autostart_off(&self, launcher: &Path) -> ExternalVerbResult {
        run_external_cli_verb(launcher.to_path_buf(), &["autostart", "off"], false).await
    }

    async fn autostart_on(&self, launcher: &Path) -> ExternalVerbResult {
        run_external_cli_verb(launcher.to_path_buf(), &["autostart", "on"], false).await
    }

    async fn stop_script(&self, launcher: &Path) -> ExternalVerbResult {
        run_external_cli_verb(launcher.to_path_buf(), &["stop"], false).await
    }

    async fn start_script(&self, launcher: &Path) -> ExternalVerbResult {
        run_external_cli_verb(launcher.to_path_buf(), &["start", "--no-open-browser"], true).await
    }

    async fn is_service_lock_held(&self) -> bool {
        let Some(home) = self.effective_home() else {
            return false;
        };
        let lock_path = home.join("runtime").join("service.lock");
        tokio::task::spawn_blocking(move || is_file_exclusively_locked(&lock_path))
            .await
            .unwrap_or(false)
    }

    async fn probe_presence(&self) -> Presence {
        self.host.probe_origin_presence(&self.origin).await
    }

    fn clear_external_fence(&self) -> Option<ExternalFenceToken> {
        self.host.take_external_fence_for_takeover()
    }

    fn restore_external_fence(&self, token: ExternalFenceToken) {
        self.host.restore_external_fence(token);
    }

    async fn start_bundled(&self) -> BundledStartResult {
        let status = self.host.bootstrap(&DiscardStatus, BootstrapTrigger::Launch).await;
        if status.phase == BootstrapPhase::Ready && self.host.has_owned_runtime() {
            BundledStartResult::Ready {
                status,
                runtime_id: self.host.owned_runtime_id(),
            }
        } else {
            let step = if self.host.has_launched() {
                TakeoverStep::BundledReady
            } else {
                TakeoverStep::StartBundled
            };
            BundledStartResult::Failed { step, detail: None }
        }
    }

    async fn stop_bundled_for_rollback(&self) {
        if self.host.has_owned_runtime() {
            let _ = self.host.stop_owned_runtime().await;
        }
    }
}

/// Runs one external script CLI verb with a strictly clean environment (every
/// `AVIBE_DESKTOP_*`, `VIBE_SHOW_RUNTIME_NODE_BIN`, and `PYTHON*` removed;
/// never sets `AVIBE_DESKTOP_SHELL=1`).
async fn run_external_cli_verb(
    launcher: PathBuf,
    args: &'static [&'static str],
    use_login_path: bool,
) -> ExternalVerbResult {
    tokio::task::spawn_blocking(move || {
        let mut command = Command::new(&launcher);
        apply_clean_external_env(&mut command, std::env::vars_os());
        if use_login_path {
            if let LoginPath::Resolved(path) = login_shell_path() {
                command.env("PATH", path);
            }
        }
        command
            .args(args)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::piped());
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            command.creation_flags(CREATE_NO_WINDOW);
        }
        match command.output() {
            Ok(output) if output.status.success() => ExternalVerbResult::ok(),
            Ok(output) => ExternalVerbResult::err(sanitize_diagnostic_line(&output.stderr)),
            Err(_) => ExternalVerbResult::err(None),
        }
    })
    .await
    .unwrap_or_else(|_| ExternalVerbResult::err(None))
}

/// Evaluates whether the current external adoption is eligible for take-over
/// without modifying any state.
pub async fn inspect_offer_status<O: TakeoverOps>(
    ops: &O,
    store: Option<&MigrationStore>,
    has_external_adoption: bool,
    in_progress: bool,
    last_outcome: Option<TakeoverOutcome>,
) -> TakeoverOfferStatus {
    if !has_external_adoption {
        return TakeoverOfferStatus {
            eligible: false,
            should_prompt: false,
            in_progress,
            app_version: ops.bundled_runtime_version(),
            runtime_version: None,
            refusal_code: None,
            last_outcome,
        };
    }

    let avibe_home = ops.avibe_home();
    let should_prompt = avibe_home
        .as_deref()
        .is_some_and(|home| store.is_none_or(|s| s.should_prompt_for_home(home)));
    let app_version = ops.bundled_runtime_version();
    let runtime_version = ops.fetch_script_runtime_version().await;

    let refusal_code =
        if let (Some(script_ver), Some(bundled_ver)) = (runtime_version.as_deref(), app_version.as_deref()) {
            match compare_script_vs_bundled_version(script_ver, bundled_ver) {
                VersionCompatibility::ScriptNewer { .. } => Some("newer_runtime".to_owned()),
                _ => None,
            }
        } else {
            None
        };

    TakeoverOfferStatus {
        eligible: true,
        should_prompt,
        in_progress,
        app_version,
        runtime_version,
        refusal_code,
        last_outcome,
    }
}

/// Extracts a bounded, sanitized diagnostic line from a failed CLI verb's
/// stderr: strips ANSI escapes, control chars, file paths, and token-like
/// secrets so raw credentials or local paths never reach the UI.
pub fn sanitize_diagnostic_line(stderr: &[u8]) -> Option<String> {
    let text = String::from_utf8_lossy(stderr);
    let stripped = strip_ansi_sequences(&text);
    let last_line = stripped
        .lines()
        .rev()
        .map(str::trim)
        .find(|line| !line.is_empty() && !line.starts_with('{'))?;

    let mut tokens = Vec::new();
    for raw_token in last_line.split_whitespace() {
        if looks_like_secret_or_path(raw_token) {
            continue;
        }
        let cleaned: String = raw_token.chars().filter(|c| !c.is_control()).collect();
        if !cleaned.is_empty() {
            tokens.push(cleaned);
        }
    }
    let joined = tokens.join(" ");
    let trimmed = joined.trim();
    if trimmed.is_empty() {
        return None;
    }
    let bounded: String = trimmed.chars().take(MAX_DIAGNOSTIC_CHARS).collect();
    Some(bounded)
}

fn strip_ansi_sequences(input: &str) -> String {
    let mut out = String::with_capacity(input.len());
    let mut chars = input.chars().peekable();
    while let Some(ch) = chars.next() {
        if ch == '\x1b' && chars.peek() == Some(&'[') {
            chars.next();
            for next in chars.by_ref() {
                if ('@'..='~').contains(&next) {
                    break;
                }
            }
            continue;
        }
        out.push(ch);
    }
    out
}

fn looks_like_secret_or_path(token: &str) -> bool {
    let trimmed = token.trim_matches(|c: char| matches!(c, '"' | '\'' | ',' | ';' | '(' | ')' | '[' | ']' | '`'));
    if trimmed.starts_with('/')
        || trimmed.starts_with("~/")
        || (trimmed.len() >= 3 && trimmed.as_bytes()[1] == b':' && matches!(trimmed.as_bytes()[2], b'\\' | b'/'))
        || trimmed.contains(":\\")
    {
        return true;
    }
    let lower = trimmed.to_ascii_lowercase();
    if lower.starts_with("sk-")
        || lower.starts_with("ghp_")
        || lower.starts_with("gho_")
        || lower.starts_with("xoxb-")
        || lower.starts_with("bearer")
        || lower.contains("token=")
        || lower.contains("secret=")
        || lower.contains("password=")
    {
        return true;
    }
    trimmed.len() >= 32 && trimmed.bytes().all(|b| b.is_ascii_hexdigit())
}

/// Inputs for verifying the stable script launcher on an Avibe home.
pub struct ScriptLauncherDiscoveryContext {
    pub avibe_home: PathBuf,
    pub private_install_root: PathBuf,
    pub autostart_plist: Option<PathBuf>,
    pub candidate_launchers: Vec<PathBuf>,
    pub is_windows: bool,
}

#[derive(Debug, Clone)]
struct VerifiedLauncher {
    stable_path: PathBuf,
    install_identity: PathBuf,
}

enum CandidateOutcome {
    Verified(VerifiedLauncher),
    SourceCheckout,
    WindowsShimUnresolved,
    Unverified,
    NotAvibe,
}

/// Discovers and strictly verifies the single stable script launcher for an
/// Avibe home. Rejects Desktop's own `trees.noindex`/`.avibe-runtime.json`,
/// source checkouts, multiple distinct installs, unresolved Windows shims, and
/// missing launchers.
pub fn discover_verified_script_launcher(
    ctx: &ScriptLauncherDiscoveryContext,
) -> Result<PathBuf, LauncherVerificationError> {
    let generations_root = ctx.avibe_home.join("runtime").join("install-generations");
    let valid_generations = discover_valid_generations(&generations_root);

    let plist_launcher = ctx
        .autostart_plist
        .as_deref()
        .filter(|p| fs::symlink_metadata(p).is_ok())
        .and_then(parse_autostart_plist_launcher);

    let mut ordered_candidates: Vec<PathBuf> = Vec::new();
    let mut seen_keys: HashSet<String> = HashSet::new();
    let mut push = |candidate: PathBuf| {
        if !candidate.is_absolute() {
            return;
        }
        let key = launcher_dedup_key(&candidate, ctx.is_windows);
        if seen_keys.insert(key) {
            ordered_candidates.push(candidate);
        }
    };
    if let Some(plist) = plist_launcher.clone() {
        push(plist);
    }
    for candidate in &ctx.candidate_launchers {
        push(candidate.clone());
    }

    let mut verified: Vec<VerifiedLauncher> = Vec::new();
    let mut saw_source_checkout = false;
    let mut saw_windows_shim_unresolved = false;
    let mut saw_unverified = false;

    for candidate in &ordered_candidates {
        match verify_candidate_launcher(
            candidate,
            &generations_root,
            &valid_generations,
            &ctx.private_install_root,
            ctx.is_windows,
        ) {
            CandidateOutcome::Verified(found) => verified.push(found),
            CandidateOutcome::SourceCheckout => saw_source_checkout = true,
            CandidateOutcome::WindowsShimUnresolved => saw_windows_shim_unresolved = true,
            CandidateOutcome::Unverified => saw_unverified = true,
            CandidateOutcome::NotAvibe => {}
        }
    }

    let distinct_identities: HashSet<&Path> = verified.iter().map(|v| v.install_identity.as_path()).collect();
    if distinct_identities.len() > 1 {
        return Err(LauncherVerificationError::MultipleInstalls);
    }

    if let Some(chosen) = verified.first() {
        return Ok(chosen.stable_path.clone());
    }
    if saw_source_checkout {
        return Err(LauncherVerificationError::SourceCheckout);
    }
    if saw_windows_shim_unresolved {
        return Err(LauncherVerificationError::WindowsShimUnresolved);
    }
    if saw_unverified {
        return Err(LauncherVerificationError::LauncherUnverified);
    }
    Err(LauncherVerificationError::LauncherMissing)
}

fn launcher_dedup_key(path: &Path, is_windows: bool) -> String {
    let normalized = match (path.parent(), path.file_name()) {
        (Some(parent), Some(name)) => fs::canonicalize(parent)
            .unwrap_or_else(|_| parent.to_path_buf())
            .join(name),
        _ => path.to_path_buf(),
    };
    let text = normalized.to_string_lossy();
    if is_windows {
        text.to_ascii_lowercase()
    } else {
        text.into_owned()
    }
}

#[derive(Debug, Clone)]
struct ValidGeneration {
    dir: PathBuf,
    export_names: Vec<String>,
}

fn discover_valid_generations(generations_root: &Path) -> Vec<ValidGeneration> {
    let Ok(canonical_root) = fs::canonicalize(generations_root) else {
        return Vec::new();
    };
    let Ok(entries) = fs::read_dir(&canonical_root) else {
        return Vec::new();
    };
    let mut found = Vec::new();
    for entry in entries.flatten() {
        let gen_dir = entry.path();
        if !gen_dir.is_dir() {
            continue;
        }
        let Ok(canonical_gen) = fs::canonicalize(&gen_dir) else {
            continue;
        };
        if canonical_gen.parent() != Some(canonical_root.as_path()) {
            continue;
        }
        if let Some(export_names) = parse_valid_generation(&canonical_gen) {
            found.push(ValidGeneration {
                dir: canonical_gen,
                export_names,
            });
        }
    }
    found
}

fn parse_valid_generation(generation: &Path) -> Option<Vec<String>> {
    let mut envs = Vec::new();
    for layout in ["tools", "uv/tools"] {
        for pkg in ["avibe-os", "vibe-remote"] {
            let env_dir = generation.join(layout).join(pkg);
            if env_dir.is_dir() {
                envs.push((env_dir, pkg));
            }
        }
    }
    if envs.len() != 1 {
        return None;
    }
    let (env_dir, pkg_name) = envs.pop()?;
    if fs::canonicalize(&env_dir).ok().as_deref() != Some(env_dir.as_path()) {
        return None;
    }
    let pyvenv_meta = fs::symlink_metadata(env_dir.join("pyvenv.cfg")).ok()?;
    let receipt_path = env_dir.join("uv-receipt.toml");
    let receipt_meta = fs::symlink_metadata(&receipt_path).ok()?;
    if !pyvenv_meta.is_file() || pyvenv_meta.file_type().is_symlink() || receipt_meta.file_type().is_symlink() {
        return None;
    }
    let receipt = read_bounded_utf8(&receipt_path, MAX_RECEIPT_BYTES)?;
    parse_uv_receipt_exports(&receipt, pkg_name, generation)
}

fn parse_uv_receipt_exports(receipt: &str, expected_package: &str, generation: &Path) -> Option<Vec<String>> {
    if !receipt.contains("[tool]") {
        return None;
    }
    let lower_pkg = expected_package.to_ascii_lowercase();
    let has_requirement = receipt.lines().any(|line| {
        let trimmed = line.trim();
        (trimmed.starts_with("requirements") || trimmed.contains("name ="))
            && (trimmed.to_ascii_lowercase().contains(&format!("\"{lower_pkg}"))
                || trimmed.to_ascii_lowercase().contains(&format!("'{lower_pkg}")))
    });
    if !has_requirement {
        return None;
    }

    let bin_dir = fs::canonicalize(generation.join("bin")).ok();
    let mut exports = Vec::new();
    for segment in receipt.split('{').skip(1) {
        let Some(block) = segment.split('}').next() else {
            continue;
        };
        let (Some(name), Some(install_path)) = (
            extract_toml_string_field(block, "name"),
            extract_toml_string_field(block, "install-path"),
        ) else {
            continue;
        };
        let lower_name = name.to_ascii_lowercase();
        if lower_name != "vibe" && lower_name != "vibe.exe" {
            continue;
        }
        let exported = PathBuf::from(&install_path);
        let file_name = exported.file_name().and_then(|n| n.to_str())?;
        let lower_file = file_name.to_ascii_lowercase();
        if !matches!(
            (lower_name.as_str(), lower_file.as_str()),
            ("vibe", "vibe") | ("vibe", "vibe.exe") | ("vibe.exe", "vibe.exe")
        ) {
            return None;
        }
        if let Some(ref canonical_bin) = bin_dir {
            let exported_parent = exported.parent().and_then(|p| fs::canonicalize(p).ok());
            if exported_parent.as_deref() != Some(canonical_bin.as_path()) {
                return None;
            }
        }
        exports.push(file_name.to_owned());
    }
    (!exports.is_empty()).then_some(exports)
}

fn extract_toml_string_field(block: &str, key: &str) -> Option<String> {
    let idx = block.find(key)?;
    let rest = block[idx + key.len()..].trim_start().strip_prefix('=')?.trim_start();
    let quote = rest.chars().next()?;
    if quote != '"' && quote != '\'' {
        return None;
    }
    let mut out = String::new();
    let mut chars = rest[1..].chars();
    while let Some(ch) = chars.next() {
        if ch == quote {
            return Some(out);
        }
        if ch == '\\' && quote == '"' {
            let escaped = chars.next()?;
            match escaped {
                '\\' => out.push('\\'),
                '"' => out.push('"'),
                'n' => out.push('\n'),
                'r' => out.push('\r'),
                't' => out.push('\t'),
                other => out.push(other),
            }
        } else {
            out.push(ch);
        }
    }
    None
}

fn verify_candidate_launcher(
    candidate: &Path,
    generations_root: &Path,
    valid_generations: &[ValidGeneration],
    private_install_root: &Path,
    is_windows: bool,
) -> CandidateOutcome {
    let Some(file_name) = candidate.file_name().and_then(|n| n.to_str()) else {
        return CandidateOutcome::NotAvibe;
    };
    let lower_name = file_name.to_ascii_lowercase();
    let valid_name = if is_windows {
        lower_name == "vibe.exe" || lower_name == "vibe.cmd" || lower_name == "vibe.bat"
    } else {
        lower_name == "vibe"
    };
    if !valid_name {
        return CandidateOutcome::NotAvibe;
    }

    let Ok(sym_meta) = fs::symlink_metadata(candidate) else {
        return CandidateOutcome::NotAvibe;
    };
    let Ok(meta) = fs::metadata(candidate) else {
        return if sym_meta.file_type().is_symlink() {
            CandidateOutcome::Unverified
        } else {
            CandidateOutcome::NotAvibe
        };
    };
    if !meta.is_file() {
        return CandidateOutcome::NotAvibe;
    }
    #[cfg(unix)]
    if !is_windows {
        use std::os::unix::fs::PermissionsExt;
        if meta.permissions().mode() & 0o111 == 0 {
            return CandidateOutcome::Unverified;
        }
    }

    if !is_stable_launcher_path(candidate, generations_root) {
        return CandidateOutcome::Unverified;
    }
    let Ok(canonical_candidate) = fs::canonicalize(candidate) else {
        return CandidateOutcome::Unverified;
    };
    if is_inside_desktop_private_runtime(&canonical_candidate, private_install_root) {
        return CandidateOutcome::Unverified;
    }

    let interpreter = if !is_windows {
        parse_script_interpreter(&canonical_candidate)
    } else {
        None
    };
    if let Some(ref interp) = interpreter {
        if is_inside_desktop_private_runtime(interp, private_install_root) {
            return CandidateOutcome::Unverified;
        }
    }
    if is_source_checkout_path(&canonical_candidate)
        || interpreter.as_deref().is_some_and(is_source_checkout_path)
        || interpreter.as_deref().is_some_and(venv_is_editable_avibe_checkout)
    {
        return CandidateOutcome::SourceCheckout;
    }
    if is_windows && (lower_name == "vibe.cmd" || lower_name == "vibe.bat") {
        return CandidateOutcome::WindowsShimUnresolved;
    }

    if let Some(generation) = match_launcher_to_generation(
        candidate,
        &canonical_candidate,
        interpreter.as_deref(),
        valid_generations,
        is_windows,
    ) {
        return CandidateOutcome::Verified(VerifiedLauncher {
            stable_path: candidate.to_path_buf(),
            install_identity: generation.dir.clone(),
        });
    }

    if let Some(ref interp) = interpreter {
        if let Some(env_root) = verified_avibe_python_env(interp) {
            return CandidateOutcome::Verified(VerifiedLauncher {
                stable_path: candidate.to_path_buf(),
                install_identity: env_root,
            });
        }
        if script_looks_like_avibe(candidate) {
            return CandidateOutcome::Unverified;
        }
        return CandidateOutcome::NotAvibe;
    }

    if is_windows {
        return CandidateOutcome::WindowsShimUnresolved;
    }
    CandidateOutcome::NotAvibe
}

fn is_stable_launcher_path(launcher: &Path, generations_root: &Path) -> bool {
    if !launcher.is_absolute() {
        return false;
    }
    let normalized = launcher.to_string_lossy().replace('\\', "/").to_ascii_lowercase();
    if normalized.contains("/uv/tools/") {
        return false;
    }
    if let (Some(parent), Some(name), Some(norm_root)) = (
        launcher.parent().and_then(normalize_home_path),
        launcher.file_name(),
        normalize_home_path(generations_root),
    ) {
        if parent.join(name).starts_with(&norm_root) {
            return false;
        }
    }
    if launcher
        .parent()
        .and_then(Path::parent)
        .is_some_and(|root| root.join("pyvenv.cfg").is_file())
    {
        return false;
    }
    true
}

fn is_inside_desktop_private_runtime(path: &Path, private_install_root: &Path) -> bool {
    if !private_install_root.as_os_str().is_empty() {
        if let Some(norm_root) = normalize_home_path(private_install_root) {
            if path.starts_with(&norm_root) {
                return true;
            }
        }
    }
    for ancestor in path.ancestors() {
        if ancestor
            .file_name()
            .and_then(|n| n.to_str())
            .is_some_and(|name| name.eq_ignore_ascii_case("trees.noindex"))
        {
            return true;
        }
        if ancestor.join(DESKTOP_RUNTIME_MARKER_NAME).exists() {
            return true;
        }
    }
    false
}

fn is_source_checkout_path(path: &Path) -> bool {
    path.ancestors()
        .any(|dir| dir.join("pyproject.toml").is_file() && dir.join("storage").join("migrations.py").is_file())
}

fn venv_is_editable_avibe_checkout(interpreter: &Path) -> bool {
    let Some(env_root) = python_env_root(interpreter) else {
        return false;
    };
    for site_packages in find_site_packages_dirs(&env_root) {
        let Ok(entries) = fs::read_dir(&site_packages) else {
            continue;
        };
        for entry in entries.flatten() {
            let lower = entry.file_name().to_string_lossy().to_ascii_lowercase();
            if !(lower.ends_with(".dist-info") && (lower.starts_with("avibe_os-") || lower.starts_with("vibe_remote-")))
            {
                continue;
            }
            let Some(text) = read_bounded_utf8(&entry.path().join("direct_url.json"), MAX_METADATA_BYTES) else {
                continue;
            };
            let Ok(value) = serde_json::from_str::<serde_json::Value>(&text) else {
                continue;
            };
            if value
                .get("dir_info")
                .and_then(|d| d.get("editable"))
                .and_then(|v| v.as_bool())
                == Some(true)
            {
                return true;
            }
            if let Some(url_str) = value.get("url").and_then(|u| u.as_str()) {
                if let Ok(parsed) = url::Url::parse(url_str) {
                    if parsed.scheme() == "file" {
                        if let Ok(dir_path) = parsed.to_file_path() {
                            if is_source_checkout_path(&dir_path) {
                                return true;
                            }
                        }
                    }
                }
            }
        }
    }
    false
}

fn verified_avibe_python_env(interpreter: &Path) -> Option<PathBuf> {
    let env_root = python_env_root(interpreter)?;
    if env_root.join("uv-receipt.toml").is_file() {
        let receipt = read_bounded_utf8(&env_root.join("uv-receipt.toml"), MAX_RECEIPT_BYTES)?;
        let lower = receipt.to_ascii_lowercase();
        if lower.contains("avibe-os") || lower.contains("vibe-remote") {
            return Some(env_root);
        }
        return None;
    }
    for site_packages in find_site_packages_dirs(&env_root) {
        if site_packages.join("vibe").join("service_main.py").is_file() {
            return Some(env_root);
        }
    }
    None
}

fn python_env_root(interpreter: &Path) -> Option<PathBuf> {
    let root = interpreter.parent()?.parent()?;
    if root.join("pyvenv.cfg").is_file() {
        fs::canonicalize(root).ok()
    } else {
        None
    }
}

fn find_site_packages_dirs(env_root: &Path) -> Vec<PathBuf> {
    let mut dirs = Vec::new();
    let win_sp = env_root.join("Lib").join("site-packages");
    if win_sp.is_dir() {
        dirs.push(win_sp);
    }
    if let Ok(entries) = fs::read_dir(env_root.join("lib")) {
        for entry in entries.flatten() {
            if entry.file_name().to_string_lossy().starts_with("python") {
                let sp = entry.path().join("site-packages");
                if sp.is_dir() {
                    dirs.push(sp);
                }
            }
        }
    }
    dirs
}

fn parse_script_interpreter(script: &Path) -> Option<PathBuf> {
    let text = read_bounded_utf8(script, MAX_SHEBANG_BYTES)?;
    let mut lines = text.lines();
    let first = lines.next()?;
    let raw = first.strip_prefix("#!")?.trim();
    let interpreter = if raw == "/bin/sh" {
        let second = lines.next()?.trim();
        parse_sh_trampoline(second)?
    } else if raw.contains(' ') {
        return None;
    } else {
        raw.to_owned()
    };
    let path = PathBuf::from(&interpreter);
    if !path.is_absolute() {
        return None;
    }
    fs::canonicalize(path).ok()
}

fn parse_sh_trampoline(line: &str) -> Option<String> {
    let rest = line.strip_prefix("'''exec' ")?;
    let quote = rest.chars().next()?;
    if quote != '\'' && quote != '"' {
        return None;
    }
    let rest = &rest[1..];
    let suffix = format!("{quote} \"$0\" \"$@\"");
    let path = rest.strip_suffix(&suffix)?;
    (!path.is_empty()).then(|| path.to_owned())
}

fn script_looks_like_avibe(path: &Path) -> bool {
    read_bounded_utf8(path, MAX_SHEBANG_BYTES)
        .is_some_and(|text| text.contains("vibe.cli") || text.contains("avibe-os") || text.contains("avibe_os"))
}

fn match_launcher_to_generation<'a>(
    launcher: &Path,
    canonical_launcher: &Path,
    interpreter: Option<&Path>,
    valid_generations: &'a [ValidGeneration],
    is_windows: bool,
) -> Option<&'a ValidGeneration> {
    let file_name = launcher.file_name()?.to_str()?;

    for gen in valid_generations {
        if !export_name_matches(file_name, &gen.export_names, is_windows) {
            continue;
        }
        if canonical_launcher.starts_with(&gen.dir) || interpreter.is_some_and(|interp| interp.starts_with(&gen.dir)) {
            return Some(gen);
        }
    }

    #[cfg(unix)]
    if !is_windows && !fs::symlink_metadata(launcher).ok()?.file_type().is_symlink() {
        use std::os::unix::fs::MetadataExt;
        if let Ok(launcher_meta) = fs::metadata(launcher) {
            let id = (launcher_meta.dev(), launcher_meta.ino());
            for gen in valid_generations {
                if !export_name_matches(file_name, &gen.export_names, is_windows) {
                    continue;
                }
                if let Ok(cand_meta) = fs::metadata(gen.dir.join("bin").join(file_name)) {
                    if (cand_meta.dev(), cand_meta.ino()) == id {
                        return Some(gen);
                    }
                }
            }
        }
    }

    let marker_path = launcher.parent()?.join(format!(".{file_name}.avibe-generation"));
    let marker_text = read_bounded_utf8(&marker_path, MAX_METADATA_BYTES)?;
    let canonical_marked = fs::canonicalize(marker_text.trim_start_matches('\u{feff}').trim()).ok()?;
    let gen = valid_generations
        .iter()
        .find(|g| g.dir == canonical_marked && export_name_matches(file_name, &g.export_names, is_windows))?;
    if files_have_identical_bytes(launcher, &gen.dir.join("bin").join(file_name)) {
        return Some(gen);
    }
    None
}

fn export_name_matches(file_name: &str, exports: &[String], is_windows: bool) -> bool {
    if is_windows {
        exports.iter().any(|e| e.eq_ignore_ascii_case(file_name))
    } else {
        exports.iter().any(|e| e == file_name)
    }
}

fn files_have_identical_bytes(a: &Path, b: &Path) -> bool {
    let (Ok(meta_a), Ok(meta_b)) = (fs::metadata(a), fs::metadata(b)) else {
        return false;
    };
    if !meta_a.is_file() || !meta_b.is_file() || meta_a.len() != meta_b.len() || meta_a.len() > MAX_LAUNCHER_COPY_BYTES
    {
        return false;
    }
    matches!((fs::read(a), fs::read(b)), (Ok(ba), Ok(bb)) if ba == bb)
}

fn parse_autostart_plist_launcher(plist_path: &Path) -> Option<PathBuf> {
    let text = read_bounded_utf8(plist_path, MAX_METADATA_BYTES)?;
    let key_idx = text.find("<key>ProgramArguments</key>")?;
    let after_key = &text[key_idx + "<key>ProgramArguments</key>".len()..];
    let array_idx = after_key.find("<array>")?;
    let after_array = &after_key[array_idx + "<array>".len()..];
    let array_end = after_array.find("</array>")?;
    let array_body = &after_array[..array_end];
    let start = array_body.find("<string>")? + "<string>".len();
    let end = array_body[start..].find("</string>")?;
    let decoded = array_body[start..start + end]
        .replace("&amp;", "&")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&quot;", "\"")
        .replace("&apos;", "'");
    let path = PathBuf::from(decoded.trim());
    path.is_absolute().then_some(path)
}

fn is_file_exclusively_locked(path: &Path) -> bool {
    let Ok(file) = File::open(path) else {
        return false;
    };
    #[cfg(windows)]
    {
        let mut byte = [0u8; 1];
        if let Err(err) = (&file).read(&mut byte) {
            if err.kind() == std::io::ErrorKind::PermissionDenied || err.raw_os_error() == Some(33) {
                return true;
            }
        }
    }
    matches!(file.try_lock_shared(), Err(std::fs::TryLockError::WouldBlock))
}

fn user_home_dir() -> Option<PathBuf> {
    let key = if cfg!(windows) { "USERPROFILE" } else { "HOME" };
    std::env::var_os(key)
        .map(PathBuf::from)
        .filter(|path| !path.as_os_str().is_empty())
}

fn macos_autostart_plist_path(home: Option<&Path>) -> Option<PathBuf> {
    #[cfg(target_os = "macos")]
    {
        Some(home?.join("Library").join("LaunchAgents").join(AUTOSTART_PLIST_NAME))
    }
    #[cfg(not(target_os = "macos"))]
    {
        let _ = home;
        None
    }
}

fn read_bounded_utf8(path: &Path, max_bytes: u64) -> Option<String> {
    let file = File::open(path).ok()?;
    let mut buf = Vec::new();
    file.take(max_bytes + 1).read_to_end(&mut buf).ok()?;
    if buf.len() as u64 > max_bytes {
        return None;
    }
    String::from_utf8(buf).ok()
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::sync::Mutex;

    fn test_origin() -> LoopbackOrigin {
        LoopbackOrigin::parse("http://127.0.0.1:5123").expect("origin")
    }

    fn fast_timeouts() -> TakeoverTimeouts {
        TakeoverTimeouts {
            release_timeout: Duration::from_millis(500),
            rollback_ready_timeout: Duration::from_millis(500),
            poll_interval: Duration::from_millis(50),
        }
    }

    #[derive(Default)]
    struct FaultConfig {
        bundled_version: Option<String>,
        script_version: Option<String>,
        db_check: Option<DatabaseRevisionCheck>,
        launcher_result: Option<Result<PathBuf, LauncherVerificationError>>,
        autostart_initially_on: bool,
        fail_autostart_off: Option<String>,
        fail_autostart_on: bool,
        fail_stop_script: Option<String>,
        hold_lock_forever: bool,
        bundled_result: Option<BundledStartResult>,
        fail_start_script_rollback: bool,
        rollback_never_ready: bool,
        fail_trampoline: Option<String>,
    }

    struct FakeTakeoverOps {
        origin: LoopbackOrigin,
        home: PathBuf,
        cfg: FaultConfig,
        events: Mutex<Vec<String>>,
        presence: Mutex<Presence>,
        lock_held: AtomicBool,
        fence_cleared: AtomicBool,
        fence_restored: AtomicBool,
        bundled_stopped_for_rollback: AtomicBool,
    }

    impl FakeTakeoverOps {
        fn new(home: PathBuf, cfg: FaultConfig) -> Self {
            Self {
                origin: test_origin(),
                home,
                cfg,
                events: Mutex::new(Vec::new()),
                presence: Mutex::new(Presence::Unmanaged),
                lock_held: AtomicBool::new(true),
                fence_cleared: AtomicBool::new(false),
                fence_restored: AtomicBool::new(false),
                bundled_stopped_for_rollback: AtomicBool::new(false),
            }
        }

        fn record(&self, event: &str) {
            self.events.lock().unwrap().push(event.to_owned());
        }

        fn events(&self) -> Vec<String> {
            self.events.lock().unwrap().clone()
        }
    }

    #[async_trait]
    impl TakeoverOps for FakeTakeoverOps {
        fn origin(&self) -> LoopbackOrigin {
            self.origin.clone()
        }
        fn avibe_home(&self) -> Option<PathBuf> {
            Some(self.home.clone())
        }
        fn bundled_runtime_version(&self) -> Option<String> {
            self.cfg.bundled_version.clone().or_else(|| Some("3.2.15-rc.5".into()))
        }
        async fn fetch_script_runtime_version(&self) -> Option<String> {
            self.cfg.script_version.clone().or_else(|| Some("3.2.15rc5".into()))
        }
        async fn check_database_revision(&self) -> DatabaseRevisionCheck {
            self.cfg.db_check.unwrap_or(DatabaseRevisionCheck::Compatible)
        }
        async fn resolve_verified_script_launcher(&self) -> Result<PathBuf, LauncherVerificationError> {
            self.cfg
                .launcher_result
                .clone()
                .unwrap_or_else(|| Ok(PathBuf::from("/Users/test/.local/bin/vibe")))
        }
        async fn autostart_enabled(&self) -> bool {
            self.cfg.autostart_initially_on
        }
        async fn autostart_off(&self, _launcher: &Path) -> ExternalVerbResult {
            self.record("autostart_off");
            if let Some(ref msg) = self.cfg.fail_autostart_off {
                return ExternalVerbResult::err(Some(msg.clone()));
            }
            ExternalVerbResult::ok()
        }
        async fn autostart_on(&self, _launcher: &Path) -> ExternalVerbResult {
            self.record("autostart_on");
            if self.cfg.fail_autostart_on {
                ExternalVerbResult::err(Some("launchctl failed".into()))
            } else {
                ExternalVerbResult::ok()
            }
        }
        async fn stop_script(&self, _launcher: &Path) -> ExternalVerbResult {
            self.record("stop_script");
            if let Some(ref msg) = self.cfg.fail_stop_script {
                return ExternalVerbResult::err(Some(msg.clone()));
            }
            if !self.cfg.hold_lock_forever {
                self.lock_held.store(false, Ordering::SeqCst);
                *self.presence.lock().unwrap() = Presence::Absent;
            }
            ExternalVerbResult::ok()
        }
        async fn start_script(&self, _launcher: &Path) -> ExternalVerbResult {
            self.record("start_script");
            if self.cfg.fail_start_script_rollback {
                return ExternalVerbResult::err(Some("start failed".into()));
            }
            self.lock_held.store(true, Ordering::SeqCst);
            if !self.cfg.rollback_never_ready {
                *self.presence.lock().unwrap() = Presence::Unmanaged;
            }
            ExternalVerbResult::ok()
        }
        async fn is_service_lock_held(&self) -> bool {
            self.lock_held.load(Ordering::SeqCst)
        }
        async fn probe_presence(&self) -> Presence {
            self.presence.lock().unwrap().clone()
        }
        fn clear_external_fence(&self) -> Option<ExternalFenceToken> {
            self.record("clear_fence");
            self.fence_cleared.store(true, Ordering::SeqCst);
            Some(ExternalFenceToken::for_test(self.origin.clone()))
        }
        fn restore_external_fence(&self, _token: ExternalFenceToken) {
            self.record("restore_fence");
            self.fence_restored.store(true, Ordering::SeqCst);
        }
        async fn start_bundled(&self) -> BundledStartResult {
            self.record("start_bundled");
            match &self.cfg.bundled_result {
                Some(BundledStartResult::Failed { step, detail }) => BundledStartResult::Failed {
                    step: *step,
                    detail: detail.clone(),
                },
                Some(BundledStartResult::Ready { status, runtime_id }) => BundledStartResult::Ready {
                    status: status.clone(),
                    runtime_id: runtime_id.clone(),
                },
                None => {
                    *self.presence.lock().unwrap() = Presence::Mine { ready: true };
                    BundledStartResult::Ready {
                        status: BootstrapStatus::ready(&self.origin, 1, crate::status::BootstrapNoticeCode::Ready),
                        runtime_id: Some("b".repeat(64)),
                    }
                }
            }
        }
        async fn stop_bundled_for_rollback(&self) {
            self.record("stop_bundled_for_rollback");
            self.bundled_stopped_for_rollback.store(true, Ordering::SeqCst);
            self.lock_held.store(false, Ordering::SeqCst);
            *self.presence.lock().unwrap() = Presence::Absent;
        }
        async fn install_trampoline(&self, _launcher: &Path) -> Result<Option<PathBuf>, Option<String>> {
            self.record("install_trampoline");
            if let Some(ref detail) = self.cfg.fail_trampoline {
                return Err(Some(detail.clone()));
            }
            Ok(None)
        }
    }

    #[test]
    fn version_comparison_normalizes_semver_and_pep440_rc_versions() {
        assert_eq!(normalize_to_pep440("3.2.15-rc.5").as_deref(), Some("3.2.15rc5"));
        assert_eq!(normalize_to_pep440("3.2.15rc5").as_deref(), Some("3.2.15rc5"));
        assert_eq!(normalize_to_pep440("3.2.15").as_deref(), Some("3.2.15"));
        assert_eq!(normalize_to_pep440("3.2.15-dirty"), None);
        assert_eq!(normalize_to_pep440("3.2.15+meta"), None);

        // Equal across SemVer / PEP 440 spellings
        assert_eq!(
            compare_script_vs_bundled_version("3.2.15rc5", "3.2.15-rc.5"),
            VersionCompatibility::Compatible
        );
        // Numeric rc ordering (rc10 > rc2; plain string compare gets this wrong!)
        assert!(matches!(
            compare_script_vs_bundled_version("3.2.15rc10", "3.2.15-rc.2"),
            VersionCompatibility::ScriptNewer { .. }
        ));
        assert_eq!(
            compare_script_vs_bundled_version("3.2.15rc2", "3.2.15-rc.10"),
            VersionCompatibility::Compatible
        );
        // Final release > rc
        assert!(matches!(
            compare_script_vs_bundled_version("3.2.15", "3.2.15-rc.9"),
            VersionCompatibility::ScriptNewer { .. }
        ));
        assert_eq!(
            compare_script_vs_bundled_version("3.2.15rc9", "3.2.15"),
            VersionCompatibility::Compatible
        );
    }

    #[test]
    fn migration_store_persists_per_home_dismissal_completion_and_preserves_newer_schema() {
        let root = tempfile::tempdir().unwrap();
        let store = MigrationStore::new(root.path().join(MIGRATION_STATE_FILE_NAME));
        let home_a = root.path().join("home-a");
        let home_b = root.path().join("home-b");
        fs::create_dir_all(&home_a).unwrap();
        fs::create_dir_all(&home_b).unwrap();

        assert!(store.should_prompt_for_home(&home_a));
        assert!(store.dismiss_offer(&home_a));
        assert!(!store.should_prompt_for_home(&home_a));
        assert!(store.should_prompt_for_home(&home_b));

        assert!(store.record_completed(&home_b, PathBuf::from("/Users/test/.local/bin/vibe"), None, true));
        assert!(!store.should_prompt_for_home(&home_b));
        let rec_b = store.load_for_home(&home_b).unwrap();
        assert!(rec_b.migrated_at.is_some());
        assert_eq!(rec_b.autostart_was_on, Some(true));

        let newer = r#"{"schema_version": 99, "homes": {}, "future": true}"#;
        fs::write(store.path(), newer).unwrap();
        assert!(!store.dismiss_offer(&home_a));
        assert_eq!(fs::read_to_string(store.path()).unwrap(), newer);
    }

    #[test]
    fn sanitize_diagnostic_line_strips_ansi_paths_and_secrets_and_caps_length() {
        let raw = b"info line\n\x1b[31mError:\x1b[0m failed at /Users/alice/.avibe/state with sk-secret1234567890 and 0123456789abcdef0123456789abcdef\n";
        let sanitized = sanitize_diagnostic_line(raw).unwrap();
        assert!(!sanitized.contains("/Users/alice"));
        assert!(!sanitized.contains("sk-secret"));
        assert!(!sanitized.contains("0123456789abcdef"));
        assert!(!sanitized.contains('\x1b'));
        assert!(sanitized.contains("Error: failed at with and"));

        let long = format!("error {}", "a".repeat(300));
        assert!(sanitize_diagnostic_line(long.as_bytes()).unwrap().len() <= MAX_DIAGNOSTIC_CHARS);
    }

    #[tokio::test(start_paused = true)]
    async fn takeover_happy_path_disables_autostart_stops_script_starts_bundled_and_persists_record() {
        let root = tempfile::tempdir().unwrap();
        let home = root.path().join(".avibe");
        fs::create_dir_all(&home).unwrap();
        let store = MigrationStore::new(root.path().join(MIGRATION_STATE_FILE_NAME));
        let log_path = root.path().join("bootstrap.log");
        let log = BootstrapLog::at(log_path.clone());

        let ops = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                bundled_version: Some("3.2.15".into()),
                script_version: Some("3.2.14".into()),
                autostart_initially_on: true,
                ..Default::default()
            },
        );
        let progress = Mutex::new(Vec::new());
        let (outcome, ready) = run_takeover(&ops, Some(&store), &log, fast_timeouts(), |step| {
            progress.lock().unwrap().push(step);
        })
        .await;

        assert!(matches!(outcome, TakeoverOutcome::Succeeded { .. }), "{outcome:?}");
        assert!(ready.is_some());
        assert_eq!(
            ops.events(),
            vec![
                "autostart_off",
                "stop_script",
                "clear_fence",
                "start_bundled",
                "install_trampoline"
            ]
        );
        assert!(!ops.fence_restored.load(Ordering::SeqCst));
        assert!(!store.should_prompt_for_home(&home));
        let log_text = fs::read_to_string(&log_path).unwrap();
        assert!(log_text.contains("migration.precheck"));
        assert!(log_text.contains("migration.completed"));
    }

    #[tokio::test(start_paused = true)]
    async fn takeover_refuses_before_touching_anything_when_script_newer_db_ahead_or_launcher_unverified() {
        let root = tempfile::tempdir().unwrap();
        let home = root.path().join(".avibe");
        fs::create_dir_all(&home).unwrap();

        // 1. Script kernel newer than bundled Runtime (3.2.15rc6 > 3.2.15-rc.5)
        let ops_newer = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                bundled_version: Some("3.2.15-rc.5".into()),
                script_version: Some("3.2.15rc6".into()),
                autostart_initially_on: true,
                ..Default::default()
            },
        );
        let (outcome, _) = run_takeover(&ops_newer, None, &BootstrapLog::disabled(), fast_timeouts(), |_| {}).await;
        assert_eq!(
            outcome,
            TakeoverOutcome::RefusedNewerRuntime {
                app_version: "3.2.15-rc.5".into(),
                runtime_version: "3.2.15rc6".into(),
            }
        );
        assert!(ops_newer.events().is_empty(), "must refuse before stopping anything");

        // 2. Database revision ahead
        let ops_db = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                db_check: Some(DatabaseRevisionCheck::Ahead),
                autostart_initially_on: true,
                ..Default::default()
            },
        );
        let (outcome, _) = run_takeover(&ops_db, None, &BootstrapLog::disabled(), fast_timeouts(), |_| {}).await;
        assert_eq!(outcome, TakeoverOutcome::RefusedDatabaseAhead);
        assert!(ops_db.events().is_empty());

        // 3. Unverified launcher
        let ops_unverified = FakeTakeoverOps::new(
            home,
            FaultConfig {
                launcher_result: Some(Err(LauncherVerificationError::SourceCheckout)),
                autostart_initially_on: true,
                ..Default::default()
            },
        );
        let (outcome, _) = run_takeover(
            &ops_unverified,
            None,
            &BootstrapLog::disabled(),
            fast_timeouts(),
            |_| {},
        )
        .await;
        assert_eq!(
            outcome,
            TakeoverOutcome::RefusedUnverifiedLauncher {
                reason: "source_checkout".into()
            }
        );
        assert!(ops_unverified.events().is_empty());
    }

    #[tokio::test(start_paused = true)]
    async fn takeover_fault_injection_rolls_back_at_every_step_and_restores_autostart_iff_it_was_on() {
        let root = tempfile::tempdir().unwrap();
        let home = root.path().join(".avibe");
        fs::create_dir_all(&home).unwrap();

        // Fault 1: autostart_off fails -> nothing stopped, FailedRestored
        let ops = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                autostart_initially_on: true,
                fail_autostart_off: Some("launchctl denied".into()),
                ..Default::default()
            },
        );
        let (outcome, _) = run_takeover(&ops, None, &BootstrapLog::disabled(), fast_timeouts(), |_| {}).await;
        assert_eq!(
            outcome,
            TakeoverOutcome::FailedRestored {
                failed_step: TakeoverStep::AutostartOff,
                detail: Some("launchctl denied".into()),
            }
        );
        assert_eq!(ops.events(), vec!["autostart_off"]);

        // Fault 2: stop_script fails -> autostart restored, service still serving
        let ops = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                autostart_initially_on: true,
                fail_stop_script: Some("stop refused".into()),
                ..Default::default()
            },
        );
        let (outcome, _) = run_takeover(&ops, None, &BootstrapLog::disabled(), fast_timeouts(), |_| {}).await;
        assert_eq!(
            outcome,
            TakeoverOutcome::FailedRestored {
                failed_step: TakeoverStep::StopScript,
                detail: Some("stop refused".into()),
            }
        );
        assert!(ops.events().contains(&"autostart_on".to_owned()));

        // Fault 3: wait_release times out -> autostart restored, service running
        let ops = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                autostart_initially_on: true,
                hold_lock_forever: true,
                ..Default::default()
            },
        );
        let (outcome, _) = run_takeover(&ops, None, &BootstrapLog::disabled(), fast_timeouts(), |_| {}).await;
        assert_eq!(
            outcome,
            TakeoverOutcome::FailedRestored {
                failed_step: TakeoverStep::WaitRelease,
                detail: None,
            }
        );
        assert!(ops.events().contains(&"autostart_on".to_owned()));

        // Fault 4 & 5: bundled start fails & bundled readiness fails (both with
        // autostart ON and autostart OFF) -> stops bundled, restores external
        // fence, restarts script service, restores autostart iff it was on.
        for (failed_step, autostart_on) in [
            (TakeoverStep::StartBundled, true),
            (TakeoverStep::BundledReady, false),
            (TakeoverStep::BundledReady, true),
        ] {
            let ops = FakeTakeoverOps::new(
                home.clone(),
                FaultConfig {
                    autostart_initially_on: autostart_on,
                    bundled_result: Some(BundledStartResult::Failed {
                        step: failed_step,
                        detail: Some("spawn error".into()),
                    }),
                    ..Default::default()
                },
            );
            let (outcome, ready) = run_takeover(&ops, None, &BootstrapLog::disabled(), fast_timeouts(), |_| {}).await;
            assert!(ready.is_none());
            assert_eq!(
                outcome,
                TakeoverOutcome::FailedRestored {
                    failed_step,
                    detail: Some("spawn error".into()),
                },
                "{failed_step:?} autostart={autostart_on}"
            );
            assert!(ops.bundled_stopped_for_rollback.load(Ordering::SeqCst));
            assert!(ops.fence_restored.load(Ordering::SeqCst));
            assert!(ops.events().contains(&"start_script".to_owned()));
            assert_eq!(ops.events().contains(&"autostart_on".to_owned()), autostart_on);
        }

        // Fault 6: rollback itself cannot restart script service -> FailedRestoreIncomplete
        let ops = FakeTakeoverOps::new(
            home,
            FaultConfig {
                autostart_initially_on: true,
                bundled_result: Some(BundledStartResult::Failed {
                    step: TakeoverStep::BundledReady,
                    detail: None,
                }),
                fail_start_script_rollback: true,
                ..Default::default()
            },
        );
        let (outcome, _) = run_takeover(&ops, None, &BootstrapLog::disabled(), fast_timeouts(), |_| {}).await;
        assert_eq!(
            outcome,
            TakeoverOutcome::FailedRestoreIncomplete {
                failed_step: TakeoverStep::BundledReady,
                detail: None,
            }
        );
        assert!(ops.fence_restored.load(Ordering::SeqCst));
    }

    #[cfg(unix)]
    #[test]
    fn verified_script_launcher_rejects_trees_noindex_source_checkout_multi_install_and_windows_shim() {
        use std::os::unix::fs::PermissionsExt;

        let root = tempfile::tempdir().unwrap();
        let home = root.path().join(".avibe");
        let private_root = root.path().join("bot.avibe.desktop").join("runtime");
        fs::create_dir_all(&private_root).unwrap();

        let make_gen = |name: &str| {
            let gen_dir = home.join("runtime").join("install-generations").join(name);
            let env_dir = gen_dir.join("uv").join("tools").join("avibe-os");
            let bin_dir = gen_dir.join("bin");
            fs::create_dir_all(&env_dir).unwrap();
            fs::create_dir_all(&bin_dir).unwrap();
            fs::write(env_dir.join("pyvenv.cfg"), "home = /usr/bin\n").unwrap();
            let exported = bin_dir.join("vibe");
            fs::write(&exported, "#!/bin/sh\necho fake-vibe\n").unwrap();
            fs::set_permissions(&exported, fs::Permissions::from_mode(0o755)).unwrap();
            let receipt = format!(
                "[tool]\nrequirements = [{{ name = \"avibe-os\" }}]\nentrypoints = [{{ name = \"vibe\", install-path = {:?} }}]\n",
                exported.to_string_lossy()
            );
            fs::write(env_dir.join("uv-receipt.toml"), receipt).unwrap();
            exported
        };

        let exp_a = make_gen("3.2.14-aaa");
        let bin_a = root.path().join("bin-a");
        fs::create_dir_all(&bin_a).unwrap();
        let link_a = bin_a.join("vibe");
        std::os::unix::fs::symlink(&exp_a, &link_a).unwrap();

        let ok_ctx = ScriptLauncherDiscoveryContext {
            avibe_home: home.clone(),
            private_install_root: private_root.clone(),
            autostart_plist: None,
            candidate_launchers: vec![link_a.clone()],
            is_windows: false,
        };
        assert_eq!(discover_verified_script_launcher(&ok_ctx), Ok(link_a.clone()));

        // Two installs -> MultipleInstalls
        let exp_b = make_gen("3.2.15-bbb");
        let bin_b = root.path().join("bin-b");
        fs::create_dir_all(&bin_b).unwrap();
        let link_b = bin_b.join("vibe");
        std::os::unix::fs::symlink(&exp_b, &link_b).unwrap();
        let multi_ctx = ScriptLauncherDiscoveryContext {
            avibe_home: home.clone(),
            private_install_root: private_root.clone(),
            autostart_plist: None,
            candidate_launchers: vec![link_a, link_b],
            is_windows: false,
        };
        assert_eq!(
            discover_verified_script_launcher(&multi_ctx),
            Err(LauncherVerificationError::MultipleInstalls)
        );

        // Launcher inside trees.noindex -> LauncherUnverified
        let tree_bin = private_root.join("trees.noindex").join("slot").join("bin");
        fs::create_dir_all(&tree_bin).unwrap();
        let private_vibe = tree_bin.join("vibe");
        fs::write(&private_vibe, "#!/bin/sh\necho bundled\n").unwrap();
        fs::set_permissions(&private_vibe, fs::Permissions::from_mode(0o755)).unwrap();
        let sneaky_dir = root.path().join("sneaky");
        fs::create_dir_all(&sneaky_dir).unwrap();
        let sneaky = sneaky_dir.join("vibe");
        std::os::unix::fs::symlink(&private_vibe, &sneaky).unwrap();
        let prov_ctx = ScriptLauncherDiscoveryContext {
            avibe_home: home.clone(),
            private_install_root: private_root.clone(),
            autostart_plist: None,
            candidate_launchers: vec![sneaky],
            is_windows: false,
        };
        assert_eq!(
            discover_verified_script_launcher(&prov_ctx),
            Err(LauncherVerificationError::LauncherUnverified)
        );

        // Source checkout -> SourceCheckout
        let repo = root.path().join("repo");
        fs::create_dir_all(repo.join("storage")).unwrap();
        fs::create_dir_all(repo.join("bin")).unwrap();
        fs::write(repo.join("pyproject.toml"), "[project]\nname='avibe-os'\n").unwrap();
        fs::write(repo.join("storage").join("migrations.py"), "# m\n").unwrap();
        let repo_vibe = repo.join("bin").join("vibe");
        fs::write(&repo_vibe, "#!/bin/sh\necho dev\n").unwrap();
        fs::set_permissions(&repo_vibe, fs::Permissions::from_mode(0o755)).unwrap();
        let dev_dir = root.path().join("dev-bin");
        fs::create_dir_all(&dev_dir).unwrap();
        let dev_link = dev_dir.join("vibe");
        std::os::unix::fs::symlink(&repo_vibe, &dev_link).unwrap();
        let checkout_ctx = ScriptLauncherDiscoveryContext {
            avibe_home: home.clone(),
            private_install_root: private_root.clone(),
            autostart_plist: None,
            candidate_launchers: vec![dev_link],
            is_windows: false,
        };
        assert_eq!(
            discover_verified_script_launcher(&checkout_ctx),
            Err(LauncherVerificationError::SourceCheckout)
        );

        // Windows unresolved shim -> WindowsShimUnresolved
        let win_dir = root.path().join("win");
        fs::create_dir_all(&win_dir).unwrap();
        let win_exe = win_dir.join("vibe.exe");
        fs::write(&win_exe, b"MZ-shim").unwrap();
        let win_ctx = ScriptLauncherDiscoveryContext {
            avibe_home: home,
            private_install_root: private_root,
            autostart_plist: None,
            candidate_launchers: vec![win_exe],
            is_windows: true,
        };
        assert_eq!(
            discover_verified_script_launcher(&win_ctx),
            Err(LauncherVerificationError::WindowsShimUnresolved)
        );
    }
}
